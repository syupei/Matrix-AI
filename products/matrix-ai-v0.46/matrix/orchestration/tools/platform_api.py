#!/usr/bin/env python3
"""Versioned JSON facade. Invoke from a trusted controller with an authenticated principal.

The principal is a transport argument, never a request field. Operating-system
isolation must prevent workers from invoking this controller or changing its config.
"""
import argparse
from contextlib import ExitStack, nullcontext
import errno
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
import os
import re
import secrets
import subprocess
import threading
import time
import types

TOOLS = Path(__file__).resolve().parent
SPEC = 'matrix-platform/1'
CONFIG = 'management/runtime/platform-access.json'
READS = {'expert.list', 'capabilities', 'inspect', 'validate', 'tasks.query', 'actions.plan', 'runs.query', 'scripts.inspect'}
WRITES = {'tasks.command', 'actions.claim', 'runs.event', 'runs.cancel', 'runtime.configure', 'scripts.request',
          'expert.prepare', 'expert.adapt', 'expert.validate', 'expert.enable', 'expert.disable'}
OPERATIONS = READS | WRITES
TRANSACTIONS = threading.RLock()
PROBE = sys.modules.setdefault('_matrix_isolation_probe', types.SimpleNamespace(passed_pid=None))
RETRYABLE_IO_ERRNOS = {errno.EBUSY, errno.EAGAIN, errno.EIO, errno.EINTR}


def load(name):
    spec = importlib.util.spec_from_file_location('facade_' + name, TOOLS / (name + '.py'))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pm = load('pm_tasks')
contract = load('platform_contract')


class ProtocolError(ValueError):
    def __init__(self, code, message, retryable=False):
        super().__init__(message)
        self.code, self.retryable = code, retryable


def need(ok, code, message, retryable=False):
    if not ok:
        raise ProtocolError(code, message, retryable)


def access(root, principal):
    data = json.loads(pm.local(root, CONFIG).read_text(encoding='utf-8'))
    need(data.get('schema') == SPEC, 'INVALID_CONFIG', 'platform access schema mismatch')
    who = data.get('principals', {}).get(principal)
    need(isinstance(who, dict) and who.get('active') is True and pm.nonempty(who.get('actor')), 'UNAUTHORIZED', 'principal is not active')
    return data, who


def owner(db):
    return pm.integrity.records(db, 'runtime_owner').get('project', {'id':'project', 'mode':'local', 'generation':0})


def revision(db):
    db = pm.integrity._ledger.as_session(db)
    return db.scalar('tasks.revision')


def startup_control(runner):
    native = runner.get('adapter') == 'command-template' or 'launch' in runner and 'argv' not in runner
    if native:
        return '未受控：工作区启动即可写'
    return '未受控：启动隔离未核验'



def capabilities(cfg):
    names = ('launch','cancel','scripts','timers','write_isolation','session_resume','usage','model_selection',
             'subagent_restriction','subagent_observation','tool_allowlist','model_report')
    out = {}
    for rid, r in cfg.get('runners', {}).items():
        caps = {}
        for name in names:
            item = r.get('capabilities', {}).get(name, {})
            state = item.get('state', 'unknown')
            need(state in {'supported','unsupported','unknown'}, 'INVALID_CONFIG', 'invalid capability state')
            evidence = item.get('evidence')
            structured = name == 'write_isolation' and isinstance(evidence, dict) and bool(evidence)
            need(state != 'supported' or pm.nonempty(evidence) or structured, 'INVALID_CONFIG', 'supported capability requires evidence')
            caps[name] = dict(state=state, evidence=item.get('evidence'))
            if name == 'write_isolation':
                caps[name]['startup_control'] = startup_control(r)
            if name == 'usage':
                granularity = item.get('granularity', 'unknown')
                need(granularity in {'per_turn','final_only','unknown'}, 'INVALID_CONFIG', 'invalid usage granularity')
                need(granularity == 'unknown' or state == 'supported', 'INVALID_CONFIG', 'usage granularity requires supported evidence')
                caps[name]['granularity'] = granularity
        out[rid] = {'version':r.get('version'), 'capabilities':caps, 'models':r.get('models', {}), 'startup_control':startup_control(r)}
    return {'protocol':SPEC, 'operations':sorted(OPERATIONS), 'runners':out}


def plan(root, db):
    data = pm.controller_execute(root, {'op':'continue','detail':True}, _db=db)
    actions = []
    for a in data['actions']:
        if a.get('by') != 'scheduler':
            continue
        raw = json.dumps(a, sort_keys=True, ensure_ascii=False)
        actions.append(dict(a, action_id=hashlib.sha256(raw.encode()).hexdigest()[:24]))
    return dict(revision=revision(db), owner=owner(db), actions=actions, attention=[a for a in data['actions'] if a.get('by') != 'scheduler'], stop=data['stop'])


def runner(cfg, inst):
    rid = inst.get('runner','default')
    r = cfg.get('runners', {}).get(rid)
    need(isinstance(r, dict), 'UNSUPPORTED', '待接入：instance runner is not configured')
    caps = capabilities(cfg)['runners'][rid]['capabilities']
    need(all(caps[x]['state'] == 'supported' for x in ('launch','write_isolation','model_selection')), 'UNSUPPORTED', '待接入：automatic execution requires launch, model selection and enforced write isolation')
    need(inst['model'] in r.get('models', {}), 'UNSUPPORTED', 'configured model has no runner mapping')
    return rid, r


def canonical_sha(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def active_config_sha(cfg, rid):
    # Runtime ownership, principals and other runners remain part of the active authorization.
    runners = dict(cfg['runners'])
    current = runners[rid]
    runners[rid] = {'capabilities': {k:v for k,v in current.get('capabilities', {}).items() if k != 'write_isolation'}}
    return canonical_sha(dict(cfg, runners=runners))


def runner_binding(root, inst, rid, config):
    evidence = config['capabilities']['write_isolation'].get('evidence')
    def supported(ok):
        need(ok, 'UNSUPPORTED', '待接入：运行器的写隔离证据与当前登记或程序不符')
    supported(isinstance(evidence, dict) and pm.nonempty(config.get('version'))
              and evidence.get('version') == config['version'])
    template_sha = canonical_sha({k:v for k,v in config.items() if k != 'capabilities'})
    supported(evidence.get('template_sha256') == template_sha)
    adapter = config.get('adapter', 'kernel')
    supported(adapter in {'kernel', 'command-template'} and
              (adapter == 'kernel' or re.fullmatch('[0-9a-f]{64}', str(evidence.get('probe_sha256')))))
    boundary = load('isolated_runner')
    try:
        # command_template validates the working directory, including the first launch.
        fresh = config.get('fresh_state', False)
        workspace = boundary.safe_workspace(root, inst['id'], fresh_state=fresh)
        command, cwd, unset, _ = boundary.command_template(root, workspace, [], config,
                config['models'][inst['model']], inst.get('effort'))
        state = boundary.directory_status(workspace / 'private/runner-state') if fresh else None
        executable = boundary.runner_executable(command[0], cwd, unset, state)
        supported(executable)
        host = Path(executable).resolve(strict=True)
        supported(str(host) == evidence.get('host'))
        digest = hashlib.sha256()
        with host.open('rb') as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b''):
                digest.update(block)
        supported(digest.hexdigest() == evidence.get('host_sha256'))
    except ProtocolError:
        raise
    except PermissionError as error:
        raise ProtocolError('UNSUPPORTED', boundary.RUNNER_PERMISSION) from error
    except ValueError as error:
        raise ProtocolError('UNSUPPORTED', '待接入：' + str(error)) from error
    except OSError as error:
        raise ProtocolError('UNSUPPORTED', '待接入：无法核验已登记的宿主程序') from error
    return dict(rid=rid, instance=inst['id'], template_sha256=template_sha, evidence_sha256=canonical_sha(evidence))


def command(root, db, who, request, params):
    cmd = dict(params)
    need('actor' not in cmd and 'event_id' not in cmd, 'INVALID_REQUEST', 'actor/event_id are supplied by the trusted transport')
    need(cmd.get('op') in who.get('task_ops', []), 'UNAUTHORIZED', 'task operation is outside principal scope')
    cmd.update(actor=who['actor'], event_id=request['event_id'])
    result = pm.controller_execute(root, cmd, _db=db, authenticated_actor=who['actor'])
    if (cmd['op'] == 'human_review' or cmd['op'] == 'human_attention' and cmd.get('response')
            or cmd['op'] == 'inbox' and cmd.get('kind') == 'answer'):
        result['confirmation_control'] = frontdesk_decision(kind='confirm')
    return result


def claim(root, db, cfg, who, request, p):
    pm.command_evidence.maintenance(root)
    own = owner(db)
    need(own['mode'] in {'local','external'} and own.get('principal') == request['_principal'], 'OWNER_MISMATCH', 'configured runtime owner required')
    current = plan(root, db)
    seen = p.get('expected_revision')
    need(type(seen) is int and 0 <= seen <= current['revision'], 'STALE_REVISION', 'reload action plan', True)
    a = next((a for a in current['actions'] if a['action_id'] == p.get('action_id')), None)
    need(a is not None or seen == current['revision'], 'STALE_REVISION', 'reload action plan', True)
    need(a is not None, 'NOT_READY', 'action is no longer ready')
    inst = pm.integrity.records(db,'instance')[a['instance']]
    expert = pm.team.experts.entry(pm.api(), root, inst)  # verifies package immutability and preset
    rid, r = runner(cfg, inst)
    if (r.get('adapter', 'kernel') == 'kernel' and r.get('argv')
            and sys.platform == 'darwin' and PROBE.passed_pid != os.getpid() and Path('/usr/bin/sandbox-exec').exists()):
        try:
            probe = subprocess.run(['/usr/bin/sandbox-exec', '-p', '(version 1)(allow default)', '/usr/bin/true'],
                                   stdin=subprocess.DEVNULL, capture_output=True, timeout=5)
        except subprocess.TimeoutExpired:
            raise ProtocolError('UNSUPPORTED', '写入隔离探测超时，请稍后重试', True)
        except OSError as error:
            raise ProtocolError('UNSUPPORTED', '写入隔离探测失败：' + str(error)[:200],
                                retryable=error.errno in RETRYABLE_IO_ERRNOS) from error
        if probe.returncode:
            if probe.returncode == 71 or b'sandbox_apply' in probe.stderr:
                raise ProtocolError('UNSUPPORTED', '待接入：参考控制器在宿主沙箱内运行，写入隔离无法再套一层；请在宿主沙箱外（终端或系统服务）运行控制器')
            detail = probe.stderr.decode('utf-8', 'replace')[:200]
            raise ProtocolError('UNSUPPORTED', f'写入隔离探测失败（退出码 {probe.returncode}）{detail}')
        PROBE.passed_pid = os.getpid()
    ids = a.get('tasks') or [a['task']]
    run = 'run-' + hashlib.sha256((request['project_id'] + ':' + request['event_id']).encode()).hexdigest()[:24]
    data = dict(op='launch_start', actor=pm.platform.SCHEDULER, event_id=request['event_id'], id=run,
                task_id=ids[0], task_ids=ids, purpose=a['kind'], instance=inst['id'], model=r['models'][inst['model']],
                session=run, command=['external',rid], runtime_generation=own['generation'], runtime_principal=own['principal'])
    options = a.get('options', {})
    need(isinstance(options, dict) and set(options) <= {'rework_reason','note','attributed_to','escalation','admission_expert'},
         'INVALID_REQUEST', 'action options cannot supply controller launch fields')
    data.update(options)
    if 'admission_expert' in p:
        data['admission_expert'] = p['admission_expert']
    records, tasks = pm.integrity.records(db, 'launch'), pm.task_map(db)
    for tid in ids:
        for output in tasks[tid]['outputs']:
            need(pm.admission.outside_run_channels(root, dict(instance=inst['id'], id=run), pm.local(root, output)),
                 'INVALID_REQUEST', '任务输出不能占用本运行的接单、交回、写入请求或检验通道')
    admission_check = a['kind'] == 'check' and any(pm.platform.admission_author(db, tasks[tid], records) for tid in ids)
    binding = runner_binding(root, inst, rid, r) if expert or admission_check or data.get('admission_expert') else None
    data['parent_run'] = p.get('parent_run')
    data['model_aliases'] = r.get('models', {})
    data['command'] = [part.replace('{model}', data['model']) for part in r.get('argv', ['external',rid])]
    data['runtime_capabilities'] = capabilities(cfg)['runners'][rid]['capabilities']
    token = pm.platform.CLAIM_BINDING.set(binding)
    try:
        rec = pm.controller_execute(root, data, _db=db)['record']
    finally:
        pm.platform.CLAIM_BINDING.reset(token)
    rec.update(runtime_owner=own, runner=rid, expert=inst.get('expert', {'id':'builtin','version':'installed'}),
               instance_revision=inst['revision'], instance_binding={k:inst.get(k) for k in ('active','model','effort','runner','expert','level','master','write_roots')}, config_sha256=pm.team.read(pm.api(), root, CONFIG)[1], signal='claimed', startup_control=startup_control(r))
    if binding:
        rec['active_config_sha256'] = active_config_sha(cfg, rid)
    pm.integrity.save(pm.api(), db, 'launch', rec)
    tasks = pm.task_map(db)
    launcher = load('launch')
    stops = pm.platform.stops(pm.api(), root, db, pm.config(db), tasks)[0] if a['kind']=='attend' else {}
    if rec.get('admission_expert'):
        base, _ = pm.team.experts.read(pm.api(), root, data['admission_expert'])
        expert = (base / 'ENTRY.md').relative_to(root).as_posix()
    packet, text = launcher.packet(pm, root, run, a['kind'], inst, pm.platform.with_late_writes(pm.api(), pm.integrity.records(db, 'launch').values(), tasks, ids),
                                   stops, tasks, managed=True, selected_entry=expert,
                                   admission_review=admission_check, startup=rec['startup_control'], run=rec,
                                   collaboration=pm.config(db).get('collaboration'))
    public = f"management/instances/{inst['id']}/workspace/public"
    text = (f'接单写 {public}/{run}-received.json，交回写 {run}-handoff.json。'
            + (f'检验记录用 {run}-review.md 或同前缀的具名记录。' if a['kind'] == 'check' else '') +
            '业务成果须接单并授予具体目标后经受管通道写入。'
            '这些通道约束适用于下方状态卡。\n\n' + text)
    return dict(record=rec, packet=packet, instance=inst, entry=expert, prompt=text)


def event(root, db, request, p):
    rec = pm.integrity.records(db,'launch').get(p.get('run_id'))
    need(rec and rec.get('runtime_owner', {}).get('principal') == request['_principal'], 'OWNER_MISMATCH', 'run belongs to another runtime')
    need(p.get('expected_revision') == rec['revision'], 'STALE_REVISION', 'reload run', True)
    kind = p.get('kind')
    allowed = {'accepted','started','heartbeat','unknown','failed','finished','stopped','handover','blocked','commands','children','model'}
    need(kind in allowed, 'INVALID_REQUEST', 'unknown run event')
    need(rec['state'] in pm.platform.ACTIVE, 'RUN_CLOSED', 'late event cannot modify a closed run')
    inst = pm.integrity.records(db,'instance').get(rec['instance'])
    config_ok = pm.team.read(pm.api(), root, CONFIG)[1] == rec.get('config_sha256')
    if not config_ok and rec.get('active_config_sha256'):
        changed = json.loads(pm.local(root, CONFIG).read_text(encoding='utf-8'))
        config_ok = rec['runner'] in changed.get('runners', {}) and active_config_sha(changed, rec['runner']) == rec['active_config_sha256']
    valid = (inst and inst.get('active') and {k:inst.get(k) for k in rec.get('instance_binding', {})} == rec.get('instance_binding')
             and config_ok)
    if valid:
        try:
            pm.team.experts.entry(pm.api(), root, inst)
        except (ValueError, OSError):
            valid = False
    need(valid or kind in {'stopped','failed','finished','unknown'}, 'AUTHORIZATION_CHANGED', 'run authorization changed; stop and reconcile')
    if kind in {'accepted','heartbeat','unknown'}:
        need(pm.nonempty(p.get('receipt')), 'INVALID_REQUEST', 'runtime receipt required')
        if kind == 'accepted' and p.get('quarantine_paths'):
            need(pm.strings(p['quarantine_paths']), 'INVALID_REQUEST', 'quarantine paths must be strings')
            rec['quarantine_paths'] = p['quarantine_paths']
        rec.update(signal=kind, receipt=p['receipt'], revision=rec['revision']+1, last_event_at=pm.now())
        # Unknown remains active: never release ownership merely because a heartbeat expired.
        pm.integrity.save(pm.api(), db, 'launch', rec)
        return {'record':rec}
    if kind == 'commands':
        need(not rec.get('cancel_requested') and rec.get('signal') != 'unknown', 'RUN_STOPPING', 'run is stopping or unknown')
        results = pm.platform.run_commands(pm.api(), root, db, rec, p.get('commands'), request['event_id'])
        rec.update(signal=kind, revision=rec['revision']+1, last_event_at=pm.now())
        pm.integrity.save(pm.api(),db,'launch',rec)
        return {'record':rec,'results':results}
    cmd = dict(id=rec['id'], event_id=request['event_id'])
    if kind in {'children','model'}:
        cmd.update(op='launch_observation', actor=pm.platform.SCHEDULER)
    elif kind == 'started':
        need(p.get('model') == rec['model'], 'MODEL_MISMATCH', 'selected model differs from claimed model')
        need(pm.nonempty(p.get('receipt')), 'INVALID_REQUEST', 'launch receipt required')
        cmd.update(op='launch_started', actor=pm.platform.SCHEDULER, pid=p.get('pid'))
    elif kind in {'handover','blocked'}:
        need(not rec.get('cancel_requested') and rec.get('signal') != 'unknown', 'RUN_STOPPING', 'run is stopping or unknown; reconcile first')
        cmd.update(op='hand_over' if kind=='handover' else 'report_blocked', actor=rec['instance'], run=rec['id'])
        cmd.update({k:p[k] for k in ('evidence','summary','reason') if k in p})
    elif kind == 'failed' and rec['state'] == 'starting':
        cmd.update(op='launch_failed', actor=pm.platform.SCHEDULER, error=p.get('receipt'))
    else:
        need(pm.nonempty(p.get('receipt')) and type(p.get('exit_code')) is int, 'INVALID_REQUEST', 'actual stop/exit receipt and exit code required')
        unverified = kind == 'stopped' and rec['state'] == 'starting' and 'pid' in p
        need(not unverified or type(p['pid']) is int and p['pid'] > 0 and pm.nonempty(p.get('host_handle')),
             'INVALID_REQUEST', 'process facts on a stop require a positive pid and host handle')
        cmd.update(op='launch_exit', actor=pm.platform.LAUNCHER, exit_code=p['exit_code'])
        if 'usage' in p:
            cmd['usage'] = p['usage']
        if p.get('verified_stop') is not None:
            need(kind == 'stopped', 'INVALID_REQUEST', 'stop evidence requires a stopped event')
            cmd['verified_stop'] = p['verified_stop']
    if kind in {'children','started'}:
        cmd.update({k:p[k] for k in ('host_handle','parent_run','child_runs') if k in p})
        if 'child_runs' in p: cmd['observation_receipt'] = p.get('receipt')
    if 'reported_model' in p:
        need(kind in {'started','model','finished','stopped','failed'}, 'INVALID_REQUEST', 'model report requires start or exit receipt')
        cmd['reported_model'] = p['reported_model']
        if kind in {'model','started'}: cmd['observation_receipt'] = p.get('receipt')
    result = pm.controller_execute(root, cmd, _db=db)
    latest = pm.integrity.records(db,'launch')[rec['id']]
    latest.update(signal=kind, receipt=p.get('receipt'), last_event_at=pm.now())
    if kind == 'stopped' and rec['state'] == 'starting' and 'pid' in p:
        latest['unverified_start'] = dict(pid=p['pid'], host_handle=p['host_handle'])
    if kind in {'handover','blocked'}:
        latest['revision'] += 1
    pm.integrity.save(pm.api(), db, 'launch', latest)
    return dict(result, record=latest)


def dispatch(root, db, cfg, who, request, prepared=None):
    if request['op'] in WRITES:
        pm.command_evidence.maintenance(root)
    op, p = request['op'], request['params']
    if op == 'capabilities':
        return capabilities(cfg)
    if op in {'inspect','validate'}:
        return dict(owner=owner(db), capabilities=capabilities(cfg), revision=revision(db))
    if op == 'tasks.query':
        need(p.get('op','status') in {'status','task','team','find','continue','project','resolve_instance','model_performance','intake_status','human_attention_status'}, 'INVALID_REQUEST', 'unsupported task query')
        return pm.controller_execute(root, dict(p, op=p.get('op','status')), _db=db)
    if op == 'tasks.command':
        return command(root, db, who, request, p)
    if op == 'actions.plan':
        return plan(root, db)
    if op == 'actions.claim':
        return claim(root, db, cfg, who, request, p)
    if op == 'runs.query':
        records = pm.integrity.records(db,'launch')
        return {'runs': [records[p['run_id']]] if p.get('run_id') in records else list(records.values()) if 'run_id' not in p else []}
    if op == 'runs.event':
        return event(root, db, request, p)
    if op == 'runs.cancel':
        rec = pm.integrity.records(db,'launch').get(p.get('run_id'))
        need(rec and rec['state'] in pm.platform.ACTIVE, 'RUN_CLOSED', 'active run required')
        need(rec.get('runtime_owner',{}).get('principal') == request['_principal'], 'OWNER_MISMATCH', 'run belongs to another runtime')
        need(p.get('expected_revision') == rec['revision'], 'STALE_REVISION', 'reload run', True)
        need(pm.nonempty(p.get('reason')), 'INVALID_REQUEST', 'cancellation reason required')
        rec.update(cancel_requested=p['reason'], revision=rec['revision']+1)
        pm.integrity.save(pm.api(), db, 'launch', rec)
        return {'record':rec, 'stopped':False}
    if op == 'runtime.configure':
        before = owner(db)
        need(p.get('expected_generation') == before['generation'], 'STALE_REVISION', 'reload runtime owner', True)
        need(not pm.platform.active(pm.api(), db), 'RUNS_ACTIVE', 'stop and reconcile active runs before switching owner')
        need(p.get('mode') in {'local','external'}, 'INVALID_REQUEST', 'mode must be local or external')
        value = dict(id='project', mode=p['mode'], principal=request['_principal'], generation=before['generation']+1)
        pm.integrity.save(pm.api(), db, 'runtime_owner', value)
        return value
    if op == 'expert.list':
        return pm.team.experts.inventory(pm.api(), root, db)
    if op == 'expert.prepare':
        return pm.team.experts.importer(pm.api(), root).prepare(pm.api(), root, p, prepared=prepared)
    if op == 'expert.adapt':
        return pm.team.experts.importer(pm.api(), root).adapt(pm.api(), root, p)
    if op in {'expert.validate', 'expert.enable'}:
        return getattr(pm.team.experts, op.split('.')[1])(pm.api(), root, p, db=db, operator=who['actor'])
    if op.startswith('expert.'):
        return getattr(pm.team.experts, op.split('.')[1])(pm.api(), root, p)
    if op == 'scripts.inspect':
        return {'scripts':cfg.get('scripts',{})}
    if op == 'scripts.request':
        script = cfg.get('scripts',{}).get(p.get('id'))
        need(isinstance(script,dict) and pm.strings(script.get('argv')) and script['argv'], 'UNSUPPORTED', 'registered argv script required')
        need(not p.get('args'), 'INVALID_REQUEST', 'only the exact registered argv is allowed')
        need(pm.nonempty(script.get('permissions')) and pm.nonempty(script.get('effect')), 'INVALID_CONFIG', 'script permissions and side effects required')
        value = dict(id=request['event_id'], script=p['id'], argv=script['argv'], state='requested', principal=request['_principal'])
        pm.integrity.save(pm.api(), db, 'script_request', value)
        return value
    raise ProtocolError('INVALID_REQUEST','unknown operation')


def handle(project, request, principal):
    prepared = None
    if isinstance(request, dict) and request.get('op') == 'expert.prepare':
        with TRANSACTIONS:
            result = handle_transaction(project, request, principal, preflight=True)
        if '_prepare_plan' not in result:
            return result
        plan = result['_prepare_plan']
        try:
            source = {} if 'existing' in plan else pm.team.experts.importer(pm.api(), Path(project).resolve()).fetch(**plan['provenance'])
            prepared = {'source': source, 'preset': plan['preset']}
        except subprocess.SubprocessError:
            return dict(protocol=SPEC, request_id=request.get('request_id'), ok=False, error=dict(code='SOURCE_UNAVAILABLE', message='Git source retrieval failed or timed out; no source scripts were executed', retryable=True))
        except (ValueError, OSError, KeyError, TypeError) as error:
            return dict(protocol=SPEC, request_id=request.get('request_id'), ok=False, error=dict(code='REJECTED', message=str(error), retryable=False))
    with TRANSACTIONS:
        return handle_transaction(project, request, principal, prepared=prepared)


def stopped_response(rid, error):
    return dict(protocol=SPEC, request_id=rid, ok=False,
                error=dict(code='WORK_STOPPED', message=str(error), retryable=False))


def handle_transaction(project, request, principal, prepared=None, preflight=False):
    root = Path(project).resolve()
    rid = request.get('request_id') if isinstance(request,dict) else None
    try:
        need(isinstance(request,dict) and set(request) <= {'protocol','request_id','project_id','op','params','event_id'}, 'INVALID_REQUEST','unknown request fields')
        need(request.get('protocol') == SPEC, 'UNSUPPORTED_PROTOCOL','use '+SPEC)
        need(all(pm.nonempty(request.get(k)) for k in ('request_id','project_id','op')) and isinstance(request.get('params',{}),dict), 'INVALID_REQUEST','request id, project id, operation and object params required')
        cfg, who = access(root,principal)
        need(cfg.get('project_id') == request['project_id'], 'PROJECT_MISMATCH','project id mismatch')
        op = request['op']
        need(op in OPERATIONS, 'INVALID_REQUEST','unknown operation')
        need(op in who.get('operations', []), 'UNAUTHORIZED','operation is outside principal scope')
        try:
            contract.validate(op, request.get('params', {}))
        except ValueError as error:
            raise ProtocolError('INVALID_REQUEST', str(error))
        params = request.get('params', {})
        if who.get('upgrade_only'):
            need(op == 'tasks.command' and 'transaction' in params, 'UNAUTHORIZED', '该前台只办本次补件')
        if op == 'tasks.command' and 'transaction' in params:
            need(params.get('op') in ('human_attention','human_review') and params['op'] in who.get('task_ops', []),
                 'UNAUTHORIZED', '补件操作未授权')
            with pm.command_evidence.supplement(root, params) as (item, context):
                # 精确重试先走原请求/事件摘要校验，不能按后来变化的 attention 重算旧凭据。
                action = ('submitted' if params['op'] == 'human_review' else
                          'answer' if 'response' in params else 'display')
                prior = next((r for r in pm.command_evidence.supplement_proofs(root, context['transaction'])
                              if r['item'] == item['id'] and r['action'] == action), None)
                if prior:
                    need(any(kind == 'api_event' and key == request.get('event_id')
                             for kind, key, _ in prior['records']), 'IDEMPOTENCY_CONFLICT', '该补件步骤已登记')
                response = transact(root, request, principal, prepared, preflight, cfg, who, replay_only=bool(prior))
                if response.get('ok') and (not prior or action == 'submitted'):
                    # 答复已登记但原关卡曾失败，精确重试仍须重放。复用首次登记的请求编号。
                    original = request
                    if prior:
                        original = dict(request, request_id=next(key for kind, key, _ in prior['records']
                                                               if kind == 'api_request'))
                    pm.finish_supplement(root, item, context, params, response['result'], original)
                return response
        return transact(root, request, principal, prepared, preflight, cfg, who)
    except subprocess.SubprocessError:
        return dict(protocol=SPEC, request_id=rid, ok=False, error=dict(code='SOURCE_UNAVAILABLE', message='Git source retrieval failed or timed out; no source scripts were executed', retryable=True))
    except pm.integrity._ledger.LedgerError as error:
        if getattr(error, 'code', None) == 'WORK_STOPPED':
            return stopped_response(rid, error)
        if not error.operational:
            raise
        return dict(protocol=SPEC, request_id=rid, ok=False, error=dict(code='STORAGE_BUSY' if 'locked' in str(error) else 'STORAGE_ERROR', message=str(error), retryable='locked' in str(error)))
    except (ValueError, OSError, KeyError, TypeError) as error:
        return dict(protocol=SPEC, request_id=rid, ok=False, error=dict(code=getattr(error,'code','REJECTED'), message=str(error), retryable=getattr(error,'retryable',False)))



def transact(root, request, principal, prepared, preflight, cfg, who, *, replay_only=False):
    rid, op = request['request_id'], request['op']
    write = op in WRITES
    if write:
        pm.command_evidence.maintenance(root)
    need(not write or pm.nonempty(request.get('event_id')), 'INVALID_REQUEST','mutation event_id required')
    guard = pm.admission.load_write_guard()
    database = pm.local(root, guard.TASK_DB)
    need(guard.ledger_store_for(root, 'tasks', path=database).present(), 'INVALID_CONFIG', 'initialize the task database before platform access')
    first = pm.team.experts.inventory_lock(root) if op == 'expert.list' else nullcontext()
    with first, pm.session(root, readonly=not write or preflight) as db:
        db.begin(immediate=write and not preflight)
        payload = dict(request, params=request.get('params',{}), _principal=principal)
        token = hashlib.sha256(pm.canon(payload).encode()).hexdigest()
        if write:
            old = pm.integrity.records(db,'api_request').get(rid)
            if old:
                need(old['sha256'] == token, 'IDEMPOTENCY_CONFLICT','request id reused with different contents')
                db.commit()
                return old['response']
            events = pm.integrity.records(db,'api_event')
            old = events.get(request['event_id'])
            if old:
                semantic = dict(payload); semantic.pop('request_id')
                need(old['sha256'] == hashlib.sha256(pm.canon(semantic).encode()).hexdigest(), 'IDEMPOTENCY_CONFLICT','event id reused with different contents')
                db.commit()
                return dict(old['response'], request_id=rid)
        need(not replay_only, 'IDEMPOTENCY_CONFLICT', '缺既有补件事件')
        if preflight:
            need(op == 'expert.prepare', 'INVALID_REQUEST', 'preflight is only for expert prepare')
            plan = pm.team.experts.importer(pm.api(), root).prepare_plan(pm.api(), root, payload['params'])
            db.commit()
            return {'_prepare_plan': plan}
        result = dispatch(root,db,cfg,who,payload,prepared=prepared)
        response = dict(protocol=SPEC, request_id=rid, ok=True, result=result, revision=revision(db))
        if write:
            semantic = dict(payload); semantic.pop('request_id')
            pm.integrity.save(pm.api(),db,'api_request',dict(id=rid, sha256=token, response=response))
            pm.integrity.save(pm.api(),db,'api_event',dict(id=request['event_id'], sha256=hashlib.sha256(pm.canon(semantic).encode()).hexdigest(), response=response))
        if (op == 'runs.cancel' or op == 'runs.event' and payload['params'].get('kind') in {'finished','stopped','failed'}) and pm.local(root,'management/runtime/run-credentials.sqlite3').exists():
            run_gateway(root,db).revoke_execution(payload['params']['run_id'])
        db.commit()
        return response



def run_gateway(root, db):
    """Host-owned credential DB. A shared writable directory cannot protect this API."""
    gateway = load('tool_gateway')
    def live(session):
        try:
            rec = pm.integrity.records(db, 'launch').get(session['run'])
            return bool(rec and rec['instance'] == session['instance']
                        and pm.platform.run_identity(pm.api(), root, db, rec) == session.get('identity'))
        except (FileNotFoundError, ValueError, KeyError, TypeError):
            return False
    return gateway.Gateway(pm.local(root, 'management/runtime/run-credentials.sqlite3'), {}, {}, live, root=root)



def host_continue(project, host, hook):
    """Read the current phase through the in-process host adapter."""
    root = Path(project).resolve()
    pm.command_evidence.maintenance(root)
    guard = load('write_guard')
    event = guard.adapt(host, hook)
    if reason := guard.maintenance_reason(root, event, guard.actor(event)):
        raise ValueError(reason)
    binding = None
    if (host in guard.HOST_CONFIG and guard.actor(event)['kind'] == 'main'
            and event['cwd'] and Path(event['cwd']).resolve().is_relative_to(root)):
        # Read the write status here, before the task database: it waits for the project lock,
        # which a read of the database must not do, and a long read must not hold.
        binding = root, pm.admission.load_write_guard().status(root, host, event['session'])
    token = pm.platform.HOST_CONTINUE.set(binding)
    try:
        return pm.controller_execute(root, {'op': 'continue', 'detail': True})
    finally:
        pm.platform.HOST_CONTINUE.reset(token)


def single_database(root):
    return root / 'management/write-control/single.sqlite3'


def single_writer(root, database, *, existing=False):
    """The single-conversation write chain opens its ledger only through ledger-store/1."""
    return _single_store(root, database).writer(existing=existing)


def _single_store(root, database):
    store = pm.admission.load_write_guard().single_store(root)
    need(store.path == database, 'INVALID_REQUEST', 'single ledger path mismatch')
    return store


def single_context(root, host, hook):
    pm.command_evidence.maintenance(root)
    need(not pm.admission.load_write_guard().ledger_store_for(root, 'tasks').present(strict=False), 'UNSUPPORTED', '团队走任务接单入口')
    binding = load('write_guard').frontdesk_binding(root, host, hook)
    need(binding, 'UNAUTHORIZED', '缺本会话的宿主自检绑定')
    return binding


def host_task_received(project, host, hook, assignment, receipt):
    """Called by the host adapter on actual production acceptance, never on chat start."""
    root = Path(project).resolve()
    session, path = single_context(root, host, hook)
    pm.admission.validate_receipt(pm.api(), assignment['task_id'], assignment, receipt)
    rid = assignment['run_id']
    need(re.fullmatch(pm.SAFE_ID, rid), 'INVALID_REQUEST', 'invalid host run id')
    if receipt['outcome'] != 'received':
        return {'task_received': dict(receipt, instance='same_instance', session=session, run_id=rid)}
    database = single_database(root)
    database.parent.mkdir(parents=True, exist_ok=True)
    value = dict(receipt, instance='same_instance', host=host, session=session, run_id=rid, transcript_path=path)
    value['generation'] = pm.command_evidence.maintenance(root).get('generation')
    if (stage := assignment.get('practice_stage')) is not None:
        need(isinstance(stage, dict) and all(pm.nonempty(stage.get(key)) for key in ('role', 'current'))
             and pm.strings(stage.get('scope')) and stage['scope'], 'INVALID_REQUEST', '承接须绑定专业阶段及范围')
        value['practice_stage'] = {key: stage[key] for key in ('role', 'current', 'scope')}
    if assignment.get('writes_business') is True:
        paths = assignment.get('paths')
        need(pm.strings(paths) and paths, 'INVALID_REQUEST', '写业务的承接须有获准输出')
        for name in paths:
            pm.local(root, name)
        value.update(writes_business=True, paths=paths)
        if 'confirmer' in assignment:
            confirmer = assignment['confirmer']
            need(pm.nonempty(confirmer) and '\n' not in confirmer, 'INVALID_REQUEST', '确认人须为一个名字')
            value['confirmer'] = confirmer
    with _single_store(root, database).session(immediate=True) as db:
        for (raw,) in db.fetch_all('single.stops'):
            held = json.loads(raw)
            need(not ((held['occupied'] or not held.get('host_children')) and held['task_id'] == assignment['task_id'] and held['run_id'] != rid),
                 'RUN_ACTIVE', '停止待核：旧子运行仍占用此任务')
        need(not any(prior.get('handoff') and not prior.get('closed_at') and prior['run_id'] != rid
                     and prior['task_id'] == assignment['task_id']
                     for (raw,) in db.fetch_all('single.receipts') if (prior := json.loads(raw))),
             'RUN_ACTIVE', '先完成旧运行正在交回的版本')
        prior = db.fetch_one('single.receipt', rid)
        need(not prior or {k: v for k, v in json.loads(prior[0]).items() if k != 'received_at_ns'} == value, 'OWNER_MISMATCH', '原运行已绑定承接者及输入版本')
        if not prior:
            intake = pm.admission.load_gate().tone.practice.intake
            intake.workspace.capture_write_baseline(root, intake.evidence)
            value['received_at_ns'] = time.time_ns()
            db.apply('single.add_receipt', rid, pm.canon(value))
        else:
            value = json.loads(prior[0])
    return {'task_received': value}


def single_observation(root):
    intake = pm.admission.load_gate().tone.practice.intake
    try:
        observed = intake.workspace.write_snapshot(root, intake.evidence)
        return None if observed['errors'] else intake.evidence.digest(observed)
    except (OSError, ValueError, KeyError, TypeError):
        return None


def host_single_stop(project, host, hook, rid, child, *, host_children=None):
    """Freeze and retain occupancy until a host callback and unchanged files are both recorded."""
    root = Path(project).resolve()
    session, _ = single_context(root, host, hook)
    database = single_database(root)
    need(database.is_file() and pm.nonempty(child), 'INVALID_REQUEST', '须有在案承接与子运行号')
    with _single_store(root, database).session(immediate=True) as db:
        saved = db.fetch_one('single.receipt', rid)
        receipt = json.loads(saved[0]) if saved else {}
        need((receipt.get('host'), receipt.get('session')) == (host, session),
             'OWNER_MISMATCH', '停工须绑定原承接者')
        key = pm.canon([rid, child])
        row = db.fetch_one('single.stop', key)
        value = json.loads(row[0]) if row else dict(run_id=rid, task_id=receipt['task_id'], child=child, host=host, session=session,
                        state='停止待核', occupied=True, observation=single_observation(root))
        db.apply('single.save_stop', key, pm.canon(value))
        stops = {row['child']: row for _, raw in db.fetch_all('single.stops_by_id')
                 if (row := json.loads(raw))['run_id'] == rid}
        inventory = next((row['host_children'] for row in stops.values() if 'host_children' in row), None)
        if host_children is not None:
            need(pm.strings(host_children) and set(stops) <= set(host_children)
                 and (inventory is None or set(inventory) <= set(host_children)),
                 'INVALID_REQUEST', '宿主须给本运行完整子运行清单')
            inventory = sorted(set(host_children))
            for name in inventory:
                if name not in stops:
                    stops[name] = dict(value, child=name, ended_at=None)
                    stops[name].update(state='停止待核', occupied=True)
        complete = (inventory is not None and set(stops) == set(inventory)
                    and all(row.get('ended_at') and row.get('observation') for row in stops.values()))
        if complete:
            observation = single_observation(root)
            complete = all(row['observation'] == observation for row in stops.values())
        for name, row in stops.items():
            if inventory is not None:
                row['host_children'] = inventory
            row.update(state='已停' if complete else '停止待核', occupied=not complete)
            db.apply('single.save_stop', pm.canon([rid, name]), pm.canon(row))
        value = stops[child]
        return value


def host_child_ended(project, host, terminal):
    """Only the host adapter calls this after observing actual child termination."""
    root = Path(project).resolve()
    database = single_database(root)
    if not database.is_file() or not terminal.get('cwd') or not Path(terminal['cwd']).resolve().is_relative_to(root):
        return
    with _single_store(root, database).session(immediate=True) as db:
        for key, raw in db.fetch_all('single.stops_by_id'):
            value = json.loads(raw)
            if ((host, terminal.get('session_id'), terminal.get('agent_id')) ==
                    (value['host'], value['session'], value['child']) and not value.get('ended_at')):
                value['ended_at'] = pm.now()
                db.apply('single.update_stop', pm.canon(value), key)


def _record_write_reply(project, principal, task_id, display_id, message_id, decision, read_original, *, binding):
    """Host-only bridge. The provider must read original messages and displays from the authenticated front desk."""
    root = Path(project).resolve()
    _, who = access(root, principal)
    # Open before taking TRANSACTIONS, finish the transaction before releasing it.
    with ExitStack() as scope:
        db = scope.enter_context(pm.session(root))
        with TRANSACTIONS, scope.pop_all():
            db.begin()
            config, tasks = pm.config(db), pm.task_map(db)
            need(who['actor'] == (config.get('frontdesk_actor') or config['pm_actor']),
                 'UNAUTHORIZED', 'the configured front desk verifies original replies')
            display = read_original(display_id)
            task = tasks[task_id]
            version = pm.platform.binding(pm.api(), root, db, task, tasks)
            scope = (task.get('practice_stage') or {}).get('scope') or [task_id]
            revision = task['work_revision']
            generation = pm.integrity.freeze_generation(db, task_id)
            need(display and display['id'] == display_id and display['version'] == version and display['scope'] == scope
                 and display.get('work_revision') == revision and display.get('freeze_generation') == generation,
                 'STALE_REVISION', 'show the current task version and exact scope first')
            def authorized(person, scope):
                return pm.authorized(person, [task_id], tasks, pm.roster(root)) is not False
            evidence = pm.admission.load_gate().tone.evidence
            value = evidence.verify_write_reply(message_id, display, decision, read_original, authorized)
            key = hashlib.sha256(pm.canon([display.get('conversation'), message_id]).encode()).hexdigest()
            value.update(id=key, task_id=task_id, work_revision=revision, freeze_generation=generation, **binding)
            value['generation'] = pm.command_evidence.maintenance(root).get('generation')
            value['message_id'] = json.loads(pm.canon(value['message_id']))
            value['display_id'] = json.loads(pm.canon(value['display_id']))
            if decision == 'revoke':
                old = pm.integrity.records(db, 'write_decision').get(binding['revokes'])
                need(old and old.get('person') == value['person'] and old.get('task_id') == task_id,
                     'UNAUTHORIZED', '撤回需绑定原决定与授权人')
                pm.integrity.save(pm.api(), db, 'write_decision', dict(old, revoked=True))
            before = pm.integrity.records(db, 'write_decision').get(key)
            need(before is None or all(before.get(k) == v for k, v in value.items()), 'IDEMPOTENCY_CONFLICT', 'reply already bound to another displayed version')
            value = before or dict(value, at=pm.now(), revoked=False)
            pm.integrity.save(pm.api(), db, 'write_decision', value)
            return value


def frontdesk_decision(*, kind):
    """The multiplayer frontend has no authenticated human message channel."""
    need(kind == 'confirm', 'UNSUPPORTED', '多人平台缺可信人身份，不能登记例外或撤回')
    return {'tier': '部分受控', 'reason': '确认凭会话自记'}


def attributed(root, guard, host, session, path, shown, reply, *, recovery=False):
    """Apply the identity policy to one reply; refuse when it does not speak for the named confirmer."""
    messages = guard.transcript_messages(host, Path(path), session)
    person, label, refusal = guard.reply_identity(root, shown, reply, messages or (), host)
    need(not refusal, 'UNAUTHORIZED', refusal or '')
    return dict(reply, person=person, evidence=label)


def frontdesk_principal(root, host=None, session=None):
    """The front desk is named by protected project configuration, never by the hook or the caller. Given a host
    session, that session must be one the configuration binds to the front desk (principal `sessions`)."""
    data = json.loads(pm.local(root, CONFIG).read_text(encoding='utf-8'))
    need(data.get('schema') == SPEC, 'INVALID_CONFIG', 'platform access schema mismatch')
    with pm.session(root, readonly=True) as db:
        config = pm.config(db)
    actor = config.get('frontdesk_actor') or config['pm_actor']
    found = [name for name, who in data.get('principals', {}).items()
             if isinstance(who, dict) and who.get('active') is True and who.get('actor') == actor]
    need(len(found) == 1, 'UNAUTHORIZED', '受保护配置须恰好指定一个在任前台')
    if host is not None:
        bound = data['principals'][found[0]].get('sessions')
        how = ('本项目由外层平台托管，请平台登记' if load('write_guard').platform_adapters(root) else
               '请本人关掉宿主，在系统终端里用安装本包的 install.py 绑定：python3 install.py --target '
               f'<项目目录> --frontdesk-session {host}:{session} --apply（不要在宿主会话里运行）')
        need(isinstance(bound, list) and {'host': host, 'session': session} in bound, 'UNAUTHORIZED',
             f'前台通道待接入：受保护配置没有把本宿主会话绑定为前台（{CONFIG} 里前台主体的 sessions）；{how}；'
             '只有绑定的前台会话能登记决定')
    return found[0]


def run_session(root, host, session):
    """A session bound to a run is a work session; it never registers decisions."""
    with pm.session(root, readonly=True) as db:
        return any((binding.get('host'), binding.get('session')) == (host, session)
                   for binding in pm.integrity.records(db, 'native_run_binding').values())


def team_display(root, task_id):
    with pm.session(root, readonly=True) as db:
        tasks = pm.task_map(db)
        task = tasks[task_id]
        return dict(decision='confirm', version=pm.platform.binding(pm.api(), root, db, task, tasks),
                    scope=(task.get('practice_stage') or {}).get('scope') or [task_id], omitted_item=None,
                    decision_ref=None, work_revision=task['work_revision'],
                    freeze_generation=pm.integrity.freeze_generation(db, task_id))


def team_display_line(root, task_id):
    return pm.canon(team_display(root, task_id))


def team_card(root, task_id, confirmer):
    guard = load('write_guard')
    need(pm.nonempty(confirmer) and '\n' not in confirmer, 'INVALID_REQUEST', '确认卡须点名确认人')
    shown = team_display(root, task_id)
    return '\n'.join(['写正式文件前请确认', f'任务：{task_id}（第 {shown["work_revision"]} 版）',
                      '范围：' + '、'.join(shown['scope']), f'确认人：{confirmer}',
                      f'同意就回：{guard.CONFIRM_WORD}', '要改就回：需要进行调整，进入调整对话', pm.canon(shown)])


def host_resume_after_tamper(project, host, hook, *, display_id, message_id, principal=None):
    root, guard = Path(project).resolve(), load('write_guard')
    binding = guard.frontdesk_binding(root, host, hook, recovery=True)
    need(binding, 'UNAUTHORIZED', '缺可信前台会话')
    if guard.ledger_store_for(root, 'tasks').present():
        need(principal in (None, frontdesk_principal(root, host, binding[0])), 'UNAUTHORIZED', '须由项目指定前台登记')
    session, path = binding
    evidence = guard.ledger_evidence()
    with evidence.writing(root):
        stop = guard.read(root / guard.STOP, None)
        shown, reply = (guard.original_message(root, host, session, dict(path=path, message_id=key), recovery=True)
                        for key in (display_id, message_id))
        need(stop and shown and reply and shown['role'] == 'assistant' and
             pm.canon(dict(action='resume_after_tamper', **stop)) in shown['text'].splitlines(),
             'STALE_REVISION', '须展示当前停工记录')
        reply = attributed(root, guard, host, session, path, shown, reply, recovery=True)
        roster = pm.roster(root)
        decision = evidence.verify_write_reply(message_id,
            dict(shown, person=reply['person'], scope=stop['files'], version=evidence.digest(stop)),
            'confirm', lambda _: reply, lambda person, _: not roster or 'project' in roster['people'].get(person, {}).get('decides', []))
        decision['evidence'] = reply['evidence']
        for name in stop['files']:
            if name.endswith('.sqlite3'):
                known = guard.read(root / guard.KNOWN, {})
                expected = guard.protected_writes(root).get(name) or known.get('files', known).get(name)
                need(expected == guard.ledger_schema(root / name),
                     'STALE_REVISION', '须先恢复受保护的台账结构')
        for name in stop['files']:
            if not name.endswith('.sqlite3'):
                guard.record_write(root, name, guard.protected_file_digest(root, root / name), 'frontdesk_resume')
        guard.append(root, dict(action='resume_after_tamper', transcript_path=path, **decision))
        (root / guard.STOP).unlink()
    return decision


def host_frontdesk_decision(project, principal, host, hook, *, task_id=None, intake_request=None, run_id=None,
                            display_id, message_id, kind, omitted_item=None, decision_ref=None):
    """In-process entry for a host frontend adapter. Hook context stays on the host side."""
    root = Path(project).resolve()
    guard = load('write_guard')
    binding = guard.frontdesk_binding(root, host, hook)
    if not binding:
        return frontdesk_decision(kind=kind)
    session, path = binding
    transcript_ref = {'path': path, 'message_id': message_id}
    reply = guard.original_message(root, host, session, transcript_ref)
    shown = guard.original_message(root, host, session, {'path': path, 'message_id': display_id})
    if not reply or not shown or reply['role'] != 'user':
        return frontdesk_decision(kind=kind)
    need(shown['role'] == 'assistant', 'INVALID_REQUEST', '展示必须来自前台原消息')
    reply = attributed(root, guard, host, session, path, shown, reply)
    person = reply['person']
    if run_id is not None:
        need(kind == 'confirm' and task_id is None and intake_request is None,
             'INVALID_REQUEST', '单对话写权须单独确认本次承接')
        return single_run_decision(root, host, session, run_id, reply, shown, transcript_ref)
    if intake_request is not None:
        need(not pm.admission.load_write_guard().ledger_store_for(root, 'tasks').present(strict=False), 'UNSUPPORTED', '多人平台缺可信人身份')
        return single_decision(root, host, intake_request, reply, shown, transcript_ref, kind, omitted_item, decision_ref)
    need(principal == frontdesk_principal(root, host, session), 'UNAUTHORIZED', '前台由受保护配置认定')
    need(not run_session(root, host, session), 'UNAUTHORIZED', '工作会话不能登记决定')
    with pm.session(root) as db:
        tasks = pm.task_map(db)
        task = tasks[task_id]
        scope = (task.get('practice_stage') or {}).get('scope') or [task_id]
        version = pm.platform.binding(pm.api(), root, db, task, tasks)
        revision = task['work_revision']
        generation = pm.integrity.freeze_generation(db, task_id)
    previous = None
    if kind == 'revoke':
        with pm.session(root, readonly=True) as db:
            previous = pm.integrity.records(db, 'write_decision').get(decision_ref)
        need(previous and previous.get('person') == person and previous.get('task_id') == task_id
             and previous.get('decision') in {'standing', 'omit', 'skip'}, 'UNAUTHORIZED', '撤回需绑定原决定与授权人')
        omitted_item = previous['omitted_item']
    # The same structured payload is rendered by the frontend and verified in the native display.
    displayed = dict(decision=kind, version=version, scope=scope, omitted_item=omitted_item,
                     decision_ref=decision_ref, work_revision=revision, freeze_generation=generation)
    need(pm.canon(displayed) in shown['text'].splitlines(), 'STALE_REVISION', '展示原文未绑定本版及确切范围')
    reply_id = (transcript_ref['path'], reply['id'])
    display_id = (path, shown['id'])
    need(display_id != reply_id and display_id[0] == reply_id[0], 'INVALID_REQUEST', '须引用同一前台会话')
    display = dict(shown, id=display_id, person=person, scope=scope, version=version, omitted_item=omitted_item,
                   work_revision=revision, freeze_generation=generation)
    reply = dict(reply, id=reply_id)
    bound = dict(transcript_ref=transcript_ref, display_sha256=hashlib.sha256(shown['text'].encode()).hexdigest(),
                 revokes=decision_ref if previous else None)
    result = _record_write_reply(root, principal, task_id, display_id, reply_id, kind,
                                {display_id: display, reply_id: reply}.get, binding=bound)
    return dict(result, decision_ref=result['id'])


def single_decision(root, host, request, reply, shown, transcript_ref, kind, omitted_item, decision_ref):
    database = single_database(root)
    need(database.is_file(), 'UNAUTHORIZED', '须先由当前宿主会话实际承接')
    intake = pm.admission.load_gate().tone.practice.intake
    evidence = intake.evidence
    roster = pm.roster(root)
    if roster:
        profession, _ = pm.admission.load_gate().framework(root, request['role'], request['current'])
        need(bool({profession, 'project'} & set(roster['people'].get(reply['person'], {}).get('decides', []))),
             'UNAUTHORIZED', '原话作者无本专业决定权')
    scope, version = request['scope'], intake.request_version(request)
    with _single_store(root, database).session(immediate=True) as db:
        receipts = [json.loads(raw) for (raw,) in db.fetch_all('single.receipts')]
        generation = evidence.maintenance(root).get('generation')
        source = next((row for row in reversed(receipts) if row.get('generation') == generation
                       and not row.get('closed_at') and not row.get('handoff') and row.get('outcome') == 'received'
                       and (row['host'], row['session'], row['transcript_path']) ==
                       (host, reply['conversation'], transcript_ref['path'])), None)
        need(source,
             'UNAUTHORIZED', '当前宿主会话尚未实际承接')
        previous = db.fetch_one('single.decision', decision_ref)
        original = json.loads(previous[0]) if previous else {}
        if kind == 'revoke':
            need(original.get('person') == reply['person'] and original.get('version') == version
                 and original.get('decision') in {'standing', 'omit', 'skip'}, 'UNAUTHORIZED', '撤回须绑定原决定与授权人')
            omitted_item = original['omitted_item']
        elif kind in {'standing', 'omit', 'skip'}:
            preview = intake.evaluate(root, {k: v for k, v in request.items() if k != 'decision_ref'})
            need(omitted_item in preview['missing_items'], 'INVALID_REQUEST', '须点名本请求的确切缺项')
            if kind == 'standing':
                need(omitted_item in {'baseline.missing', 'baseline.reference'}, 'INVALID_REQUEST', '常设委托须限于小修基线缺项')
        return save_single_decision(db, evidence, reply, shown, transcript_ref, kind, scope, version,
                                    omitted_item, decision_ref, original, role=request['role'], stage=request['current'], source=source)


def save_single_decision(db, evidence, reply, shown, transcript_ref, kind, scope, version,
                         omitted_item, decision_ref, original, *, role, stage, source=None):
    db = pm.integrity._ledger.as_session(db)
    displayed = dict(decision=kind, version=version, scope=scope, omitted_item=omitted_item, decision_ref=decision_ref)
    need(pm.canon(displayed) in shown['text'].splitlines(), 'STALE_REVISION', '展示原文未绑定本版及确切范围')
    display = dict(shown, version=version, scope=scope, omitted_item=omitted_item, person=reply['person'])
    value = evidence.verify_write_reply(reply['id'], display, kind, lambda _: reply, lambda *_: True)
    key = evidence.digest(transcript_ref)
    value['generation'] = evidence.maintenance(db.ledger_path().parents[2]).get('generation')
    if source:
        value['authorization'] = {k: source[k] for k in ('run_id', 'host', 'session', 'transcript_path')}
    value.update(id=key, at=pm.now(), revoked=False, role=role, stage=stage,
                 display_sha256=hashlib.sha256(shown['text'].encode()).hexdigest(), transcript_ref=transcript_ref)
    saved = db.fetch_one('single.decision', key)
    if saved:
        previous = json.loads(saved[0])
        need(all(previous.get(k) == v for k, v in value.items() if k not in {'at', 'revoked'}),
             'IDEMPOTENCY_CONFLICT', '原话已登记')
        return dict(previous, decision_ref=key)
    if kind == 'revoke':
        db.apply('single.update_decision', pm.canon(dict(original, revoked=True)), decision_ref)
    db.apply('single.add_decision', key, pm.canon(value))
    return dict(value, decision_ref=key)


def single_run_decision(root, host, session, run_id, reply, shown, ref):
    session_key = (host, session)
    evidence = pm.admission.load_gate().tone.evidence
    with _single_store(root, single_database(root)).session(existing=True, immediate=True) as db:
        guard = load('write_guard')
        receipt = guard.single_current_receipt(db, run_id, *session_key)
        need(receipt and receipt.get('writes_business') and receipt['transcript_path'] == ref['path'],
             'UNAUTHORIZED', '缺本版允许写业务的在任接单')
        roster = pm.roster(root)
        need(not roster or 'project' in roster['people'].get(reply['person'], {}).get('decides', []),
             'UNAUTHORIZED', '原话作者无项目决定权')
        return save_single_decision(db, evidence, reply, shown, ref, 'confirm', receipt['paths'],
                                    evidence.digest(receipt), None, None, {}, role='same_instance', stage='write')


def single_write_session(project, host, hook):
    root = Path(project).resolve()
    session, _ = single_context(root, host, hook)
    return root, session, single_database(root)


def host_single_grant(project, host, hook, run_id, decision_ref):
    """Explicit entry: grant from a recorded confirmation. It names the reply only; the one grant writer below
    reads the original display and reply and the current probe itself, and uses the reply up as the guard does."""
    root = Path(project).resolve()
    session, path = single_context(root, host, hook)
    with _single_store(root, single_database(root)).session(existing=True) as db:
        row = db.fetch_one('single.decision', decision_ref)
    decision = json.loads(row[0]) if row else {}
    pm.command_evidence.check_generation(root, decision)
    need(decision.get('decision') == 'confirm' and decision.get('revoked') is False
         and (decision.get('transcript_ref') or {}).get('path') == path, 'UNAUTHORIZED', '缺本会话的可信确认')
    return host_reply_grant(root, host, session, path, run_id, decision['display_id'], decision['message_id'])


def host_reply_grant(root, host, session, path, run_id, display_id, reply_id, *, dry=False):
    """The one grant writer. It takes references only and reads the rest itself: the current probe, the protected
    session record, and the person's final answer to the latest card. Every grant entry comes here, so every one
    checks child sessions, uses the reply up once and leaves the same delivery notes.
    dry: run every check and record nothing, for a call that must not claim the grant (a shell call)."""
    guard = load('write_guard')
    entry = guard.load_entry()
    evidence = pm.admission.load_gate().tone.evidence
    probe = guard.status(root, host, session)
    need(probe.get('passed') and probe.get('nonce') and not probe.get('protection_failed')
         and probe.get('transcript_path') == str(path), 'UNAUTHORIZED', '本次写权缺有效自检')
    findings = guard.child_session_findings(host, session)
    if findings:
        guard.append(root, dict(action='child_session_refused', host=host, session=session, findings=findings,
                                at=time.time_ns()))
        need(False, 'UNAUTHORIZED', '疑似由本项目另一宿主会话起的子会话，不授予：' + '；'.join(findings))
    if guard.process_ancestry() is None and not dry:  # best effort only: shown in the tier and named at delivery
        guard.append(root, dict(action='child_session_unknown', host=host, session=session,
                                findings=[guard.ANCESTRY_UNKNOWN], at=time.time_ns()))
    key = evidence.digest([str(path), reply_id])
    with _single_store(root, single_database(root)).session(existing=True, immediate=True) as db:
        receipt = guard.single_current_receipt(db, run_id, host, session)
        need(receipt and receipt.get('writes_business') and receipt['transcript_path'] == path,
             'UNAUTHORIZED', '缺本版允许写业务的在任接单')
        used = frozenset(k for (k,) in db.fetch_all('single.reply_ids')) if db.has_table('replies') else frozenset()
        line = pm.canon(dict(decision='confirm', version=evidence.digest(receipt), scope=receipt['paths'],
                             omitted_item=None, decision_ref=None))
        shown, reply, refusal = entry.latest_answer(root, host, session, path, line, used,
                                                    card=entry.single_card(receipt))
        need(refusal is None, 'UNAUTHORIZED', refusal or '')
        need((shown['id'], reply['id']) == (display_id, reply_id), 'STALE_REVISION', '引用的不是本卡当前的最终答复')
        need(guard.display_confirmer(shown['text']) == receipt.get('confirmer'), 'UNAUTHORIZED',
             '确认卡须点名接单写明的确认人，并写明回法"确认，可继续"')
        roster = pm.roster(root)
        need(not roster or 'project' in roster['people'].get(reply['person'], {}).get('decides', []),
             'UNAUTHORIZED', '确认人无项目决定权')
        ref = {'path': str(path), 'message_id': reply['id']}
        decision = save_single_decision(db, evidence, reply, shown, ref, 'confirm', receipt['paths'],
                                        evidence.digest(receipt), None, None, {}, role='same_instance', stage='write')
        grant_id = 'grant-' + key[:32]
        for gid, raw in db.fetch_all('single.grants_by_id'):
            older = json.loads(raw)
            if older['run_id'] == run_id and not older.get('consumed') and older.get('revoked') is False:
                db.apply('single.update_grant', pm.canon(dict(older, consumed=True, superseded_by=grant_id)), gid)
        stops = sum(json.loads(raw)['task_id'] == receipt['task_id'] for (raw,) in db.fetch_all('single.stops'))
        value = dict(id=grant_id, run_id=run_id, host=host, session=session, project=str(root),
                     receipt=evidence.digest(receipt), decision=decision['decision_ref'], display_id=shown['id'],
                     reply_id=reply['id'], version=evidence.digest(receipt), paths=receipt['paths'],
                     work_revision=receipt['work_revision'], freeze_generation=stops, nonce=probe['nonce'],
                     person=reply['person'], evidence=reply.get('evidence'), revoked=False, consumed=False,
                     ceiling=guard.tier_ceiling(root, host, reply), at_ns=time.time_ns(), generation=receipt.get('generation'))
        need(guard.single_live_grant(root, db, value, [], probe), 'UNAUTHORIZED', '缺本次可信确认或接单已冻结')
        need(db.consume('replies', key, pm.canon(dict(grant=grant_id, at=pm.now()))),
             'IDEMPOTENCY_CONFLICT', '这句确认已用过')
        if dry:
            db.rollback()
            return value
        db.apply('single.add_grant', grant_id, pm.canon(value))
    if value['evidence'] == guard.PROGRAM_LABEL:
        guard.append(root, dict(action='program_grant', host=host, session=session, grant=grant_id,
                                evidence=value['evidence'], at=time.time_ns()))
    return value


def host_single_revoke(project, host, hook, grant_id):
    root, session, database = single_write_session(project, host, hook)
    with _single_store(root, database).session(existing=True, immediate=True) as db:
        row = db.fetch_one('single.grant', grant_id)
        grant = json.loads(row[0]) if row else {}
        need((grant.get('host'), grant.get('session')) == (host, session), 'UNAUTHORIZED', '写权不属于本会话')
        grant['revoked'] = True
        db.apply('single.update_grant', pm.canon(grant), grant_id)
    return grant


def host_single_stage(project, host, hook, run_id, state, *, seal=True):
    """Validate or seal a production stage in its accepting host session."""
    root = Path(project).resolve()
    session, path = single_context(root, host, hook)
    gate = pm.admission.load_gate()
    assignment = dict(run_id=run_id, host=host, session=session, transcript_path=path,
                      handoff=gate.tone.evidence.digest(state) if seal else None)
    return gate.check(root, state, seal=seal, single_assignment=assignment)


def host_single_close(project, host, hook, run_id):
    root, session, _ = single_write_session(project, host, hook)
    return load('write_guard').close_single_receipt(root, run_id, host, session)


def host_single_write_output(project, host, hook, output):
    root, session, database = single_write_session(project, host, hook)
    guard = load('write_guard')
    with _single_store(root, database).session(existing=True, immediate=True) as db:
        grant_id, name, content = output['grant_id'], output['path'], output['content']
        need(isinstance(content, str) and len(content.encode('utf-8')) <= 1024 * 1024,
             'INVALID_REQUEST', 'bounded text output required')
        row = db.fetch_one('single.grant', grant_id)
        grant = json.loads(row[0]) if row else {}
        path = pm.local(root, name)
        probe = guard.status(root, host, session)
        need((grant.get('host'), grant.get('session')) == (host, session)
             and guard.single_live_grant(root, db, grant, [path], probe), 'UNAUTHORIZED', '没有本目标的当前写权')
        secure_write_output(path, content)
        name = pm.admission.canonical_input(name)
        result = dict(path=name, sha256=hashlib.sha256(content.encode('utf-8')).hexdigest())
        grant.setdefault('outputs', {})[name] = dict(result, run_id=grant['run_id'], grant_id=grant_id,
                                                      written_at_ns=time.time_ns())
        if probe.get('resume') is None:
            grant['consumed'] = True
        db.apply('single.update_grant', pm.canon(grant), grant_id)
        return result


def canonical_root_delta(root, delta):
    action, label, name = delta['action'], delta['label'], delta['path']
    need(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]*', label) and label != 'project',
         'INVALID_REQUEST', '须给独立登记根标识')
    path = (root / name).resolve()
    need(path != root and not root.is_relative_to(path), 'INVALID_REQUEST', '不能更改项目根或其祖先的登记')
    fields = dict(action=action, label=label, path=str(path))
    if action == 'replace_output':
        fields['previous'] = str((root / delta['previous']).resolve())
    need(set(delta) == set(fields), 'INVALID_REQUEST', '根调整只收变更类型、标识和具体目录')
    need(action == 'remove_business' or path.is_dir(), 'INVALID_REQUEST', '登记目录不可读')
    return fields


def apply_write_root(root, delta, guard, evidence, reply=None):
    action, label, path = (delta[key] for key in ('action', 'label', 'path'))
    with evidence.writing(root):
        registry = root / (guard.REGISTRIES[1] if action == 'replace_output' else guard.ROOTS)
        need(registry == registry.resolve() and (not registry.exists() or registry.stat().st_nlink == 1),
             'INVALID_REQUEST', '根登记路径不安全')
        value = guard.read(registry, {})
        business = value.get('business', {})
        if action == 'add_business':
            target = guard.folded_path(Path(path))
            need(not any(target.is_relative_to(guard.folded_path(root / name))
                         for name in ('management', 'external', 'exchange')),
                 'INVALID_REQUEST', '业务根不得登记于 management、external 或 exchange')
            need(label not in business and all((root / old).resolve() != Path(path) for old in business.values()),
                 'INVALID_REQUEST', '工作树标识或目录已登记')
            value['business'] = dict(business, **{label: path})
        elif action == 'remove_business':
            need(label in business and (root / business[label]).resolve() == Path(path),
                 'STALE_REVISION', '登记根或真实目录已变化')
            value['business'] = {k: v for k, v in business.items() if k != label}
        elif action == 'add_nonbusiness':
            value['nonbusiness'] = list(dict.fromkeys([*value.get('nonbusiness', []), path]))
        else:
            paths = value.get('roots', [])
            previous = Path(delta['previous'])
            need(sum((root / old).resolve() == previous for old in paths) == 1,
                 'STALE_REVISION', '原成果目录已变化或不唯一')
            value['roots'] = [path if (root / old).resolve() == previous else old for old in paths]
        if reply:
            name = guard.STATE + '/root-decisions/' + evidence.digest(reply['transcript_ref']) + '.json'
            evidence.publish_immutable(root, name, pm.canon(reply))
        guard.save(registry, value)
        guard.record_write(root, registry.relative_to(root).as_posix(), guard.sha(registry), 'write_root')
    return delta


def register_write_root(project, delta):
    root = Path(project).resolve()
    need(delta.get('action') == 'add_business', 'UNAUTHORIZED', '缩小受管范围须由宿主前台登记')
    return apply_write_root(root, canonical_root_delta(root, delta), load('write_guard'),
                            pm.admission.load_gate().tone.evidence)


def host_write_root(project, host, hook, delta, *, display_id, message_id):
    root = Path(project).resolve()
    need(not pm.admission.load_write_guard().ledger_store_for(root, 'tasks').present(strict=False),
         'UNSUPPORTED', '多人平台缺可信人身份，不能缩小受管范围')
    session, path = single_context(root, host, hook)
    delta = canonical_root_delta(root, delta)
    need(delta['action'] in {'remove_business', 'add_nonbusiness', 'replace_output'},
         'INVALID_REQUEST', '未知缩小受管范围的操作')
    guard = load('write_guard')
    ref = {'path': path, 'message_id': message_id}
    shown = guard.original_message(root, host, session, dict(ref, message_id=display_id))
    reply = guard.original_message(root, host, session, ref)
    need(shown and shown['role'] == 'assistant' and pm.canon(delta) in shown['text'].splitlines(),
         'STALE_REVISION', '展示须绑定登记根、真实目录与变更类型')
    need(reply, 'UNAUTHORIZED', '缺宿主原话')
    reply = attributed(root, guard, host, session, path, shown, reply)
    roster = pm.roster(root)
    def authorized(person, scope):
        return not roster or 'project' in roster['people'].get(person, {}).get('decides', [])
    evidence = pm.admission.load_gate().tone.evidence
    display = dict(shown, person=reply['person'], scope=[delta['label'], delta['path']],
                   version=evidence.digest(delta))
    decision = evidence.verify_write_reply(message_id, display, 'confirm', lambda _: reply, authorized)
    decision.update(change=delta, transcript_ref=ref, display_sha256=hashlib.sha256(shown['text'].encode()).hexdigest())
    return apply_write_root(root, delta, guard, evidence, decision)


def host_affair_decision(project, host, hook, approval, *, display_id, message_id):
    """Record a concrete root-external operation from the protected frontend transcript."""
    root = Path(project).resolve()
    guard = load('write_guard')
    binding = guard.frontdesk_binding(root, host, hook)
    need(binding, 'UNAUTHORIZED', '缺本会话的宿主自检绑定')
    need(isinstance(approval, dict) and set(approval) == {'action', 'tool', 'path', 'count'}
         and approval['action'] == 'affair_write' and approval['tool'] in guard.affair_tools(host)
         and type(approval['count']) is int and approval['count'] > 0
         and isinstance(approval['path'], str), 'INVALID_REQUEST', '须列明外务动作、具体路径与次数')
    path = Path(approval['path'])
    need(path.is_absolute() and path == path.resolve() and guard.affair_target(root, path)
         and guard.scope(root, path, {}) == 'business', 'INVALID_REQUEST', '须为未登记且未受保护的根外路径')
    session, transcript = binding
    ref = {'path': transcript, 'message_id': message_id}
    shown = guard.original_message(root, host, session, dict(ref, message_id=display_id))
    reply = guard.original_message(root, host, session, ref)
    need(shown and shown['role'] == 'assistant' and pm.canon(approval) in shown['text'].splitlines()
         and reply, 'UNAUTHORIZED', '须有本件展示和可核验的用户原话')
    reply = attributed(root, guard, host, session, transcript, shown, reply)
    evidence = pm.admission.load_gate().tone.evidence
    display = dict(shown, version=evidence.digest(approval), scope=[str(path)], person=reply['person'])
    verified = evidence.verify_write_reply(message_id, display, 'confirm', lambda _: reply, lambda *_: True)
    value = dict(approval, host=host, session=session, transcript_ref=ref, person=verified['person'],
                 generation=evidence.maintenance(root).get('generation'),
                 display_sha256=hashlib.sha256(shown['text'].encode()).hexdigest())
    key = evidence.digest(ref)
    store = guard.affairs_store(root)
    store.path.parent.mkdir(parents=True, exist_ok=True)
    with store.session(immediate=True) as db:
        row = db.fetch_one('affairs.permission', key)
        need(not row or json.loads(row[0]) == value, 'IDEMPOTENCY_CONFLICT', '原话已登记为另一项外务')
        db.apply('affairs.add_permission', key, pm.canon(value), approval['count'])
    return dict(value, decision_ref=key)


def secure_write_output(path, content):
    """Keep traversal, temporary creation and replacement on no-follow directory handles."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open(path.anchor, flags)
    temporary = None
    try:
        for part in path.parent.parts[1:]:
            try:
                child = os.open(part, flags, dir_fd=directory)
            except FileNotFoundError:
                try:
                    os.mkdir(part, dir_fd=directory)
                except FileExistsError:
                    pass
                child = os.open(part, flags, dir_fd=directory)
            os.close(directory)
            directory = child
        name = '.matrix-output-' + secrets.token_hex(16)
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
        temporary = name
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            stream.write(content)
        need(os.path.samestat(os.fstat(directory), os.stat(path.parent, follow_symlinks=False)),
             'STALE_REVISION', '目标父目录已替换')
        os.replace(name, path.name, src_dir_fd=directory, dst_dir_fd=directory)
        temporary = None
    finally:
        if temporary:
            os.unlink(temporary, dir_fd=directory)
        os.close(directory)


def write_run_output(root, db, run, output):
    pm.command_evidence.check_generation(root, run)
    """Controller-side file write under the transaction shared with freeze and revocation."""
    db = pm.integrity._ledger.as_session(db)
    need(isinstance(output, dict) and output.keys() == {'grant_id', 'path', 'content'},
         'INVALID_REQUEST', 'write_output requires grant_id, path and content')
    content = output['content']
    need(pm.nonempty(output['grant_id']) and pm.nonempty(output['path'])
         and isinstance(content, str) and len(content.encode('utf-8')) <= 1024 * 1024,
         'INVALID_REQUEST', 'bounded text output required')
    need(db.has_table('write_grants'),
         'UNAUTHORIZED', '没有当前运行写权')
    row = db.fetch_one('tasks.grant', output['grant_id'])
    need(row, 'UNAUTHORIZED', '没有当前运行写权')
    path = pm.local(root, output['path'])
    pm.admission.live_write_grant(pm.api(), root, db, json.loads(row[0]), run, [path])
    evidence = pm.command_evidence
    label, folder, relative = evidence.root_reference(root, output['path'])
    result = dict(path=evidence.relative_reference(label, folder, folder / relative),
                  sha256=hashlib.sha256(content.encode()).hexdigest())
    secure_write_output(path, content)
    pm.integrity.save(pm.api(), db, 'authorized_output',
                      dict(result, id=result['path'], grant_id=output['grant_id'], at=pm.now(),
                           run_id=run.get('id'), written_at_ns=time.time_ns()))
    return result


def issue_run(project, run_id, ttl=3600):
    """Trusted controller only, after an actual start receipt. Return the secret once,
    outside protocol responses/events, for a dedicated host channel. No task packet storage.
    """
    root = Path(project).resolve()
    need(type(ttl) in {int,float} and 0 < ttl <= 86400, 'INVALID_REQUEST', 'bounded execution expiry required')
    # Project lock first: opening the credential ledger takes it, and a read transaction that waits for it
    # blocks the writer that its holder is waiting for.
    with TRANSACTIONS, pm.command_evidence.project_lock(root), pm.session(root, readonly=True) as db:
        db.begin(immediate=False)
        rec = pm.integrity.records(db, 'launch')[run_id]
        identity = pm.platform.run_identity(pm.api(), root, db, rec)
        gateway = run_gateway(root, db)
        gateway.revoke_execution(run_id)  # replacement never leaves two valid credentials
        return gateway.open_run(rec['instance'], rec['task_id'], run_id,
                                hashlib.sha256(pm.canon(identity['versions']).encode()).hexdigest(), [], time.time()+ttl, identity=identity)


def revoke_run(project, run_id):
    root = Path(project).resolve()
    with pm.session(root, readonly=True) as db:
        run_gateway(root, db).revoke_execution(run_id)


def handle_run(project, request, credential):
    """Untrusted worker transport: no principal/actor input and only its own run result.
    Authentication and mutation share the task transaction; normal role checks still apply.
    """
    root = Path(project).resolve(); rid = request.get('request_id') if isinstance(request,dict) else None
    try:
        with ExitStack() as scope, TRANSACTIONS:
            need(isinstance(request,dict) and set(request) <= {'protocol','project_id','request_id','event_id','op','params'}, 'INVALID_REQUEST','unknown request fields')
            need(request.get('protocol') == SPEC and request.get('op') == 'runs.event', 'UNAUTHORIZED','run credential permits only runs.event')
            need(all(pm.nonempty(request.get(k)) for k in ('project_id','request_id','event_id')), 'INVALID_REQUEST','project/request/event identity required')
            p = request.get('params',{})
            need(isinstance(p,dict), 'INVALID_REQUEST','object params required')
            contract.validate('runs.event', p)
            need(p.get('kind') in {'commands','handover','blocked','task_received','write_output'}, 'UNAUTHORIZED','worker cannot report host observations or lifecycle')
            db = scope.enter_context(pm.session(root))
            db.begin()
            gateway = run_gateway(root, db)
            session = gateway.authenticate(credential, {'project_id':request['project_id']})
            need(p.get('run_id') == session['run'], 'UNAUTHORIZED','credential belongs to another run')
            rec = pm.integrity.records(db,'launch')[session['run']]
            worker_fields = {'commands': {'commands'}, 'blocked': {'reason'},
                             'handover': {'evidence', 'summary'}, 'task_received': {'task_received'},
                             'write_output': {'output'}}
            allowed_fields = {'run_id','expected_revision','kind'} | worker_fields[p['kind']]
            need(set(p) <= allowed_fields, 'INVALID_REQUEST','worker cannot supply controller metadata')
            payload = dict(request, _run=session['run'])
            sha = hashlib.sha256(pm.canon({k:v for k,v in payload.items() if k != 'request_id'}).encode()).hexdigest()
            for kind, key in (('run_request',rid),('run_event',request['event_id'])):
                old = pm.integrity.records(db,kind).get(key)
                if old:
                    need(old['sha256'] == sha, 'IDEMPOTENCY_CONFLICT','run request/event reused with different content')
                    db.commit(); return dict(old['response'],request_id=rid)
            need(p.get('expected_revision') == rec['revision'], 'STALE_REVISION','reload run',True)
            if p['kind'] == 'write_output':
                result = write_run_output(root, db, rec, p.get('output'))
            elif p['kind'] == 'task_received':
                result = pm.admission.receive_task(pm.api(), root, db, rec, p.get('task_received'))
            elif p['kind']=='commands':
                result = pm.platform.run_commands(pm.api(),root,db,rec,p.get('commands'),request['event_id'])
            else:
                cmd = dict(op='hand_over' if p['kind']=='handover' else 'report_blocked',actor=rec['instance'],event_id=request['event_id'],run=rec['id'])
                cmd.update({k:p[k] for k in ('summary','evidence','reason') if k in p})
                for key in ('summary','reason'):
                    if key in cmd: cmd[key]=load('runtime_state').short_message(root,rec['id'],cmd[key],session['identity']['versions'])
                result = pm.controller_execute(root,cmd,_db=db)
            rec = pm.integrity.records(db,'launch')[session['run']]
            rec.update(revision=rec['revision']+1, last_event_at=pm.now())
            pm.integrity.save(pm.api(),db,'launch',rec)
            response = dict(protocol=SPEC,request_id=rid,ok=True,result=dict(record=rec,result=result),revision=revision(db))
            for kind, key in (('run_request',rid),('run_event',request['event_id'])):
                pm.integrity.save(pm.api(),db,kind,dict(id=key,sha256=sha,response=response))
            db.commit(); return response
    except (OSError, pm.integrity._ledger.LedgerError) as error:
        if getattr(error, 'code', None) == 'WORK_STOPPED':
            return stopped_response(rid, error)
        busy = isinstance(error, pm.integrity._ledger.LedgerBusy) or (
            isinstance(error, OSError) and error.errno in RETRYABLE_IO_ERRNOS)
        return dict(protocol=SPEC, request_id=rid, ok=False,
                    error=dict(code='STORAGE_BUSY' if busy else 'STORAGE_ERROR',
                               message='存储暂时不可用，可重试' if busy else str(error), retryable=busy))
    except (ValueError, KeyError, TypeError) as error:
        return dict(protocol=SPEC,request_id=rid,ok=False,error=dict(code=getattr(error,'code','UNAUTHORIZED'),message=str(error),retryable=getattr(error, 'retryable', False)))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--project', required=True)
    parser.add_argument('--principal', help='read-only controller label; never authenticates CLI mutations')
    parser.add_argument('--run-credential', action='store_true', help='read the bounded credential from MATRIX_RUN_CREDENTIAL host channel')
    parser.add_argument('--request', help='JSON file; stdin when omitted')
    args = parser.parse_args()
    try:
        request = json.loads(Path(args.request).read_text(encoding='utf-8') if args.request else sys.stdin.read())
        if args.run_credential:
            import os
            response = handle_run(args.project, request, os.environ.get('MATRIX_RUN_CREDENTIAL'))
        else:
            need(request.get('op') in READS, 'UNAUTHORIZED','CLI principal cannot authenticate a write; use a trusted controller or run credential')
            response = handle(args.project, request, args.principal)
    except (ValueError,OSError) as error:
        response = dict(protocol=SPEC, ok=False, error=dict(code='INVALID_JSON', message=str(error), retryable=False))
    print(json.dumps(response, ensure_ascii=False))
    return 0 if response['ok'] else 1


if __name__ == '__main__':
    raise SystemExit(main())


def git_output(root, name, sha256, *, pinned=None):
    """只由已核前台读取。工作者协议不增加命令。"""
    with pm.command_evidence.project_lock(root), pm.session(root, readonly=True) as db:
        db.begin(immediate=False)
        proof = pinned['output'] if pinned else pm.integrity.records(db, 'authorized_output').get(name)
        need(proof and proof['path'] == name and proof['sha256'] == sha256, 'UNAUTHORIZED', '缺本版授权成果')
        return pm.platform.git_output(pm, root, db, proof, historical=bool(pinned)) | {'output': proof}


def git_external(root, paths, versions):
    """已有团队输出改名或转作入口外历史，仍核原授权与冻结。"""
    with pm.command_evidence.project_lock(root), pm.session(root, readonly=True) as db:
        db.begin(immediate=False)
        need(not pm.platform.paused(pm.api(), db), 'UNAUTHORIZED', '项目已暂停')
        for proof in pm.integrity.records(db, 'authorized_output').values():
            if proof['sha256'] in versions or pm.local(root, proof['path']) in paths:
                pm.platform.git_output(pm, root, db, proof)
