#!/usr/bin/env python3
"""Trusted local controller: claim -> isolated argv runner -> verified outbox -> events.

The same platform protocol can be transported by a remote shell. This reference
controller implements one execution per invocation, without a model scheduler.
"""
import argparse
import importlib.util
import json
from pathlib import Path
import sys
import uuid

TOOLS=Path(__file__).resolve().parent


def load(name):
    spec=importlib.util.spec_from_file_location('worker_'+name,TOOLS/(name+'.py'))
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    return module


api=load('platform_api')
boundary=load('isolated_runner')


def execute(project,principal,action_id=None,timeout=180,admission_expert=None):
    root=Path(project).resolve()
    cfg,who=api.access(root,principal)
    def call(op,**params):
        uid=uuid.uuid4().hex
        result=api.handle(root,dict(protocol=api.SPEC,project_id=cfg['project_id'],request_id=uid,event_id=uid,op=op,params=params),principal)
        if not result['ok']:
            raise ValueError(json.dumps(result['error'],ensure_ascii=False))
        return result['result']
    plan=call('actions.plan')
    a=next((a for a in plan['actions'] if action_id is None or a['action_id']==action_id),None)
    if a is None:
        return {'started':False,'stop':plan['stop'],'attention':plan['attention']}
    claimed=call('actions.claim',action_id=a['action_id'],expected_revision=plan['revision'],
                 **({'admission_expert': admission_expert} if admission_expert is not None else {}))
    rec,inst=claimed['record'],claimed['instance']
    rid=rec['id'];runner=cfg['runners'][rec['runner']]
    def current():
        return call('runs.query',run_id=rid)['runs'][0]
    def event(kind,**params):
        r=current()
        return call('runs.event',run_id=rid,expected_revision=r['revision'],kind=kind,**params)
    credential = None
    def started(pid):
        nonlocal credential
        event('started',pid=pid,model=rec['model'],host_handle='process:'+str(pid)+':'+rid,parent_run=rec.get('parent_run'),receipt='local sandbox process '+str(pid))
        credential = api.issue_run(root, rid)
    def result_event(kind, **params):
        value = current(); uid = uuid.uuid4().hex
        response = api.handle_run(root, dict(protocol=api.SPEC,project_id=value['authority_at_start']['project_id'],request_id=uid,event_id=uid,op='runs.event',
                                  params=dict(run_id=rid,expected_revision=value['revision'],kind=kind,**params)), credential)
        if not response['ok']: raise ValueError(json.dumps(response['error'],ensure_ascii=False))
        return response['result']
    workspace=api.pm.local(root,'management/instances/'+inst['id']+'/workspace')
    receipt_path = workspace / 'public' / (rid + '-received.json')
    consumed = written = None
    request_path, launcher = receipt_path.with_name(rid + '-write.json'), load('launch')

    def take_receipt():
        nonlocal consumed
        if rec['purpose'] != 'start' or not receipt_path.exists():
            return
        if receipt_path.is_symlink() or not receipt_path.is_file():
            raise ValueError('task receipt must be a regular file')
        info = receipt_path.stat()
        if info.st_nlink != 1 or info.st_size > 100000:
            raise ValueError('task receipt must be a bounded independent file')
        raw = receipt_path.read_bytes()
        if raw != consumed:
            result_event('task_received', task_received=json.loads(raw))
            consumed = raw

    def take_write():
        # Business output lands only through the controller's per-request grant check.
        nonlocal written
        if rec['purpose'] == 'start' and credential:
            written = launcher.consume_native_write(api.pm, root, rec, request_path, written, credential)

    try:
        outbox=api.pm.local(root,'management/instances/'+inst['id']+'/workspace/public/'+rid+'-handoff.json')
        if outbox.exists() or any(p.exists() or p.is_symlink() for p in (receipt_path, request_path)):
            raise ValueError('run channel message exists before a new run')
        log=api.pm.local(root,'management/runtime/logs/'+rid)
        log.parent.mkdir(parents=True,exist_ok=True)
        if rec.get('runner_binding'):
            cfg, _ = api.access(root, principal)
            name, runner = api.runner(cfg, inst)
            if api.runner_binding(root, inst, name, runner) != rec['runner_binding']:
                raise api.ProtocolError('UNSUPPORTED', '待接入：运行器登记已变更')
            host = runner['capabilities']['write_isolation']['evidence']['host']
            runner = dict(runner, argv=[host, *runner['argv'][1:]])
        with open(str(log)+'.stdout','w') as stdout,open(str(log)+'.stderr','w') as stderr:
            result=boundary.run(root,inst['id'],runner.get('argv', []),claimed['prompt'],timeout,stdout,stderr,
                started=started, run_id=rid, poll=lambda: (take_receipt(), take_write()),
                write_request=rec['purpose'] == 'start', review=rec['purpose'] == 'check',
                prepared=lambda paths: event('accepted', receipt='quarantined prior workspace directories', quarantine_paths=paths),
                cancelled=lambda:bool(current().get('cancel_requested')), adapter=runner.get('adapter','kernel'), model=rec['model'], effort=inst.get('effort'), template=runner)
        r=current()
        if credential and not r.get('cancel_requested'):
            take_receipt()
        if not result['timed_out'] or r.get('cancel_requested'):  # a local forced stop gets nothing written on its behalf;
            take_write()  # a stop already in the ledger is refused by the controller's own checks
        reported = load('launch').host_model(Path(str(log)+'.stdout'))
        if reported: event('model',reported_model=reported,receipt='host init metadata in '+str(log.relative_to(root)))
        handed=False
        if result['exit_code']==0 and not result['timed_out'] and not r.get('cancel_requested') and outbox.is_file():
            if outbox.stat().st_nlink != 1:
                raise ValueError('outbox hardlink rejected')
            data=json.loads(outbox.read_text(encoding='utf-8'))
            api.pm.platform.validate_outbox(api.pm.api(), rec, data, invalid='outbox contains invalid fields')
            if 'commands' in data:
                result_event('commands',commands=data['commands'])
                handed=True
            elif 'reason' in data:
                result_event('blocked',reason=data['reason'])
            else:
                if not api.pm.strings(data.get('evidence')) or not data['evidence']:
                    raise ValueError('handover evidence required')
                for ref in data['evidence']:
                    file=api.pm.local(root,ref)
                    if not file.is_relative_to(workspace/'public') or not file.is_file() or file.stat().st_nlink!=1:
                        raise ValueError('evidence must be this instance public candidate')
                result_event('handover',summary=data.get('summary'),evidence=data['evidence'])
                handed=True
        reported = load('launch').host_model(Path(str(log) + '.stdout'))
        stop_details = {}
        if r.get('cancel_requested') and result['stopped'] and r['runtime_capabilities'].get(
                'subagent_restriction', {}).get('state') == 'supported' and not r.get('child_runs'):
            with api.pm.connect(root, readonly=True) as db:
                pending = api.pm.integrity.pending_stops(db, run_id=rid)
                task = api.pm.task_map(db)[r['task_id']]
                observed = api.pm.integrity.output_observation(api.pm.api(), root, task)
            if len(pending) == 1 and observed is not None and observed == pending[0][2]['observation']:
                stop_details['verified_stop'] = dict(change_id=pending[0][0]['id'],
                    stop_ref=api.pm.integrity.stop_reference(pending[0][0]),
                    terminations={r['host_handle']: result['exit_code']}, observation=observed)
        event('stopped' if result['timed_out'] or r.get('cancel_requested') else 'finished',exit_code=result['exit_code'],receipt='local process group stopped; logs '+str(log.relative_to(root)),
              **({'reported_model': reported} if reported else {}), **stop_details)
        api.revoke_run(root, rid)
        return dict(started=True,run_id=rid,handed=handed,exit_code=result['exit_code'],timed_out=result['timed_out'])
    except Exception as error:
        r=current()
        if r['state']=='starting':
            event('failed',receipt=str(error))
        elif r['state'] in api.pm.platform.ACTIVE:
            # boundary.run cleans up on all exceptions; post-processing exceptions occur after exit.
            event('stopped',exit_code=1,receipt='reference controller stopped process before reporting: '+str(error))
        api.revoke_run(root, rid)
        raise


def main():
    p=argparse.ArgumentParser();p.add_argument('--project',required=True);p.add_argument('--principal',required=True)
    p.add_argument('--admission-expert', type=json.loads, help='candidate identity as JSON, with --action')
    p.add_argument('--action');p.add_argument('--timeout',type=int,default=180);a=p.parse_args()
    if a.admission_expert is not None and not a.action:
        p.error('--admission-expert requires --action')
    try:
        result=execute(a.project,a.principal,a.action,a.timeout,a.admission_expert);print(json.dumps(result,ensure_ascii=False));return 0
    except (ValueError,OSError) as error:
        print(json.dumps({'error':str(error)},ensure_ascii=False));return 1


if __name__=='__main__':raise SystemExit(main())
