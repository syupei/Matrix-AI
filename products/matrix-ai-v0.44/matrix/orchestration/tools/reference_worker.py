#!/usr/bin/env python3
"""Trusted local controller: claim -> isolated argv runner -> verified outbox -> events.

The same platform protocol can be transported by a remote shell. This reference
controller implements one execution per invocation, without a model scheduler.
"""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import sys
import threading
import types
import uuid
import time

TOOLS=Path(__file__).resolve().parent


def load(name):
    spec=importlib.util.spec_from_file_location('worker_'+name,TOOLS/(name+'.py'))
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    return module


api=load('platform_api')
boundary=load('isolated_runner')
_controller = types.SimpleNamespace(lock=threading.Lock())
shared = sys.modules.setdefault('_matrix_reference_controller', _controller)
if shared is _controller and hasattr(os, 'register_at_fork'):
    os.register_at_fork(after_in_child=lambda: setattr(shared, 'lock', threading.Lock()))


class WorkStopped(ValueError):
    """停工后不再查询或上报运行状态。"""


def checked_result(response):
    if response['ok']:
        return response['result']
    error = response['error']
    refusal = WorkStopped if error['code'] == 'WORK_STOPPED' else ValueError
    raise refusal(json.dumps(error, ensure_ascii=False))


def execute(project,principal,action_id=None,timeout=180,admission_expert=None):
    lock = shared.lock
    if not lock.acquire(blocking=False):
        raise ValueError(json.dumps(dict(code='UNSUPPORTED', retryable=False,
                                         message='不支持在一个进程里用线程同时运行多个参考控制器，请每个控制器一个进程'),
                                    ensure_ascii=False))
    try:
        return _execute(project, principal, action_id, timeout, admission_expert)
    except api.pm.integrity._ledger.LedgerError as error:
        # 清理凭证时也可能直接遇到停工。
        if getattr(error, 'code', None) != 'WORK_STOPPED':
            raise
        return checked_result(api.stopped_response(None, error))
    finally:
        lock.release()


def _execute(project, principal, action_id, timeout, admission_expert):
    root=Path(project).resolve()
    api.pm.command_evidence.maintenance(root)
    cfg,who=api.access(root,principal)
    def call(op,**params):
        uid=uuid.uuid4().hex
        result=api.handle(root,dict(protocol=api.SPEC,project_id=cfg['project_id'],request_id=uid,event_id=uid,op=op,params=params),principal)
        return checked_result(result)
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
    def started(pid, verified=True):
        nonlocal credential
        event('started',pid=pid,model=rec['model'],host_handle='process:'+str(pid)+':'+rid,parent_run=rec.get('parent_run'),receipt='local sandbox process '+str(pid))
        if verified:
            credential = api.issue_run(root, rid)
    def result_event(kind, digests=None, **params):
        value = current(); uid = uuid.uuid4().hex
        candidates = api.pm.integrity.candidate_digests
        token = candidates.set(digests or {})
        try:
            response = api.handle_run(root, dict(protocol=api.SPEC,project_id=value['authority_at_start']['project_id'],request_id=uid,event_id=uid,op='runs.event',
                                      params=dict(run_id=rid,expected_revision=value['revision'],kind=kind,**params)), credential)
        finally:
            candidates.reset(token)
        return checked_result(response)
    workspace=api.pm.local(root,'management/instances/'+inst['id']+'/workspace')
    receipt_path = workspace / 'public' / (rid + '-received.json')
    consumed = written = None
    request_path, launcher = receipt_path.with_name(rid + '-write.json'), load('launch')

    def take_receipt():
        nonlocal consumed
        if rec['purpose'] != 'start':
            return
        raw = launcher.read_native_message(api.pm, receipt_path, 100000)
        if raw is not None and raw != consumed:
            result_event('task_received', task_received=json.loads(raw))
            consumed = raw

    def take_write():
        # Business output lands only through the controller's per-request grant check.
        nonlocal written
        if rec['purpose'] == 'start' and credential:
            written = launcher.consume_native_write(api.pm, root, rec, request_path, written, credential)

    binding, revoked, expected = rec.get('runner_binding'), False, None
    failure = '运行中写隔离登记已撤销或变更'
    def valid(full=False):
        nonlocal failure
        try:
            name, config = api.runner(api.access(root, principal)[0], inst)
            if full:
                return api.runner_binding(root, inst, name, config) == binding
            template = {k:v for k,v in config.items() if k != 'capabilities'}
            evidence = config['capabilities']['write_isolation']['evidence']
            return (name == binding['rid'] and api.canonical_sha(template) == binding['template_sha256']
                    and api.canonical_sha(evidence) == binding['evidence_sha256'])
        except (ValueError, OSError, KeyError, TypeError, AttributeError) as error:
            if full and isinstance(error, api.ProtocolError):
                failure = str(error)
            return False

    def poll():
        nonlocal revoked, deadline
        if binding and time.monotonic() >= deadline:
            revoked = not valid()
            deadline = time.monotonic() + 5
        if not revoked:
            take_receipt()
            take_write()
        return revoked

    def checked(refs):
        if not api.pm.strings(refs) or not refs:
            raise ValueError('handover evidence required')
        try:
            return {ref:boundary.check_candidate(workspace, api.pm.local(root,ref)) for ref in refs}
        except (ValueError, OSError):
            raise ValueError('evidence must be this instance public candidate')

    def own(ref):
        try:
            return api.pm.local(root, ref).is_relative_to(workspace / 'public')
        except (ValueError, OSError):
            return True  # Let checked reject unresolved references.

    result = None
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
            expected = runner['capabilities']['write_isolation']['evidence']['host_sha256']
            host = runner['capabilities']['write_isolation']['evidence']['host']
            runner = dict(runner, argv=[host, *runner['argv'][1:]])
        with open(str(log)+'.stdout','w') as stdout,open(str(log)+'.stderr','w') as stderr:
            deadline = time.monotonic() + 5
            result=boundary.run(root,inst['id'],runner.get('argv', []),claimed['prompt'],timeout,stdout,stderr,
                started=started, run_id=rid, poll=poll, expected_sha256=expected,
                write_request=rec['purpose'] == 'start', review=rec['purpose'] == 'check',
                prepared=lambda paths: event('accepted', receipt='quarantined prior workspace directories', quarantine_paths=paths),
                cancelled=lambda:revoked or bool(current().get('cancel_requested')), adapter=runner.get('adapter','kernel'), model=rec['model'], effort=inst.get('effort'), template=runner)
        r=current()
        revoked = revoked or (binding and not valid(full=True))
        if revoked:
            result['timed_out'] = True
        if not revoked and credential and not r.get('cancel_requested'):
            take_receipt()
        if not revoked and (not result['timed_out'] or r.get('cancel_requested')):  # a local forced stop gets nothing written on its behalf;
            take_write()  # a stop already in the ledger is refused by the controller's own checks
        reported = load('launch').host_model(Path(str(log)+'.stdout'))
        if reported and not revoked: event('model',reported_model=reported,receipt='host init metadata in '+str(log.relative_to(root)))
        handed=False
        if result['exit_code']==0 and not result['timed_out'] and not r.get('cancel_requested') and (
                raw := launcher.read_native_message(api.pm, outbox, 100000)) is not None:
            data=json.loads(raw.decode('utf-8'))
            api.pm.platform.validate_outbox(api.pm.api(), rec, data, invalid='outbox contains invalid fields')
            if 'commands' in data:
                digests = {}
                for command in data['commands']:
                    if isinstance(command, dict) and command.get('op') == 'review':
                        refs = command.get('evidence')
                        if api.pm.strings(refs) and (mine := [ref for ref in refs if own(ref)]):
                            digests.update(checked(mine))
                result_event('commands',digests=digests,commands=data['commands'])
                handed=True
            elif 'reason' in data:
                result_event('blocked',reason=data['reason'])
            else:
                result_event('handover',digests=checked(data['evidence']),summary=data.get('summary'),evidence=data['evidence'])
                handed=True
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
        event('stopped' if result['timed_out'] or r.get('cancel_requested') else 'finished',exit_code=result['exit_code'],receipt=failure if revoked else 'local process group stopped; logs '+str(log.relative_to(root)),
              **({'reported_model': reported} if reported else {}), **stop_details)
        return dict(started=True,run_id=rid,handed=handed,exit_code=result['exit_code'],timed_out=result['timed_out'])
    except WorkStopped:
        raise
    except Exception as error:
        r, process = current(), getattr(error, 'process', None)
        code = process.returncode if process is not None else result['exit_code'] if result else 1
        if r['state'] == 'starting' and process is not None:
            facts, receipt = {}, str(error) + '; process group killed'
            try:
                started(process.pid, verified=False)
            except ValueError as refused:
                facts = dict(pid=process.pid, host_handle='process:'+str(process.pid)+':'+rid)
                receipt += '; start not recorded: ' + str(refused)
            event('stopped', exit_code=code, receipt=receipt, **facts)
        elif r['state']=='starting':
            event('failed',receipt=str(error))
        elif r['state'] in api.pm.platform.ACTIVE:
            # boundary.run cleans up on all exceptions; post-processing exceptions occur after exit.
            event('stopped',exit_code=code,receipt='reference controller stopped process before reporting: '+str(error))
        raise
    finally:
        api.revoke_run(root, rid)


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
