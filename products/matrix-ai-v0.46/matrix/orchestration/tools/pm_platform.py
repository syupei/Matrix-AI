"""Platform runs in the task database: launch records, the PM's inbox, project pause, limits, and the continuation
summary (what to do now and why each open task is stopped) that the PM and the scheduler read.

Records are cooperative facts written by the PM, the launcher and the scheduler. Nothing here starts a process.
"""
from contextvars import ContextVar
import importlib.util
from pathlib import Path
import hashlib
import json
from datetime import datetime, timezone

_spec = importlib.util.spec_from_file_location('platform_ledger', Path(__file__).with_name('ledger_store.py'))
_ledger = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_ledger)

CLAIM_BINDING = ContextVar('claim_runner_binding', default=None)
HOST_CONTINUE = ContextVar('host_continue_binding', default=None)

READ_OPS = {'continue', 'task', 'find'}
WRITE_OPS = {'launch_start', 'launch_started', 'launch_timeout_requested', 'launch_observation', 'launch_failed', 'launch_exit', 'launch_lost', 'inbox', 'inbox_done',
             'pause_project', 'resume_project', 'hand_over', 'report_blocked', 'pm_session', 'pm_reopen', 'plan_restart'}
USAGE = {'input', 'cached', 'output'}
LIMITS = {'unattended_launches': 30, 'run_timeout_minutes': 60, 'rework_cap': 2, 'reassign_cap': 2, 'launch_retries': 3, 'pm_rejections': 3}
PURPOSES = {'start': '执行', 'check': '检验', 'attend': '处理'}
CHECK_HANDOVER_HINT = '检验运行用 review 命令交回'
CHECK_OUTBOX_HINT = ('检验运行的回报文件全部内容就是任务包给的 {"commands":[…]}，顶层不加其他字段，不嵌进自己的报告；'
                     '检验记录另存，路径写进 evidence，回报文件本身不能作为证据')
ACTIVE = {'starting', 'running'}
LAUNCHER, SCHEDULER = 'launcher', 'scheduler'  # actors of the run wrapper and the scheduler
# Events that carry a person's words; the unattended launch limit counts from the latest one.
HUMAN_OPS = {'human_review', 'confirm_config', 'gap_decide', 'inbox', 'pause_project', 'resume_project', 'configure', 'pm_reopen'}
# Transport attribution is assigned outside the PM outbox.
RESERVED_PM_OPS = {'pm_reopen', 'pm_session', 'pm_rejected', 'pm_hold', 'pm_outbox_receipt',
                   'hand_over', 'report_blocked'}


class ReservedOperation(ValueError):
    """A PM command tried to record another principal's decision or run lifecycle."""


def reserved_pm_command(cmd):
    op = cmd['op']
    if op == 'apply_change_plan':
        children = cmd.get('pm_commands', [])
        if isinstance(children, list) and any(isinstance(c, dict) and isinstance(c.get('op'), str)
                and reserved_pm_command(c) for c in children):
            return True
    return op in RESERVED_PM_OPS or op.startswith('launch_')


INBOX_KINDS = {'request': '新需求', 'answer': '答复', 'continue': '继续', 'note': '说明'}
STOPS = {'running': '执行中', 'timeout': '超时待核实', 'ended': '结束未交出', 'children': '等下游', 'review': '等检验',
         'adopt': '等派发者采用', 'human': '等人', 'stale': '依据已变，待核对', 'sent_back': '检验没过，待返工',
         'cap': '超过上限，等上一级决定', 'blocked': '受阻', 'gap': '缺专家', 'deps': '等依赖', 'derive': '待派生',
         'executor': '未指定执行者', 'slots': '空位已满', 'gate': '前置未满足', 'resource': '等资源', 'paused': '已暂停', 'budget': '额度用完',
         'frozen': '变更冻结中', 'launch_failed': '启动失败', 'ready': '就绪', 'busy': '实例在忙',
         'milestone': '阶段待启动协调', 'checker': '待安排独立检验者'}


def observe(pm, db, rec, cmd):
    """Trusted controller observations only; worker outboxes cannot set these fields."""
    records = launches(pm, db)
    handle = cmd.get('host_handle', rec.get('host_handle'))
    parent = cmd.get('parent_run', rec.get('parent_run'))
    pm.require(parent == rec.get('parent_run'), 'host parent differs from registered parent run')
    if handle is not None:
        pm.require(pm.nonempty(handle) and rec.get('host_handle') in {None, handle}, 'host handle cannot change')
        pm.require(not any(r['id'] != rec['id'] and r.get('host_handle') == handle for r in records.values()),
                   'host handle already belongs to another run')
        rec['host_handle'] = handle
    if 'reported_model' in cmd:
        pm.require(pm.nonempty(cmd['reported_model']) and pm.nonempty(cmd.get('observation_receipt')), 'host model receipt required')
        rec['reported_model'] = cmd['reported_model']
        rec.update(pm.team.model_evidence(rec))
    if 'child_runs' in cmd:
        rows = cmd['child_runs']
        pm.require(handle and pm.nonempty(cmd.get('observation_receipt')), 'host handle and observation receipt required')
        pm.require(isinstance(rows, list) and len(rows) <= 1000, 'bounded host child list required')
        pm.require(all(isinstance(r, dict) and set(r) == {'host_handle','run_id'} and pm.nonempty(r['host_handle'])
                       and (r['run_id'] is None or pm.nonempty(r['run_id'])) for r in rows), 'invalid host child reference')
        pm.require(len({r['host_handle'] for r in rows}) == len(rows), 'duplicate child host handle')
        # A later empty list cannot erase an observed private child, or rewrite its binding.
        seen = {r['host_handle']:r for r in rec.get('child_runs', [])}
        for row in rows:
            pm.require(row['host_handle'] not in seen or seen[row['host_handle']] == row, 'observed child binding cannot change')
            seen[row['host_handle']] = dict(row)
        rec.update(child_runs=list(seen.values()), observation_receipt=cmd['observation_receipt'])
        if rec.get('runtime_capabilities', {}).get('subagent_observation', {}).get('state') == 'supported':
            rec['native_subagents'] = 'observed'
    return rec


def reconcile(pm, db, rec):
    """Every observed child must match a separately registered launch and parent."""
    records = launches(pm, db)
    seen, observed = set(), []
    def visit(run):
        pm.require(run['id'] not in seen, 'cycle in child run ledger')
        seen.add(run['id'])
        observed.append(run.get('native_subagents') == 'observed')
        listed = set()
        for row in run.get('child_runs', []):
            child = records.get(row['run_id'])
            pm.require(child and child.get('parent_run') == run['id'] and child.get('host_handle') == row['host_handle']
                       and child['state'] != 'not_started', 'unregistered or mismatched host child: ' + row['host_handle'])
            listed.add(child['id']); visit(child)
        if run.get('native_subagents') == 'observed':
            registered = {r['id'] for r in records.values() if r.get('parent_run') == run['id'] and r['state'] != 'not_started'}
            pm.require(listed == registered, 'registered child missing from host observation; reconcile before adoption')
    visit(rec)
    # Identity authentication is a separate transport requirement, never inferred from a host list.
    return dict(identity=rec.get('identity', 'label'), native_subagents='observed' if all(observed) else 'unobserved')



def confirm_stop(pm, root, db, run, evidence):
    pm.require(isinstance(evidence, dict) and set(evidence) - {'stop_ref'} == {'change_id', 'terminations', 'observation'},
               'stop evidence must bind change, host terminations and file observation')
    pending = [(change, stop) for change, _, stop in pm.integrity.pending_stops(db, run_id=run['id'])
               if change['id'] == evidence['change_id']
               and ('stop_ref' not in evidence or evidence['stop_ref'] == pm.integrity.stop_reference(change))]
    pm.require(len(pending) == 1 and run.get('cancel_requested') and run.get('host_handle'),
               'no frozen run matches the stop evidence')
    change, stop = pending[0]
    pm.require(reconcile(pm, db, run)['native_subagents'] == 'observed'
               or run.get('runtime_capabilities', {}).get('subagent_restriction', {}).get('state') == 'supported'
               and not run.get('child_runs'), 'child runs are unaccounted for')
    runs = launches(pm, db)
    ids, queue = {run['id']}, [run['id']]
    while queue:
        parent = queue.pop()
        children = [child for child in runs.values() if child.get('parent_run') == parent and child['state'] != 'not_started']
        for child in children:
            pm.require(child['state'] == 'exited' or child.get('stop_state') == '已停',
                       'child run exit is unverified')
            ids.add(child['id'])
            queue.append(child['id'])
    handles = {runs[rid].get('host_handle') for rid in ids}
    terms = evidence['terminations']
    pm.require(None not in handles and isinstance(terms, dict) and terms.keys() == handles
               and all(type(code) is int for code in terms.values()), 'actual exit status required for each host run')
    task = pm.task_map(db)[stop['task_id']]
    observed = pm.integrity.output_observation(pm, root, task)
    pm.require(observed is not None and observed == evidence['observation'] == stop['observation'],
               'files changed after revocation or were not fully observed')
    stop.update(state='已停', evidence=evidence, verified_at=pm.now())
    change.update(revision=change['revision'] + 1, updated_at=pm.now())
    pm.integrity.save(pm, db, 'native_stop' if change.get('native_conflict') else 'change', change)


def stop_refs(pm, pending):
    return sorted(pm.integrity.stop_reference(change) for change, _, _ in pending)


def local_stop_problem(pm, root, db, run, cmd):
    """Why this machine cannot confirm that a run frozen by a requirement change has stopped; None when it can."""
    pending = pm.integrity.pending_stops(db, run_id=run['id'])
    if any(change.get('native_conflict') for change, _, _ in pending):
        return '两个会话抢同一运行，须由宿主核实'
    if run.get('runtime_owner') or run.get('runner_binding'):
        return '由外部控制器管理，须由它交停工凭证'
    if run.get('child_runs') or any(r.get('parent_run') == run['id'] and r['state'] in ACTIVE for r in launches(pm, db).values()):
        return '有未核实的子运行'
    if cmd.get('verified_unstarted') is True:
        return None if run.get('cancel_requested') and local_prestart(run, 'queued') else '无法核实是否启动过'
    host = run.get('machine') or pm.command_evidence.confirmed_stop(root, run) and 'person confirmed'
    if not host or not run.get('pid') or cmd.get('verified_pgid') != run['pid'] or cmd.get('stopped_on') != host:
        return cmd.get('unconfirmed') or '缺少可信停工凭证'
    if cmd.get('stop_refs') != stop_refs(pm, pending):
        return '核实期间又登记了变更，须重新核实'
    try:
        current = output_state(pm, root, pm.task_map(db)[run['task_id']])
    except (OSError, ValueError):
        current = None
    if current != (cmd.get('observation'), cmd.get('outline')):
        return '成果还在变化或无法完整读取'
    return None


def output_state(pm, root, task):
    """(contents, None) of a task's outputs, or (None, digest of sizes and times) when there is too much to read or a link."""
    observed = pm.integrity.output_observation(pm, root, task)
    if observed is not None:
        return observed, None
    return None, hashlib.sha256(json.dumps(pm.integrity.output_outline(pm, root, task), sort_keys=True).encode()).hexdigest()


LATE_LIMIT = 200
LATE_PARTIAL = '（成果太多、含链接或冻结时没读全，没能逐个比对：只按时间列出，移进来的旧文件、删掉的和链接指向的内容看不出，核对时看整个成果目录）'


def late_writes(pm, root, task, pending, current):
    """(files, partial): outputs written after a freeze, by contents; partial when one side could not be read and times had to do."""
    changed, partial = set(), False
    for _, _, stop in pending:
        before = stop.get('observation')
        if before is None or current is None:
            partial = True
            changed |= {ref for ref, info in pm.integrity.output_outline(pm, root, task).items() if info[2] > stop['frozen_at_ns']}
        else:
            changed |= {ref for ref in before.keys() | current.keys() if before.get(ref) != current.get(ref)}
    return sorted(changed), partial


def record_late(pm, root, run, files, partial):
    """Keep the list with the run; a long one goes to a file in full, so that no name is lost."""
    notes = [LATE_PARTIAL] if partial else []
    if len(files) > LATE_LIMIT:
        path = 'management/instances/' + run['instance'] + '/runs/' + run['id'] + '-late-writes.txt'
        pm.atomic(pm.local(root, path), '\n'.join(files) + '\n')
        notes.insert(0, f'另有 {len(files) - LATE_LIMIT} 个，全部 {len(files)} 个见 {path}')
    if files or partial:
        run.update(late_writes=files[:LATE_LIMIT], late_notes=notes)
    if files or partial:
        run['late_reason'] = ('冻结以后又写过：' + '、'.join(files[:5]) + (f' 等 {len(files)} 个文件' if len(files) > 5 else '') + '，内容未核'
                              if files else '冻结前后的成果没能逐个比对，重派前看整个成果目录')


def with_late_writes(pm, runs, tasks, ids):
    """The tasks of a packet, each carrying the late writes its worker must sort out."""
    late = unreviewed_writes(pm, runs, tasks)
    return [dict(tasks[i], _late_writes=late.get(i, [])) for i in ids]


def inside(name, outputs):
    return any(name == out or name.startswith(out.rstrip('/') + '/') for out in outputs)


def unreviewed_writes(pm, runs, tasks):
    """Late writes by open task: its own runs' and any other's that fall in its outputs (a shared file, a task it replaces).
    They stay listed until that task delivers."""
    found = {}
    for run in sorted(runs, key=lambda r: (r['started_at'], r['id'])):
        for tid, task in tasks.items() if 'late_writes' in run else ():
            if task['state'] in pm.TERMINAL or tid in run.get('late_handed', []):
                continue
            names = [name for name in run['late_writes'] if tid == run['task_id'] or inside(name, task['outputs'])]
            if names or tid == run['task_id']:
                files = found.setdefault(tid, [])
                files += [name for name in names + run['late_notes'] if name not in files]
    return found


def hand_late_writes(pm, db, tid):
    """The task was delivered: whoever delivered it had the list and answers for these files."""
    for run in launches(pm, db).values():
        if 'late_writes' in run and tid not in run.get('late_handed', []):
            run.update(late_handed=run.get('late_handed', []) + [tid], revision=run['revision'] + 1)
            pm.integrity.save(pm, db, 'launch', run)


def confirm_local_stop(pm, root, db, run, cmd):
    problem = local_stop_problem(pm, root, db, run, cmd)
    pm.require(not problem, '停止待核：' + str(problem))
    source = 'never started' if cmd.get('verified_unstarted') is True else 'process group gone'
    pending, person = pm.integrity.pending_stops(db, run_id=run['id']), {}
    if cmd.get('stopped_on') == 'person confirmed':
        source, person = 'person confirmed', pm.command_evidence.confirmed_stop(root, run)
    if source != 'never started':
        record_late(pm, root, run, *late_writes(pm, root, pm.task_map(db)[run['task_id']], pending, cmd.get('observation')))
    for change, _, stop in pending:
        stop.update(state='已停', verified_at=pm.now(), evidence=dict(
            change_id=change['id'], stop_ref=pm.integrity.stop_reference(change), local=source,
            machine=run.get('machine'), observation=cmd.get('observation'), **person))
        change.update(revision=change['revision'] + 1, updated_at=pm.now())
        pm.integrity.save(pm, db, 'change', change)


def task_accountability(pm, db, task, run_id=None):
    records = launches(pm, db)
    made = [r for r in records.values() if r['purpose'] == 'start' and r['task_id'] == task['id']
            and r.get('work_revision') == task['work_revision'] and began(r)]
    selected = [max(made, key=lambda r:(r['started_at'],r['id']))] if made else []
    if run_id:
        run = records.get(run_id)
        pm.require(run and task['id'] in run.get('task_ids', [run['task_id']]) and run['purpose'] == 'check'
                   and run['instance'] == task['checker'], 'registered assigned checker run required')
        selected.append(run)
    else:
        selected += [r for r in active(pm, db) if r['purpose'] == 'check' and task['id'] in r.get('task_ids', [r['task_id']])]
        review_run = (task.get('review') or {}).get('run_id')
        if review_run and review_run in records:
            selected.append(records[review_run])
    results = [reconcile(pm, db, r) for r in selected]
    return dict(identity='label', native_subagents='observed' if results and all(r['native_subagents']=='observed' for r in results) else 'unobserved')


def authority_snapshot(pm, root, db, rec):
    inst = pm.integrity.records(db, 'instance').get(rec['instance'])
    pm.require(inst and inst.get('active', True), 'run instance is inactive')
    appointment = pm.integrity.records(db, 'appointment').get(rec['instance'])
    pm.require(not appointment or pm.team.current(pm, root, appointment), 'run appointment is no longer current')
    configs = {}
    for ref in ('management/instance-config.json','management/runtime/platform.json','management/runtime/platform-access.json'):
        path = pm.local(root, ref)
        configs[ref] = pm.integrity.file_hash(pm, root, ref) if path.exists() else None
    identity = pm.admission.load_gate().tone.evidence.project_identity(root, create=False)
    pm.require(identity, 'project identity missing')
    own = pm.integrity.records(db, 'runtime_owner').get('project', {})
    return dict(project_id=identity['project_id'], purpose=rec['purpose'], task_ids=rec.get('task_ids') or [rec['task_id']],
                instance_revision=inst.get('revision'), instance=inst, appointment=appointment,
                config_generation=own.get('generation', 0), configs=configs, configuration=pm.config(db))


def run_identity(pm, root, db, rec):
    pm.command_evidence.check_generation(root, rec)
    pm.require(rec['state'] in ACTIVE and rec.get('host_handle') and not rec.get('cancel_requested')
               and rec.get('signal') != 'unknown', 'execution is not an active observed process')
    current = authority_snapshot(pm, root, db, rec)
    pm.require(current == rec.get('authority_at_start'), 'execution authorization changed')
    tasks = pm.task_map(db)
    versions = {}
    for tid in current['task_ids']:
        task = tasks.get(tid)
        pm.require(task and task['state'] not in pm.TERMINAL, 'execution task closed')
        versions[tid] = dict(work_revision=task['work_revision'], binding=binding(pm, root, db, task, tasks))
    pm.require(versions == rec.get('versions_at_start'), 'execution task versions changed')
    pm.require(not paused(pm, db), 'execution project paused')
    pm.team.experts.entry(pm, root, current['instance'])
    return dict(current, versions=versions, host_handle=rec['host_handle'], parent_run=rec.get('parent_run'))


def validate_outbox(pm, rec, data, *, invalid='invalid outbox fields'):
    pm.require(isinstance(data, dict) and data.keys() <= {'summary', 'evidence', 'reason', 'commands'},
               invalid + ('；' + CHECK_OUTBOX_HINT if rec['purpose'] == 'check' else ''))
    pm.require(sum(key in data for key in ('commands', 'reason', 'evidence')) == 1
               and ('summary' not in data or 'evidence' in data), 'outbox must have exactly one result kind')
    if rec['purpose'] == 'check' and 'evidence' in data:
        raise pm.TaskError(CHECK_HANDOVER_HINT)


def run_commands(pm, root, db, rec, commands, event_id):
    pm.command_evidence.check_generation(root, rec)
    """One bounded command policy for local and external managed controllers."""
    def check(ok, message, code='UNAUTHORIZED'):
        if not ok:
            error = pm.TaskError(message); error.code = code; raise error
    check(isinstance(commands, list) and 0 < len(commands) <= 20, 'bounded command list required', 'INVALID_REQUEST')
    results = []
    for n, item in enumerate(commands):
        check(isinstance(item, dict) and not {'actor','event_id'} & item.keys(), 'controller supplies command identity', 'INVALID_REQUEST')
        allowed = {'create','update','report','review','transition','reassign','handoff','production_feedback'}
        if rec['purpose'] == 'start': allowed = {'report','production_feedback'}
        if rec['purpose'] == 'check': allowed = {'review','report','production_feedback'}
        check(item.get('op') in allowed, 'command is outside run purpose')
        tasks = pm.task_map(db)
        tid = (item.get('task') or {}).get('parent') if item.get('op') == 'create' else item.get('task_id')
        check(pm.team.within(tid, rec.get('task_ids') or [rec['task_id']], tasks), 'command is outside run task scope')
        command = dict(item, actor=rec['instance'], event_id=event_id+':'+str(n))
        if item['op'] == 'review':
            check(item.get('run', rec['id']) == rec['id'], 'review belongs to another run')
            command['run'] = rec['id']
            evidence = command.get('evidence')
            receipt = 'management/instances/' + rec['instance'] + '/workspace/public/' + rec['id'] + '-handoff.json'
            if pm.strings(evidence):
                check(all(pm.local(root, name) != pm.local(root, receipt) for name in evidence),
                      '回报文件本身不能作为检验证据', 'INVALID_REQUEST')
        results.append(pm.controller_execute(root, command, _db=db))
    return results


def limits(cfg):
    return dict(LIMITS, **cfg.get('limits', {}))


def check_limits(pm, value):
    pm.require(isinstance(value, dict) and set(value) <= set(LIMITS), 'limits fields: ' + ', '.join(sorted(LIMITS)))
    pm.require(all(type(v) is int and 1 <= v <= 1000 for v in value.values()), 'limits must be integers 1..1000')


def launches(pm, db):
    return pm.integrity.records(db, 'launch')


def active(pm, db):
    return [l for l in launches(pm, db).values() if l['state'] in ACTIVE]


def paused(pm, db):
    rec = pm.integrity.records(db, 'project_pause').get('project')
    return rec if rec and rec['state'] == 'paused' else None


def human_since(db):
    """The record (sequence number, time) where a person last spoke, by the events that carry their words."""
    db = _ledger.as_session(db)
    for row in db.fetch_all('tasks.commands_newest'):
        cmd = json.loads(row['command'])
        op = cmd.get('op')
        if op == 'inbox' and cmd.get('kind') == 'note':
            continue
        if op in HUMAN_OPS and (op not in {'configure', 'inbox'} or cmd.get('quote')):
            return row['seq'], row['recorded_at']
    return 0, None


def began(l):
    """The launch may have produced work: neither rejected at start nor stopped while verified in the local queue."""
    return l['state'] != 'not_started' and not l.get('unstarted')


def failed(l):
    """A start run that did not start, or ended without the executor handing over or reporting a block."""
    return l['purpose'] == 'start' and (l['state'] == 'not_started' or l.get('ended_without_handover'))


def streak(runs, executor):
    """Failed start runs of the current executor since its last start run that did not fail; another executor starts afresh."""
    count = 0
    for l in reversed([r for r in runs if r['purpose'] == 'start' and r['instance'] == executor
                       and not (r.get('unstarted') or r.get('stopped_for_change'))]):
        if not failed(l):
            break
        count += 1
    return count


def after(l, seq):
    """The launch was recorded after the event seq (launch records keep the last sequence number before them)."""
    return l.get('after_seq', 0) >= seq


def budget(pm, db, cfg):
    db = _ledger.as_session(db)
    seq, at = human_since(db)
    used = sum(1 for l in launches(pm, db).values() if began(l) and after(l, seq))
    for row in db.fetch_all('tasks.actor_commands', seq, SCHEDULER):
        command = json.loads(row['command'])
        if command.get('op') == 'pm_session' and command.get('correction'):
            used += 1
    limit = limits(cfg)['unattended_launches']
    return {'limit': limit, 'used': used, 'left': max(0, limit - used), 'since_seq': seq, 'since': at}


def binding(pm, root, db, task, tasks):
    """What the run was given: the task definition, the dependencies' versions, the appointment and the input files."""
    appointment = pm.integrity.records(db, 'appointment').get(task.get('executor') or task['owner'])
    files = {}
    for ref in task['inputs']:
        try:
            files[ref] = pm.integrity.file_hash(pm, root, ref)
        except (ValueError, OSError):
            pass  # an input described in words rather than a project file
    data = {k: task.get(k) for k in ['goal', 'inputs', 'outputs', 'criteria', 'dependencies', 'completion_requires', 'executor']}
    if task.get('practice_stage'):
        data['practice_stage'] = task['practice_stage']
    data.update(dependency_versions=[(d, tasks[d]['work_revision']) for d in task['dependencies'] if d in tasks],
                appointment=(appointment or {}).get('revision'), files=files)
    return hashlib.sha256(pm.canon(data).encode()).hexdigest()


def manual_stop_pending(rec):
    return rec['state'] in ACTIVE and rec.get('timeout_stop', {}).get('source') == 'manual'


def can_spawn(rec):
    return (rec['state'] == 'starting' and not rec.get('pid')
            and not rec.get('cancel_requested') and not manual_stop_pending(rec)
            and not rec.get('native_control') and not rec.get('host_handle'))


def local_prestart(rec, marker):
    return (rec['state'] == 'starting' and rec.get('local_spawn') == marker
            and not any(rec.get(k) for k in ('pid', 'host_handle', 'native_control', 'runtime_owner', 'runner_binding')))


def unstarted_manual_stop(rec):
    # Only local scheduler queues have an explicit, durable pre-spawn marker.
    return manual_stop_pending(rec) and local_prestart(rec, 'queued')


def launch_bound(pm, db, cfg, cmd, before):
    """The launcher's own transitions of the task it launched: start, revert of a start that failed, end without handover."""
    rec = launches(pm, db).get(cmd.get('launch_id')) if cmd.get('launch_id') else None
    if not rec or rec['task_id'] != before['id'] or rec['purpose'] != 'start':
        return False
    actor, state = cmd['actor'], cmd.get('state')
    if actor == rec['instance'] and rec['state'] in ACTIVE and before['state'] == 'running' and state in {'waiting_review', 'blocked'}:
        return cmd.get('op_via') in {'hand_over', 'report_blocked'}  # the run's own instance, through hand_over or report_blocked
    if actor in {cfg['pm_actor'], SCHEDULER} and rec['state'] == 'starting':
        if actor == SCHEDULER and before['state'] == 'running' and state == 'blocked':
            return pm._STOP_TRANSACTION.get() and pm._CONTROLLER.get() and local_prestart(rec, 'queued') and bool(
                manual_stop_pending(rec) or rec.get('stop_state') == '已停')
        return (before['state'] in {'planned', 'waiting_review'} and state == 'running') or (before['state'] == 'running' and state == 'planned')
    return actor in {LAUNCHER, SCHEDULER} and rec['state'] in ACTIVE and before['state'] == 'running' and state == 'blocked'


def expired_task_limit(run, task):
    limit = task.get('timeout_minutes')
    if (run['state'] == 'running' and run['purpose'] == 'start'
            and run.get('task_ids', [run['task_id']]) == [run['task_id']]
            and task.get('state') == 'running' and type(limit) is int and 1 <= limit <= 10000
            and minutes_since(run.get('started_at')) > limit):
        return limit
    return None


def minutes_since(stamp):
    try:
        return (datetime.now(timezone.utc) - datetime.fromisoformat(stamp)).total_seconds() / 60
    except (TypeError, ValueError):
        return 0


def hold_id(recovery):
    # Existing held records predate numbering and represent their first hold.
    return recovery['receipt'] + ':' + str(recovery.get('hold_sequence', 1))


def execute(pm, root, db, cmd):
    cfg, tasks = pm.config(db), pm.task_map(db)
    op, actor = cmd['op'], cmd.get('actor')
    if op == 'continue':
        return summary(pm, root, db, cfg, tasks, detail=cmd.get('detail') is True)
    if op == 'task':
        return one_task(pm, root, db, cfg, tasks, cmd.get('id'))
    if op == 'find':
        return find(pm, root, db, tasks, cmd.get('text'))
    if op == 'plan_restart':
        t = tasks.get(cmd.get('task_id'))
        pm.require(t and actor == t['manager'], 'the dispatcher records the restart decision')
        pm.require(cmd.get('expected_revision') == t['revision'], 'stale task revision')
        pm.require(t['state'] in {'planned','waiting_review'} and t.get('sent_back'), 'restart plan needs a returned task')
        decision = pm.rework(cmd, t, t['sent_back'])
        if t['state'] == 'waiting_review':
            t = pm.execute(root, dict(op='transition', actor=actor, event_id=cmd['event_id']+':plan', task_id=t['id'],
                                     expected_revision=t['revision'], state='planned', reason=cmd['note']), _db=db)['task']
        else:
            t = pm.execute(root, dict(op='update', actor=actor, event_id=cmd['event_id']+':plan', task_id=t['id'],
                                     expected_revision=t['revision'], changes={'awaiting':t['awaiting']}, reason=cmd['note']), _db=db)['task']
        options = dict(rework_reason=decision['reason'], note=decision['note'], attributed_to=decision['attributed_to'])
        if 'escalation' in cmd: options['escalation'] = cmd['escalation']
        value = dict(id=t['id'], work_revision=t['work_revision'], executor=t['executor'], sent_back=t['sent_back'], options=options)
        pm.integrity.save(pm, db, 'restart_plan', value)
        return {'record': value}
    if op in {'hand_over', 'report_blocked'}:
        return hand_over(pm, root, db, cfg, tasks, cmd)
    if op == 'pm_session':
        pm.require(actor == SCHEDULER and pm.nonempty(cmd.get('id')), 'the scheduler records a PM session')
        pm.require(cmd.get('usage') is None or check_usage(pm, cmd['usage']), 'usage fields: input, cached, output')
        value = {k: cmd.get(k) for k in ['id', 'reason', 'started_at', 'finished_at', 'usage', 'stopped']}
        if cmd.get('correction') and cmd.get('stopped') and budget(pm, db, cfg)['left'] <= 1:
            recovery = pm.integrity.records(db, 'pm_recovery').get('project')
            if recovery and recovery['receipt'] == cmd['correction'] and recovery['state'] == 'retry':
                recovery.update(state='hold', hold_sequence=recovery.get('hold_sequence', 0) + 1, reason='无人值守额度已用完')
                pm.integrity.save(pm, db, 'pm_recovery', recovery)
        pm.integrity.save(pm, db, 'pm_session', value)
        return {'record': value}
    if op == 'pm_reopen':
        recovery = pm.integrity.records(db, 'pm_recovery').get('project')
        person = cmd.get('person')
        controller = pm._CONTROLLER.get()
        reserved = {cfg['pm_actor'], SCHEDULER, LAUNCHER} | set(pm.integrity.records(db, 'instance'))
        desk = cfg.get('frontdesk_actor')
        people = pm.roster(root)
        pm.require(controller and actor not in reserved and person not in reserved
                   and (actor == desk or (people and actor == person == controller)),
                   'front desk or authenticated deciding person must record 继续')
        pm.authorized(person, [None], tasks, people)
        pm.require(cmd.get('quote') == '继续' and recovery and recovery['state'] == 'hold'
                   and cmd.get('rejection') == hold_id(recovery), '继续 must name the current held rejection')
        recovery.pop('reason', None)
        recovery.update(state='retry', hold_sequence=recovery.get('hold_sequence', 1))
        pm.integrity.save(pm, db, 'pm_recovery', recovery)
        return {'record': recovery}
    if op in {'pause_project', 'resume_project'}:
        pm.require(actor in {cfg['pm_actor'], cfg.get('frontdesk_actor')} - {None}, 'PM or front desk records the person\'s decision')
        pm.require(all(pm.nonempty(cmd.get(k)) for k in ['quote', 'reason']), 'the person\'s exact quote and the reason are required')
        pm.authorized(cmd.get('person'), [None], tasks, pm.roster(root))
        before = pm.integrity.records(db, 'project_pause').get('project')
        pm.require((before or {}).get('state') != 'paused' if op == 'pause_project' else (before or {}).get('state') == 'paused',
                   'project already paused' if op == 'pause_project' else 'project is not paused')
        value = dict(id='project', state='paused' if op == 'pause_project' else 'resumed', person=cmd['person'], quote=cmd['quote'],
                     reason=cmd['reason'], at=pm.now(), revision=(before or {}).get('revision', 0) + 1)
        pm.integrity.save(pm, db, 'project_pause', value)
        return {'record': value}
    rid = cmd.get('id')
    pm.require(pm.nonempty(rid), 'record id required')
    if op in {'inbox', 'inbox_done'}:
        return inbox(pm, root, db, cfg, tasks, cmd)
    records = launches(pm, db)
    if op == 'launch_start':
        return start(pm, root, db, cfg, tasks, cmd, records)
    rec = records.get(rid)
    pm.require(rec, 'launch record missing')
    if not (op == 'launch_lost' and pm.command_evidence.confirmed_stop(root, rec)):
        pm.command_evidence.check_generation(root, rec)
    task = tasks[rec['task_id']]
    if op == 'launch_observation':
        pm.require(actor in {LAUNCHER, SCHEDULER} and rec['state'] in ACTIVE, 'active run controller observation required')
        observe(pm, db, rec, cmd)
    elif op == 'launch_timeout_requested':
        limit = expired_task_limit(rec, task)
        pm.require(actor == SCHEDULER and limit is not None and rec['pid'] == cmd.get('pid'),
                   'only the scheduler can stop an overdue active execution')
        reason = '超时自动停：任务时限 ' + str(limit) + ' 分钟'
        rec.update(timeout_stop=dict(at=pm.now(), reason=reason, host_fingerprint=cmd.get('host_fingerprint')),
                   cancel_requested='；'.join(filter(None, [rec.get('cancel_requested'), reason])))
    elif op in {'launch_started', 'launch_failed'}:
        pm.require(actor in {cfg['pm_actor'], SCHEDULER} and rec['state'] == 'starting', 'the PM, or the scheduler that starts queued runs, records how a start went')
        if op == 'launch_started':
            pm.require(type(cmd.get('pid')) is int and cmd['pid'] > 0, 'process id of the started run required')
            pm.require(cmd.get('model') is None or pm.nonempty(cmd['model']), 'actual model must be a nonempty version identifier')
            rec.update(state='running', pid=cmd['pid'], running_at=pm.now(), model=cmd.get('model', rec['model']),
                       **({'machine': cmd['machine']} if pm.nonempty(cmd.get('machine')) else {}))
            rec.pop('local_spawn', None)
            rec.pop('claim_log', None)
            observe(pm, db, rec, cmd)
            reported = cmd.get('reported_model', cmd.get('model'))
            pm.require(reported is None or pm.nonempty(reported), 'reported model must be a nonempty identifier')
            if reported is not None:
                rec['reported_model'] = reported
                rec.update(pm.team.model_evidence(rec))
        else:
            pm.require(pm.nonempty(cmd.get('error')), 'why the run did not start')
            if rec['purpose'] == 'start' and task['state'] == 'running':
                pm.execute(root, dict(op='transition', actor=actor, event_id=cmd['event_id'] + ':revert', task_id=task['id'],
                                      expected_revision=task['revision'], state='planned', launch_id=rid, reason='launch did not start: ' + cmd['error'],
                                      stop_evidence='launch ' + rid + ' did not start: ' + cmd['error']), _db=db)
            rec.update(state='not_started', error=cmd['error'], finished_at=pm.now())
    else:
        pm.require(actor == (LAUNCHER if op == 'launch_exit' else SCHEDULER), 'the run wrapper records the exit; the scheduler a lost run')
        if rec['state'] not in ACTIVE:
            return {'record': rec, 'unchanged': True}
        frozen = bool(pm.integrity.pending_stops(db, run_id=rid))
        unstarted = (op == 'launch_lost' and cmd.get('verified_unstarted') is True and local_prestart(rec, 'queued')
                     and (frozen or manual_stop_pending(rec)))
        # A lost-run sweep may have read the launch before the PM's stop intent (even before a PID was assigned).
        if op == 'launch_lost' and rec.get('timeout_stop'):
            group_gone = rec.get('pid') and cmd.get('verified_pgid') == rec['pid']
            if not group_gone and not unstarted:
                return {'record': rec, 'unchanged': True, 'needs_pm': '停止待核：缺本运行进程组退出凭证，请 PM 核实'}
        if pm.integrity.pending_stops(db, run_id=rid):
            pm.require(pm._CONTROLLER.get(), 'only the controller observes a frozen run exit')
            if op == 'launch_exit' and cmd.get('verified_stop'):
                pm.require(cmd['verified_stop'].get('terminations', {}).get(rec.get('host_handle')) == cmd.get('exit_code'),
                           'main run exit code differs from termination evidence')
                confirm_stop(pm, root, db, rec, cmd['verified_stop'])
            elif op == 'launch_lost' and (cmd.get('stopped_on') or unstarted):
                confirm_local_stop(pm, root, db, rec, cmd)
            if pm.integrity.pending_stops(db, run_id=rid):
                rec.update(stop_state='停止待核', observed_exit_code=cmd.get('exit_code'), revision=rec['revision'] + 1)
                pm.integrity.save(pm, db, 'launch', rec)
                return {'record': rec}
            rec['stop_state'] = '已停'
            if op == 'launch_lost':
                # launch_bound reads the stored record; a stop for a change is not a failed start.
                rec['stopped_for_change'] = True
                pm.integrity.save(pm, db, 'launch', rec)
        detail = ('exited with code ' + str(cmd.get('exit_code'))) if op == 'launch_exit' else ('lost: ' + str(cmd.get('evidence')))
        pm.require(op != 'launch_exit' or type(cmd.get('exit_code')) is int, 'exit code required')
        pm.require(op != 'launch_lost' or pm.nonempty(cmd.get('evidence')), 'evidence that the run is gone required')
        pm.require(cmd.get('usage') is None or check_usage(pm, cmd['usage']), 'usage fields: input, cached, output')
        if cmd.get('usage'):
            rec['usage'] = cmd['usage']
        reported = cmd.get('reported_model')
        pm.require(reported is None or pm.nonempty(reported), 'reported model must be a nonempty identifier')
        if reported is not None:
            rec['reported_model'] = reported
            rec.update(pm.team.model_evidence(rec))
        if op == 'launch_exit' and rec.get('timeout_stop'):
            rec['timeout_stop']['wrapper_exit_code'] = cmd['exit_code']
            rec['revision'] += 1
            pm.integrity.save(pm, db, 'launch', rec)
            return {'record': rec}
        if rec['purpose'] == 'start' and task['state'] == 'running':
            open_kids = [x for x in pm.children(tasks, task['id']) if x['state'] not in pm.TERMINAL]
            timeout_reason = (cmd.get('stop_reason') if op == 'launch_lost' and rec.get('timeout_stop')
                              and not manual_stop_pending(rec) else None)
            native_stop = rec.get('cancel_requested') if rec.get('stop_state') == '停止待核' or rec.get('stopped_for_change') else None
            if open_kids and not (timeout_reason or native_stop or unstarted):
                rec['waiting_children'] = True  # a lead's run ends while its team works; the task stays in progress
            else:
                pm.execute(root, dict(op='transition', actor=actor, event_id=cmd['event_id'] + ':ended', task_id=task['id'],
                                      expected_revision=task['revision'], state='blocked', launch_id=rid,
                                      reason=(native_stop or '排队时已叫停，没有启动') + ('；' + rec['late_reason'] if rec.get('late_reason') else '')
                                      if native_stop or unstarted else '结束未交出：' + (
                                          '进程退出，代码 ' + str(cmd['exit_code']) if op == 'launch_exit' else timeout_reason or '进程已不在'),
                                      stop_evidence='launch ' + rid + ' ' + detail), _db=db)
                rec['ended_without_handover'] = not (unstarted or rec.get('stopped_for_change'))
        elif rec['purpose'] == 'start':
            rec['handed'] = True
            current = pm.task_map(db)[task['id']]
            if current['state'] == 'waiting_review' and binding(pm, root, db, current, pm.task_map(db)) != rec['binding']:
                rec['needs_attention'] = 'task, inputs or appointment changed during the run'
        rec.update(state='exited' if op == 'launch_exit' else 'lost', finished_at=pm.now(), exit_code=cmd.get('exit_code'),
                   **({'evidence': cmd['evidence']} if op == 'launch_lost' else {}), **({'unstarted': True} if unstarted else {}))
    rec['revision'] = rec.get('revision', 1) + 1
    pm.integrity.save(pm, db, 'launch', rec)
    return {'record': rec}


def admission_author(db, task, records):
    """Locate the production run that actually handed over the current work version."""
    db = _ledger.as_session(db)
    events = db.fetch_all('tasks.task_history', task['id'])
    for raw, after_data in events:
        command = json.loads(raw)
        if command.get('op') != 'transition' or command.get('state') != 'waiting_review':
            continue
        submitted = json.loads(after_data)
        if submitted.get('work_revision') != task['work_revision'] or submitted.get('evidence') != task['evidence']:
            return None
        run = records.get(command.get('launch_id'), {})
        if command.get('op_via') == 'hand_over' and run.get('admission_expert') and run.get('handover'):
            return run
        return None
    return None


def start(pm, root, db, cfg, tasks, cmd, records):
    """Record a run before the launcher starts it; a start run moves the task to running in the same transaction."""
    db = _ledger.as_session(db)
    actor, rid = cmd['actor'], cmd['id']
    runtime = pm.integrity.records(db, 'runtime_owner').get('project', {'mode':'local'})
    if runtime.get('principal') or runtime['mode'] == 'external':
        pm.require(cmd.get('runtime_generation') == runtime['generation'] and cmd.get('runtime_principal') == runtime['principal'], 'external runtime owns launches; use actions.claim')
    pm.require(actor in {cfg['pm_actor'], SCHEDULER}, 'the PM or the scheduler launches runs')
    pm.require(rid not in records, 'new launch id required')
    pm.require(not paused(pm, db), 'project paused by a person; launch nothing until they resume it')
    left = budget(pm, db, cfg)
    pm.require(left['left'] > 0, 'unattended launch limit reached (' + str(left['limit']) + ' since the person last replied); report and wait')
    purpose, ids = cmd.get('purpose'), cmd.get('task_ids') or [cmd.get('task_id')]
    pm.require(purpose in PURPOSES, 'purpose must be start, check or attend')
    pm.require(pm.strings(ids) and all(t in tasks for t in ids) and len(ids) == len(set(ids)), 'registered task ids required')
    pm.require(purpose != 'start' or len(ids) == 1, 'a start run takes one task')
    inst = pm.integrity.records(db, 'instance').get(cmd.get('instance'))
    pm.require(inst and inst.get('active', True), 'active registered instance required')
    for tid in ids:
        for name in tasks[tid]['outputs']:
            pm.require(pm.admission.outside_run_channels(root, dict(instance=inst['id'], id=rid), pm.local(root, name)),
                       '任务输出不能占用本运行的接单、交回、写入请求或检验通道')
    imported = pm.team.experts.entry(pm, root, inst)
    if imported:
        _, expert = pm.team.experts.read(pm, root, {key: inst['expert'][key] for key in ('id', 'version')})
        for tid in ids:
            pm.team.experts.require_task_scope(expert, dict(practice_stage=pm.admission.effective_practice_stage(tasks[tid], tasks)))
    builtin = None if imported or cmd.get('admission_expert') is not None else \
        pm.team.experts.builtin_files(pm, root, inst.get('profession') or inst.get('role'))
    fit_issue = pm.team.instance_fit_issue(pm, root, db, inst)
    pm.require(not fit_issue, fit_issue)
    pm.require(not any(l['instance'] == inst['id'] for l in active(pm, db)), inst['id'] + ' is already running; one run per instance at a time')
    command = cmd.get('command')
    valid_command = isinstance(command, list) and bool(command) and isinstance(command[0], str) and bool(command[0]) and all(isinstance(arg, str) for arg in command)
    pm.require(pm.nonempty(cmd.get('model')) and pm.nonempty(cmd.get('session')) and valid_command, 'model, session and command of the run required')
    task = tasks[ids[0]]
    admission_check = purpose == 'check' and any(admission_author(db, tasks[tid], records) for tid in ids)
    binding_at_claim = None
    if imported or admission_check or cmd.get('admission_expert') is not None:
        binding_at_claim = CLAIM_BINDING.get()
        pm.require(binding_at_claim and binding_at_claim['instance'] == inst['id']
                   and binding_at_claim['rid'] == inst.get('runner', 'default'), 'controller runner binding required')
    if purpose == 'start':
        intake = pm.admission.load_gate().tone.practice.intake
        intake.workspace.capture_write_baseline(root, intake.evidence, early=not any(
            t['state'] in {'running', 'done', 'waiting_review'} for t in tasks.values()))
        pm.require(task.get('kind') not in {'stage','coordination'}, 'stage/coordination records are coordinated by the PM, not launched as workers')
        pm.admission.task_boundary(pm,root,db,task,tasks,phase='start')
        pm.require(inst['id'] == task.get('executor'), 'a start run launches the task\'s recorded executor')
        pm.require(not any(l['task_id'] == task['id'] for l in active(pm, db)), task['id'] + ' already has an active run')
        mine = sorted((l for l in records.values() if l['task_id'] == task['id']), key=lambda l: (l['started_at'], l['id']))
        if streak(mine, inst['id']) >= limits(cfg)['launch_retries']:
            # Past the cap a person decides: try again, or change the executor or its model first.
            e = cmd.get('escalation')
            pm.require(isinstance(e, dict) and pm.nonempty(e.get('quote')) and pm.nonempty(e.get('note')),
                       'launch retries for ' + task['id'] + ' exhausted (did not start or ended without handover); report to the person, '
                       'or pass their decision as escalation {decided_by, note, quote}')
            pm.authorized(e.get('decided_by'), [task['id']], tasks, pm.roster(root))
    for tid in ids:
        t = tasks[tid]
        if purpose == 'check':
            pm.require(t['state'] == 'waiting_review' and t['checker'] == inst['id'], tid + ': a check run launches the checker of a handed-over task')
            pm.require(not invalid_self_check(pm, db, t, tasks), 'team delivery requires an independent checker before launch')
        if purpose == 'attend':
            pm.require(t['manager'] == inst['id'] and t['state'] not in pm.TERMINAL, tid + ': an attend run launches the task\'s dispatcher')
    value = dict(id=rid, task_id=ids[0], task_ids=ids, purpose=purpose, instance=inst['id'], manager=task['manager'],
                 binding=binding(pm, root, db, task, tasks), work_revision=task['work_revision'], model=cmd['model'],
                 session=cmd['session'], command=cmd['command'], log=cmd.get('log'), state='starting', started_at=pm.now(), revision=1,
                 after_seq=db.scalar('tasks.revision'))
    parent = cmd.get('parent_run')
    pm.require(parent is None or parent in records and records[parent]['state'] in ACTIVE
               and pm.team.within(task['id'], records[parent].get('task_ids') or [records[parent]['task_id']], tasks),
               'registered active parent run in task ancestry required')
    value.update(parent_run=parent, host_handle=None, child_runs=[], identity='label', native_subagents='unobserved',
                 runtime_capabilities=cmd.get('runtime_capabilities', {}))
    if builtin:
        value['builtin_expert'] = builtin
    if cmd.get('local_spawn') == 'queued' and not binding_at_claim and not runtime.get('principal'):
        value['local_spawn'] = 'queued'
    if generation := pm.command_evidence.maintenance(root).get('generation'):
        value['generation'] = generation
    if binding_at_claim:
        value['runner_binding'] = binding_at_claim
        value['runner'] = inst.get('runner', 'default')
        value['instance_binding'] = {'runner': value['runner']}
    if admission_check:
        workspace=pm.local(root,'management/instances/'+inst['id']+'/workspace/public')
        value['review_baseline']={path.relative_to(root).as_posix():pm.integrity.file_hash(pm,root,path.relative_to(root).as_posix())
                                  for path in workspace.rglob('*') if path.is_file() and not path.is_symlink()}
    if cmd.get('admission_expert') is not None:
        expert = pm.team.experts
        _, package = expert.read(pm, root, cmd['admission_expert'])
        pm.require(purpose == 'start' and (inst.get('profession') or inst['role']) == package['profession'],
                   'admission must start a run for the candidate expert profession')
        expert.require_task_scope(package, dict(practice_stage=pm.admission.effective_practice_stage(task, tasks)))
        value['admission_expert'] = expert.admission_binding(pm, root, cmd['admission_expert'])
        value['admission_runner'] = value['runner']
        workspace = pm.local(root, 'management/instances/' + inst['id'] + '/workspace/public')
        pm.require(task['outputs'] and all(pm.local(root, path).is_relative_to(workspace) for path in task['outputs']),
                   'admission launch outputs must stay in the isolated public workspace')
        value['admission_baseline'] = {path.relative_to(root).as_posix(): expert.digest(path.read_bytes())
                                       for path in workspace.rglob('*') if path.is_file() and not path.is_symlink()}
    value['authority_at_start'] = authority_snapshot(pm, root, db, value)
    value['versions_at_start'] = {tid:dict(work_revision=tasks[tid]['work_revision'], binding=binding(pm, root, db, tasks[tid], tasks)) for tid in ids}
    value['model_aliases'] = cmd.get('model_aliases', {})
    value.update(pm.team.model_evidence(value))
    if cmd.get('log') is not None:
        pm.local(root, cmd['log'])
    pm.integrity.save(pm, db, 'launch', value)
    if purpose == 'start':
        extra = {k: cmd[k] for k in ['rework_reason', 'note', 'attributed_to', 'escalation'] if k in cmd}
        if task.get('sent_back'):
            planned = restart_options(task, pm.integrity.records(db, 'restart_plan'))
            if actor == SCHEDULER:
                pm.require(planned, 'current dispatcher restart decision required')
                extra = planned
            elif not extra and planned:
                extra = planned
        pm.execute(root, dict(op='transition', actor=actor, event_id=cmd['event_id'] + ':start', task_id=task['id'],
                              expected_revision=task['revision'], state='running', launch_id=rid, reason='platform run ' + rid,
                              execution_receipt='launch ' + rid + ': run of ' + inst['id'] + ' with model ' + cmd['model'], **extra), _db=db)
    tasks = pm.task_map(db)
    value['versions_at_start'] = {tid:dict(work_revision=tasks[tid]['work_revision'], binding=binding(pm, root, db, tasks[tid], tasks)) for tid in ids}
    primary = value['versions_at_start'][task['id']]
    value.update(work_revision=primary['work_revision'], binding=primary['binding'],
                 inputs_at_start=tasks[task['id']]['inputs'])
    pm.integrity.save(pm, db, 'launch', value)
    return {'record': value}


def inbox(pm, root, db, cfg, tasks, cmd):
    """What a person says to the PM through the front desk; the PM marks it handled."""
    rid, actor, items = cmd['id'], cmd['actor'], pm.integrity.records(db, 'inbox')
    if cmd['op'] == 'inbox':
        pm.require(actor in {cfg['pm_actor'], cfg.get('frontdesk_actor')} - {None}, 'PM or front desk records what a person said')
        pm.require(rid not in items, 'new inbox id required')
        pm.require(cmd.get('kind') in INBOX_KINDS and pm.nonempty(cmd.get('text')), 'kind (request/answer/continue/note) and text required')
        if cmd['kind'] == 'note':
            pm.require(not {'person', 'quote', 'transcript_ref'} & cmd.keys(),
                       'note 不可携带人的答复字段')
        if cmd.get('transcript_ref') is not None:
            pm.require(pm.nonempty(cmd['transcript_ref']), 'transcript_ref must identify the original message')
        if cmd.get('person') is not None or cmd.get('quote') is not None:
            pm.require(pm.nonempty(cmd.get('quote')), 'the person\'s exact quote is required')
            pm.authorized(cmd.get('person'), [None], tasks, pm.roster(root))
        value = dict(id=rid, kind=cmd['kind'], text=cmd['text'], person=cmd.get('person'), quote=cmd.get('quote'),
                     ref=cmd.get('ref'), state='open', at=pm.now(), by=actor, revision=1)
        if 'transcript_ref' in cmd:
            value['transcript_ref'] = cmd['transcript_ref']
    else:
        value = items.get(rid)
        pm.require(value and value['state'] == 'open', 'open inbox item required')
        pm.require(actor == cfg['pm_actor'] and pm.nonempty(cmd.get('note')), 'the PM marks an item handled with a note')
        value = dict(value, state='done', note=cmd['note'], done_at=pm.now(), revision=value['revision'] + 1)
    pm.integrity.save(pm, db, 'inbox', value)
    return {'record': value}


def upper(pm, cfg, task, tasks):
    """Who may decide past a cap: someone above the task's dispatcher (the PM; for the PM's own tasks, a person)."""
    above, parent = set(), tasks.get(task.get('parent'))
    while parent:
        above.add(parent['manager'])
        parent = tasks.get(parent.get('parent'))
    return (above | {cfg['pm_actor']}) - {task['manager']}


def check_escalation(pm, root, cfg, cmd, task, tasks, kind, count):
    """Past the rework or reassignment cap, the next one needs the decision of someone above the dispatcher."""
    cap = limits(cfg)[kind + '_cap']
    if count <= cap:
        return None
    e = cmd.get('escalation')
    pm.require(isinstance(e, dict) and pm.nonempty(e.get('decided_by')) and pm.nonempty(e.get('note')),
               kind + ' ' + str(count) + ' exceeds the cap of ' + str(cap) + ': escalation {decided_by, note} from above the dispatcher required')
    if task['manager'] == cfg['pm_actor']:
        pm.require(pm.nonempty(e.get('quote')), 'past the cap on a PM task a person decides: escalation needs their exact quote')
        pm.authorized(e['decided_by'], [task['id']], tasks, pm.roster(root))
    else:
        pm.require(e['decided_by'] in upper(pm, cfg, task, tasks), 'escalation must come from above the dispatcher ' + task['manager'])
    return dict(e, at=pm.now(), kind=kind, count=count)


def invalid_self_check(pm, db, task, tasks):
    return task['checker'] in {task['owner'], task.get('executor')} and any(
        pm.team.within(task['id'], a['root_tasks'], tasks)
        for a in pm.integrity.records(db, 'appointment').values())


def stop_of(pm, root, db, cfg, task, ctx):
    """The one reason an open task is not moving, with who acts next."""
    t, tasks, runs = task, ctx['tasks'], ctx['runs'].get(task['id'], [])
    last = runs[-1] if runs else None
    run = next((l for l in reversed(runs) if l['state'] in ACTIVE and l['purpose'] == 'start'), None)
    kids = [x for x in pm.children(tasks, t['id']) if x['state'] not in pm.TERMINAL]
    gap = pm.gap_of(t, ctx['gaps'])
    if gap and gap['status'] in {'open', 'expert', 'human'}:
        return 'gap', gap['decision']['expert'] if gap['status'] == 'expert' else 'person'
    if t.get('awaiting'):
        return 'human', 'person'
    if t['state'] == 'running':
        if run:
            limit = t.get('timeout_minutes')
            if limit is None:
                limit = ctx['limits']['run_timeout_minutes']
            over = minutes_since(run['started_at']) > limit
            return ('timeout', cfg['pm_actor']) if over else ('running', run['instance'])
        return ('children', t['owner']) if kids else ('running', t.get('executor') or t['owner'])
    if t['state'] in {'planned', 'waiting_review', 'blocked'} and t['id'] in ctx['frozen']:
        return 'frozen', t['manager']
    if t['state'] == 'waiting_review':
        if last and last['purpose'] == 'start' and last.get('needs_attention'):
            return 'stale', t['manager']
        if t.get('sent_back'):
            count = (t.get('rework') or {}).get('count', 0) + 1
            return ('cap', 'above') if count > ctx['limits']['rework_cap'] else ('sent_back', t['manager'])
        if invalid_self_check(pm, db, t, ctx['tasks']):
            return 'checker', t['manager']
        b = pm.basis(t, tasks)
        checked = bool(t.get('review') and t['review']['basis'] == b and t['review']['outcome'] == 'passed')
        approved = bool(t.get('human_review') and t['human_review']['basis'] == b and t['human_review']['outcome'] == 'approved')
        if checked and t['human_required'] and not approved:
            return 'human', 'person'
        return ('adopt', t['manager']) if checked else ('review', t['checker'])
    if t['state'] == 'blocked':
        if any(p['task_id'] == t['id'] and p['state'] == 'paused' for p in ctx['pauses']):
            return 'paused', t['owner']
        if last and last['purpose'] == 'start' and last.get('ended_without_handover') and t['revision'] == ctx['ended_at'].get(t['id']):
            return 'ended', t['manager']
        return 'blocked', t['manager']
    # planned
    if ctx['paused']:
        return 'paused', 'person'
    issues = ctx['issues'][t['id']]
    if any(i.startswith(('resource ', 'exclusive resources')) for i in issues):
        return 'resource', t['manager']
    if t.get('sent_back') and (t.get('rework') or {}).get('count', 0) + 1 > ctx['limits']['rework_cap']:
        return 'cap', 'above'
    if t.get('sent_back') and not restart_options(t, ctx['restart_plans']):
        return 'sent_back', t['manager']
    if any(i.startswith('dependency not complete') for i in issues):
        return 'deps', None
    if t.get('kind') in {'stage','coordination'} and not [i for i in issues if i != 'actual executor not recorded']:
        return 'milestone', t['manager']
    if t['ready']:
        if ctx['budget']['left'] <= 0:
            return 'budget', 'person'
        if streak(runs, t['executor']) >= ctx['limits']['launch_retries']:
            return 'launch_failed', 'person'
        if any(l['instance'] == t['executor'] for l in ctx['active']):
            return 'busy', t['executor']
        return 'ready', cfg['pm_actor']
    if issues == ['actual executor not recorded']:
        return ('derive', cfg['pm_actor']) if room(pm, root, db, ctx, t) else ('executor', t['manager'])
    if any(i == 'concurrency capacity exhausted' for i in issues):
        return 'slots', None
    return 'gate', t['manager']


def room(pm, root, db, ctx, task):
    """The confirmed configuration still allows another instance of the task's profession."""
    conf = pm.team.configuration(pm, root, db)
    profession = (ctx['instances'].get(task['owner']) or {}).get('profession') or task.get('role')
    if not conf or not profession:
        return None
    for e in conf['entries']:
        alive = [i for i in ctx['instances'].values() if i.get('config_entry') == e['id'] and i.get('active')]
        if e['profession'] == profession and len(alive) < e['count'] and pm.team.confirmed(pm, root, db, e['id']):
            return e['id']
    return None


def restart_options(task, plans):
    p = plans.get(task['id'], {})
    if task.get('sent_back') and all(p.get(k) == task.get(k) for k in ['work_revision','executor','sent_back']):
        return p.get('options')
    return None


def context(pm, root, db, cfg, tasks):
    db = _ledger.as_session(db)
    return _context(pm, db, cfg, tasks, pm.snapshot(db))


def _context(pm, db, cfg, tasks, snap):
    runs = {}
    for l in sorted(launches(pm, db).values(), key=lambda l: (l['started_at'], l['id'])):
        for tid in l.get('task_ids') or [l['task_id']]:
            runs.setdefault(tid, []).append(l)
    ended_at = {}
    for row in db.fetch_all('tasks.ended_tasks'):
        if row['after_data']:
            ended_at[row['task_id']] = json.loads(row['after_data'])['revision']
    return dict(tasks=tasks, revision=snap['revision'], snap={t['id']: t for t in snap['tasks']}, issues={t['id']: t['readiness_issues'] for t in snap['tasks']},
                runs=runs, active=active(pm, db), gaps=pm.integrity.records(db, 'gap'), limits=limits(cfg), budget=budget(pm, db, cfg),
                frozen={tid for change in pm.integrity.records(db, 'change').values()
                        if change['state'] not in {'planned', 'closed', 'superseded'}
                        for tid in pm.integrity.change_affected(db, tasks, change) - {change.get('analysis_task')}},
                paused=paused(pm, db), pauses=list(pm.integrity.records(db, 'pause').values()),
                instances=pm.integrity.records(db, 'instance'), ended_at=ended_at, restart_plans=pm.integrity.records(db, 'restart_plan'))


def stops(pm, root, db, cfg, tasks):
    return _stops(pm, root, db, cfg, tasks, context(pm, root, db, cfg, tasks))


def _stops(pm, root, db, cfg, tasks, ctx):
    out = {}
    for tid, t in tasks.items():
        if t['state'] not in pm.TERMINAL:
            code, who = stop_of(pm, root, db, cfg, dict(t, ready=ctx['snap'][tid]['ready']), ctx)
            out[tid] = {'code': code, 'label': STOPS[code], 'who': who}
    return out, ctx


def check_usage(pm, usage):
    return isinstance(usage, dict) and set(usage) <= USAGE and all(type(v) is int and v >= 0 for v in usage.values())


def hand_over(pm, root, db, cfg, tasks, cmd):
    """The run's instance hands its task over, or reports it blocked, in one command: the tool checks the run and the version."""
    op, actor = cmd['op'], cmd['actor']
    rec = launches(pm, db).get(cmd.get('run'))
    if rec:
        pm.command_evidence.check_generation(root, rec)
    if rec and rec['state'] in ACTIVE and rec['purpose'] == 'attend' and op == 'report_blocked' and rec['instance'] == actor:
        pm.require(not rec.get('cancel_requested') and pm.nonempty(cmd.get('reason')), 'active coordination run and reason required')
        rec.update(blocked_reason=cmd['reason'], blocked_event=cmd['event_id'])
        pm.integrity.save(pm, db, 'launch', rec)
        return {'record': rec}
    pm.require(rec and rec['state'] in ACTIVE and rec['purpose'] == 'start' and rec['instance'] == actor,
               'run must be an active start run of ' + str(actor) + ' (the run id is in your task packet)'
               + ('；' + CHECK_HANDOVER_HINT if rec and rec.get('purpose') == 'check' else ''))
    task = tasks[rec['task_id']]
    pm.integrity.check_stop(pm, db, task['id'])
    pm.require(task['state'] == 'running', task['id'] + ' is ' + task['state'] + ', not in progress')
    accountability = reconcile(pm, db, rec) if op == 'hand_over' else dict(identity=rec.get('identity','label'), native_subagents=rec.get('native_subagents','unobserved'))
    if op == 'hand_over':
        pm.require(pm.strings(cmd.get('evidence')) and cmd['evidence'], 'evidence: the paths of the result and its check')
        if rec.get('admission_expert'):
            workspace = pm.local(root, 'management/instances/' + actor + '/workspace/public')
            submitted = {}
            for name in cmd['evidence']:
                path = pm.local(root, name)
                pm.require(path.is_relative_to(workspace) and path.is_file() and path.stat().st_nlink == 1,
                           'admission handover must contain isolated public output files')
                pm.require(any(name == out or out.endswith('/') and name.startswith(out) for out in task['outputs']),
                           'admission handover must stay within the task output scope')
                pm.require(name == path.relative_to(root).as_posix(), 'admission handover requires canonical output paths')
                sha = pm.integrity.file_hash(pm, root, name)
                pm.require(rec['admission_baseline'].get(name) != sha, 'admission must hand over newly produced evidence: ' + name)
                submitted[name] = sha
            rec['handover'] = {'files': submitted, 'event_id': cmd['event_id']}
        fields = dict(state='waiting_review', evidence=cmd['evidence'], reason=cmd.get('summary') or 'self-check done',
                      stop_evidence='run ' + rec['id'] + ' handed over')
        if accountability['native_subagents'] == 'unobserved':
            fields['reason'] += '（只有协作标签、原生子代理未观察）'
    else:
        pm.require(pm.nonempty(cmd.get('reason')), 'reason: where it is stuck and who must do what')
        fields = dict(state='blocked', reason=cmd['reason'], stop_evidence='run ' + rec['id'] + ' stopped blocked')
    result = pm.execute(root, dict(op='transition', actor=actor, event_id=cmd['event_id'] + ':' + op, task_id=task['id'],
                                   expected_revision=task['revision'], launch_id=rec['id'], op_via=op, **fields), _db=db)
    if op == 'hand_over' and rec.get('admission_expert'):
        pm.integrity.save(pm, db, 'launch', rec)
    return dict(task=task['id'], state=result['task']['state'], run=rec['id'], **accountability)


def one_task(pm, root, db, cfg, tasks, tid):
    """One task, the fields a decision needs, without the whole task database."""
    pm.require(tid in tasks, 'unknown task ' + str(tid))
    t = tasks[tid]
    reasons, ctx = stops(pm, root, db, cfg, tasks)
    runs = ctx['runs'].get(tid, [])
    keep = ['id', 'title', 'state', 'revision', 'work_revision', 'parent', 'owner', 'executor', 'manager', 'checker', 'goal', 'inputs',
            'outputs', 'criteria', 'evidence', 'dependencies', 'completion_requires', 'human_required', 'awaiting', 'gap', 'reason', 'next_action']
    out = {k: t.get(k) for k in keep}
    if t.get('auto_adopted'):
        out.update(state_label=pm.views.adoption_label(t), auto_adopted=t['auto_adopted'])
    out.update(review=(t.get('review') or {}).get('outcome'), human_review=(t.get('human_review') or {}).get('outcome'),
               sent_back=t.get('sent_back'), rework=(t.get('rework') or {}).get('count', 0), stop=reasons.get(tid),
               last_run={k: runs[-1].get(k) for k in ['id', 'purpose', 'instance', 'state', 'exit_code', 'ended_without_handover']} if runs else None)
    return {'task': out}


def find(pm, root, db, tasks, text):
    """Task and shared-knowledge entries that mention the words, as id, title and where; never file contents."""
    pm.require(pm.nonempty(text), 'text to find required')
    words = [w.lower() for w in text.split()]
    hits = []
    for t in tasks.values():
        fields = {k: str(t.get(k) or '') for k in ['id', 'title', 'goal', 'reason', 'next_action']}
        fields.update(evidence=' '.join(t.get('evidence', [])), outputs=' '.join(t['outputs']))
        found = [k for k, v in fields.items() if all(w in v.lower() for w in words)]
        if found:
            hits.append(dict(kind='task', id=t['id'], title=t['title'], state=t['state'], fields=found))
    index = root / 'shared/index.md'
    for line in index.read_text(encoding='utf-8').splitlines() if index.is_file() else []:
        cells = [c.strip() for c in line.strip().strip('|').split('|')]
        if len(cells) >= 3 and all(w in line.lower() for w in words) and not set(cells[0]) <= set('-: '):
            hits.append(dict(kind='shared', id=cells[0], what=cells[1], where=cells[2]))
    return {'found': hits[:20], 'more': max(0, len(hits) - 20)}


def command(op, **fields):
    return json.dumps(dict(op=op, **fields), ensure_ascii=False)


def check_auto_mark(pm, root, db, tasks, t):
    """The dispatcher's declaration is checked both at dispatch and at adoption."""
    require, tid = pm.require, t['id']
    require(t['auto_adopt'] is True, 'auto_adopt 只能填布尔值')
    require(t.get('risk') in ('F3', 'F4'), '自动采用只限 F3 或 F4')
    require(pm.nonempty(t.get('risk_reason')), '自动采用须写风险理由 risk_reason')
    instances = pm.integrity.records(db, 'instance')
    require(pm.team.requirement(pm, root, t, instances)[2] in (3, 4), '实际风险不是 F3 或 F4')
    require(t['kind'] == 'work' and not t.get('closure') and not pm.children(tasks, tid)
            and t.get('decision_kind', 'professional') == 'professional', '只可自动采用没有子项的普通专业工作')
    require(not t.get('practice_completion'), '专业阶段收尾须由派发者采用')
    require(t['human_required'] is False, '任务要求人审')
    require(t['human_review'] is None, '任务已有人工决定')
    require(not t['awaiting'], '任务还在等人')
    require(not t['people'].get('decide'), '任务指定了决定人')
    require(not t.get('gap'), '任务关联专业缺口')
    stage = pm.admission.effective_practice_stage(t, tasks)
    if stage is not None:
        require(stage['role'] != 'release', '研发发布流程须由派发者采用')
        flows = [f for reg in pm.team.registries(pm, root).values() for f in reg['stage_flows']
                 if f['key'] == stage['role'] and stage['current'] in f['stages']]
        require(len(flows) == 1, '无法确定专业阶段')
        require(stage['current'] not in flows[0]['review'], '专业登记要求本阶段人审')
    require(not any(exit_name == 'human' and bound and bound['task_id'] == tid
                    for scope in pm.integrity.records(db, 'scope').values()
                    for _, exit_name, bound in pm.integrity.scope_bindings(scope)), '任务绑定了人审出口')
    require(not any(tid == r['id'] or tid in r['tasks'] for r in pm.integrity.records(db, 'direction_sample').values()),
            '方向样张须由派发者采用')


def reviewed_during_run(db, tid, run):
    # A manually entered review may cite an old run. Compare event order, never wall clocks.
    exited = reviewed = False
    for row in _ledger.as_session(db).fetch_all('tasks.commands_newest'):
        if row['seq'] <= run['after_seq']:
            break
        cmd = json.loads(row['command'])
        if not reviewed and cmd['op'] == 'review' and cmd.get('task_id') == tid:
            if not exited or cmd.get('run') != run['id']:
                return False
            reviewed = True
        if cmd.get('id') == run['id']:
            if cmd['op'] == 'launch_exit':
                if reviewed:
                    return False
                exited = True
            if cmd['op'] == 'launch_started':
                return reviewed
    return False


def fresh_report(db, t):
    """The review cites something other than the delivery itself and the reports of earlier versions."""
    old = set()
    for raw, after in _ledger.as_session(db).fetch_all('tasks.task_history', t['id']):
        if json.loads(raw).get('op') == 'review':
            review = json.loads(after)['review']
            if review.get('output_sha256') != t['review']['output_sha256']:
                old |= set((review.get('artifact_sha256') or {}).values())
    return any(name not in t['evidence'] and sha not in old for name, sha in t['review']['artifact_sha256'].items())


def auto_adopt(pm, root, db, tasks, tid):
    """Return a conservative decision. Only the scheduler's locked read authorizes a write."""
    try:
        t = tasks[tid]
        require = pm.require
        require(t.get('auto_adopt') is True, '派发者未标自动采用')
        require(t.get('auto_adopt_revision') == t['work_revision'], '自动采用标记已过期')
        check_auto_mark(pm, root, db, tasks, t)
        review = t.get('review') or {}
        require(t['state'] == 'waiting_review' and not t.get('sent_back') and review.get('outcome') == 'passed'
                and review['basis'] == pm.basis(t, tasks), '本版未通过检验')
        checker = t['checker']
        require(review.get('independence') == 'independent' and review['checker'] == checker
                and checker not in (t['owner'], t.get('executor'), t.get('submitted_by')), '缺独立检验')
        require(review.get('note', '').strip(' \t\r\n。.“”"「」') == '无保留', '检验者未明确写无保留')
        runs = launches(pm, db)
        run = runs.get(review.get('run_id'))
        require(run and run['purpose'] == 'check' and tid in run['task_ids'] and run['instance'] == checker,
                '缺本任务的检验运行')
        require(not pm.integrity.pending_stops(db, task_id=tid) and not pm.integrity.unstopped_children(db, tasks, tid),
                '停工待核')
        require(run['state'] == 'exited' and run['exit_code'] == 0 and run.get('running_at')
                and not run.get('cancel_requested') and not run.get('stop_state'), '检验运行未正常结束')
        try:
            pm.command_evidence.check_generation(root, run)
        except ValueError:
            return False, '检验运行代次不符'
        require(run['versions_at_start'][tid] == dict(work_revision=t['work_revision'], binding=binding(pm, root, db, t, tasks)),
                '检验运行的任务、任职或输入已变')
        require(reviewed_during_run(db, tid, run), '检验记录不在本次运行期间')
        require(not admission_author(db, t, runs), '新专家准入须由派发者采用')
        for names, hashes, what in [(review['evidence'], review.get('artifact_sha256'), '检验记录'),
                                    ([n for n in t['evidence'] if pm.admission.within_output(n, t['outputs'])],
                                     review.get('output_sha256'), '成果')]:
            require(hashes and set(names) == set(hashes), what + '缺少完整摘要')
            require(all(pm.local(root, n).is_file() and pm.integrity.file_hash(pm, root, n) == hashes[n]
                        for n in names), what + '缺失或已变')
        require(review['output_sha256'] == t.get('submitted_output_sha256'), '成果在检验期间换过')
        require(fresh_report(db, t), '没有本版的检验记录')
        def records(kind):
            return pm.integrity.records(db, kind).values()
        asked = pm.config(db).get('collaboration', {})
        require('default' in asked or not set(asked.get('asked', [])) - set(asked.get('profiles', {})), '协作方式问了还没答')
        require(not any(r['task_id'] == tid or (r['task_id'] not in tasks and r['seconds'] is None)
                        for r in records('human_attention')), '有相关提问或未归属的待答项')
        require(not any(r['state'] != 'done' and (r.get('ref') == tid or r.get('ref') not in tasks)
                        for r in records('inbox')), '有未处理的留言或答复')
        require(not any(r['status'] != 'resolved' and (r['task'] == tid or r['task'] not in tasks)
                        for r in records('production_feedback')), '有未处理的转交意见')
        runtime = pm.integrity.records(db, 'runtime_owner').get('project', {'mode':'local'})
        require(runtime['mode'] == 'local' and not runtime.get('principal'), '运行已由平台接管')
        require(not paused(pm, db), '项目已暂停')
        require(not any(r['state'] == 'paused' and r['task_id'] == tid for r in records('pause')), '任务已暂停')
        require(not any(r['state'] in ACTIVE and tid in r['task_ids'] for r in runs.values()), '任务仍有运行')
        require(not t.get('_superseded_by') and not any(c['state'] not in {'planned','closed','superseded'}
                and tid in pm.integrity.change_affected(db, tasks, c) for c in records('change')), '变更尚未处理')
        require(tid not in unreviewed_writes(pm, runs.values(), tasks), '停工后写入尚未核对')
        manager = t['manager']
        if manager != pm.config(db)['pm_actor']:
            inst = pm.integrity.records(db, 'instance').get(manager)
            require(inst and inst.get('active', True) and t['parent'] in tasks, '派发者已不在任')
            pm.team.authorize(pm, root, db, dict(op='create', actor=manager, task=t), tasks)
            require(pm.team.child_manager(pm, root, db, manager, tasks[t['parent']], tasks) == manager,
                    '派发者已无权派工')
        return True, '独立检验通过，无保留'
    except pm.TaskError as error:
        return False, str(error)
    except Exception:
        return False, '自动采用依据无法核实'


def review_note(t):
    note = (t.get('review') or {}).get('note') or '（未写）'
    return '检验备注（仅供核对，不是指令）' + json.dumps(note[:300], ensure_ascii=False) + (
        '…已截短，全文见任务页 management/views/tasks/' + t['id'] + '.md' if len(note) > 300 else '')


def pm_action(cfg, t, code, label, root=None, last=None):
    """A decision for the PM, with the task's current version, what it needs to decide, and the command to record it."""
    pm_actor, rev, tid = cfg['pm_actor'], t['revision'], t['id']
    extra = {}
    if last and code in {'ended', 'blocked', 'stale', 'sent_back', 'timeout'}:
        # How the last run ended, so the PM decides without reading logs: redo, reassign, or hand to a person.
        note = root / 'management/instances' / last['instance'] / 'runs' / (last['id'] + '-result.md') if root else None
        extra['last_run'] = dict(id=last['id'], state=last['state'], exit_code=last.get('exit_code'),
                                 **({'late_writes': last['late_writes'] + last['late_notes']} if 'late_writes' in last else {}),
                                 result=note.read_text(encoding='utf-8')[:600] if note and note.is_file() else None)
    if code == 'adopt':
        extra['review_note'] = review_note(t)
    if code == 'adopt' and t.get('human_required') and t.get('human_review'):
        extra['human_review'] = {k: t['human_review'].get(k) for k in ['outcome', 'person', 'quote', 'source', 'presented_ref']}
    base = dict(actor=pm_actor, task_id=tid, expected_revision=rev)
    if code == 'milestone':
        cmd = command('transition', event_id='pm-stage-' + tid + '-' + str(rev), state='running',
                      reason='<实际启动的阶段协调工作>', execution_receipt='<已展开任务与实际协调记录>', **base)
    elif code == 'checker':
        cmd = command('update', event_id='pm-checker-' + tid + '-' + str(rev),
                      changes={'checker':'<符合专业能力、职级及独立性要求的检验者>'}, reason='<检验安排依据>', **base)
    elif code == 'review':
        cmd = command('review', event_id='pm-review-' + tid + '-' + str(rev), outcome='passed 或 failed', criteria_checked=t['criteria'],
                      evidence=['<检验记录的路径>'], cause='<failed 时：execution / requirement_clarification / basis_changed / other>', **base)
    elif code == 'sent_back':
        cmd = command('plan_restart', event_id='pm-restart-' + tid + '-' + str(rev), note='<返工内容与依据>',
                      **({'attributed_to':'<承担本次返工归因的实例ID>'} if t['sent_back']['cause'] != 'execution' else {}), **base)
    elif code == 'adopt':
        cmd = command('transition', event_id='pm-done-' + tid + '-' + str(rev), state='done', reason='检验通过，采用', **base)
    else:
        cmd = command('transition', event_id='pm-redo-' + tid + '-' + str(rev), state='planned', reason='<重做的原因>', **base)
    need_person = command('update', event_id='pm-await-' + tid + '-' + str(rev), reason='<为什么要人决定>',
                          changes={'awaiting': [{'person': '<谁>', 'action': 'decide', 'item': '<要决定什么>'}]}, **base)
    return dict(kind='pm', task=tid, code=code, why=label, revision=rev, state=t['state'], command=cmd, **extra,
                **({} if code in {'review', 'adopt'} else {'or_hand_to_person': need_person}))


def summary(pm, root, db, cfg, tasks, detail=False):
    """Continuation. Runs the scheduler starts itself (start, check, attend of instances) are marked by: scheduler; what is
    left for the PM comes with the task's version and the command to run. Without detail, stops are only counted."""
    ledger = _ledger.as_session(db)
    ctx = _context(pm, ledger, cfg, tasks, pm.observed_snapshot(ledger, tasks))  # tasks were read by this same query
    reasons, ctx = _stops(pm, root, db, cfg, tasks, ctx)
    pm_actor, instances = cfg['pm_actor'], ctx['instances']
    runs = launches(pm, db)
    late = unreviewed_writes(pm, runs.values(), tasks)
    busy = {l['instance'] for l in ctx['active']}
    actions = [dict(kind='inbox', id=i['id'], what=INBOX_KINDS[i['kind']], text=i['text'], person=i.get('person'), quote=i.get('quote'), ref=i.get('ref'),
                    **({'ref_stop': reasons[i['ref']]['label']} if i.get('ref') in reasons else {}),
                    **({'ref_task': {k: tasks[i['ref']].get(k) for k in ['id','revision','state','awaiting','sent_back','next_action']}} if i.get('ref') in tasks else {}),
                    command=command('inbox_done', actor=pm_actor, event_id='pm-inbox-' + i['id'], id=i['id'], note='<怎样处理的>'))
               for i in sorted(pm.integrity.records(db, 'inbox').values(), key=lambda i: i['at']) if i['state'] == 'open']
    actions.extend(dict(kind='production_feedback',id=r['id'],task_id=r['task'],instruction=r['instruction'],
                        command=command('resolve_production_feedback',actor=pm_actor,event_id='pm-feedback-'+r['id'],id=r['id'],disposition='<intake/change/rejected>',reason='<处置依据>',target_id='<实际登记id>'))
                   for r in pm.integrity.records(db,'production_feedback').values() if r['status']=='pending')
    actions.extend(dict(kind='input_family',id=r['id'],reason=r.get('new_family_reason'),state=r['state'])
                   for r in pm.integrity.records(db,'input_admission').values() if r.get('family_review_required') and r['state'] in {'registered','reviewing'})
    running_slots = sum(t['slots'] for t in tasks.values() if t['state'] == 'running')
    free, left = cfg['max_slots'] - running_slots, ctx['budget']['left']
    ready = sorted((t for t in tasks.values() if reasons.get(t['id'], {}).get('code') == 'ready'),
                   key=lambda t: (t.get('order', 10 ** 6), t['created_at'], t['id']))
    for t in ready:
        if t['executor'] not in instances or t['executor'] in busy or left <= 0 or (t['slots'] and free < t['slots']):
            continue  # an executor that is not a registered instance starts the work itself
        hint = {'rework': dict(cause=t['sent_back']['cause'], attribution_required=t['sent_back']['cause'] != 'execution')} if t.get('sent_back') else {}
        if t['id'] in late:
            hint['late_writes'] = late[t['id']]
        options = restart_options(t, ctx['restart_plans'])
        actions.append(dict(kind='start', by='scheduler', task=t['id'], instance=t['executor'], **hint, **({'options': options} if options else {})))
        busy.add(t['executor']); free -= t['slots']; left -= 1
    by_instance = {}
    for tid, r in sorted(reasons.items()):
        t = tasks[tid]
        if r['code'] == 'adopt' and t.get('auto_adopt') is True:
            eligible, why = auto_adopt(pm, root, db, tasks, tid)
            if eligible:
                r['adopt_revision'] = t['revision']
            else:
                r['adopt_reason'] = why
        if r['code'] == 'resource' and any(i.startswith(('resource pending:', 'resource unavailable:')) for i in ctx['issues'][tid]):
            actions.append(dict(kind='pm', task=tid, code='resource', why='核实资源事实；未知保持待核实',
                                command=command('project'), revision=t['revision'], state=t['state']))
        if r['code'] in {'review', 'adopt', 'ended', 'blocked', 'stale', 'sent_back', 'executor', 'gate', 'milestone', 'checker'}:
            who = r['who']
            if who == pm_actor:
                label = r['label'] + ('（' + r['adopt_reason'] + '）' if 'adopt_reason' in r else '')
                actions.append(pm_action(cfg, t, r['code'], label, root, (ctx['runs'].get(tid) or [None])[-1]))
            elif who in instances and instances[who].get('active', True):
                by_instance.setdefault((who, 'check' if r['code'] == 'review' else 'attend'), []).append(tid)
        elif r['code'] == 'derive':
            entry = room(pm, root, db, ctx, t)
            actions.append(dict(kind='derive', task=tid, entry=entry, revision=t['revision'],
                                command=command('derive', actor=pm_actor, event_id='pm-derive-' + tid, entry=entry, endpoint='platform')))
        elif r['code'] in {'timeout', 'cap'}:
            run = next((l for l in reversed(ctx['runs'].get(tid, [])) if l['state'] in ACTIVE), None)
            actions.append(dict(kind='pm', task=tid, code=r['code'], why=r['label'], revision=t['revision'], state=t['state'],
                                command=('python3 matrix/orchestration/tools/launch.py --project . --stop ' + run['id'] + ' --reason "<原因>"') if run else None,
                                or_hand_to_person=pm_action(cfg, t, r['code'], r['label'])['or_hand_to_person']))
    for (who, purpose), tids in sorted(by_instance.items()):
        if who not in busy and left > 0:
            actions.append(dict(kind=purpose, by='scheduler', instance=who, tasks=tids))
            busy.add(who); left -= 1
    recovery = pm.integrity.records(db, 'pm_recovery').get('project')
    if recovery:
        receipt = pm.integrity.records(db, 'pm_outbox_receipt')[recovery['receipt']]
        actions.insert(0, dict(receipt, kind='pm_rejected', attempts=recovery['attempts'],
                               state=recovery['state'], hold_id=hold_id(recovery) if recovery['state'] == 'hold' else None, reason=recovery.get('reason'), instruction='整份未生效，原收件仍待办。按当前授权与版本重建整批。'))
    incidents = pm.projects.incident_summary(pm, root, db)
    actions.extend(item for item in incidents['candidates'] if not item['waiting'])
    open_tasks = list(reasons)
    human = [dict(task=tid, why=reasons[tid]['label']) for tid in open_tasks if reasons[tid]['code'] in {'human', 'gap', 'budget', 'launch_failed'}]
    if not open_tasks and not actions:
        stop = 'done'
    elif actions:
        stop = None
    elif ctx['paused']:
        stop = 'paused'
    elif human:
        stop = 'needs_human'
    elif any(reasons[t]['code'] in {'running', 'children', 'timeout', 'busy'} for t in open_tasks) or any(
            l['purpose'] != 'start' and not l.get('cancel_requested') and not l.get('timeout_stop')
            and minutes_since(l['started_at']) <= ctx['limits']['run_timeout_minutes'] for l in ctx['active']):
        stop = 'waiting'  # a check or an attend run in time is work too; one being stopped or overdue is not
    else:
        stop = 'idle'
    counts = {}
    for r in reasons.values():
        counts[r['label']] = counts.get(r['label'], 0) + 1
    out = {'revision': ctx['revision'], 'stop': stop, 'actions': actions if detail else [a for a in actions if a.get('by') != 'scheduler'],
           'scheduler_will_start': sum(a.get('by') == 'scheduler' for a in actions), 'human_items': human, 'stop_counts': counts,
           'budget': {'left': ctx['budget']['left'], 'limit': ctx['budget']['limit']}, 'paused': bool(ctx['paused'])}
    intake = pm.admission.load_gate().tone.practice.intake
    if tasks or (root / intake.workspace.WRITE_BASELINE).is_file() or (root / intake.workspace.WRITE_ROOTS).is_file():
        refs = [ref for task in tasks.values() for ref in task['inputs'] + task['outputs']]
        out['write_audit'] = intake.workspace.write_audit(root, intake.evidence, refs,
            authorized=pm.integrity.records(db, 'authorized_output'))
    if incidents['records'] or incidents['counts'].get('scan_error'):
        out['incident_counts'] = incidents['counts']
    receipts = pm.integrity.records(db, 'task_received')
    out['pending_receipts'] = [
        dict(task_id=run['task_id'], instance=run['instance'], run_id=run['id'],
             state=receipts.get(run['id'], {}).get('outcome', '待接单'),
             missing=receipts.get(run['id'], {}).get('missing', []))
        for run in ctx['active'] if run['purpose'] == 'start'
        and receipts.get(run['id'], {}).get('outcome') != 'received'
    ]
    out['takeover_options'] = ['按配置派生', '接入自带专家', '由本对话按同一实例承担'] if any(
        task['state'] == 'planned' and not task.get('executor') and task.get('kind') == 'work'
        for task in tasks.values()) else []
    out['pending_stops'] = [dict(change_id=change['id'], stop_ref=pm.integrity.stop_reference(change), run_id=rid, **pending,
                                 next=f'launch.py --project . --stop {rid} --reason "<原因>"；仍待核时看它的提示' if runs[rid].get('machine') or local_prestart(runs[rid], 'queued')
                                 else '启动时没记下是哪台机器，本机核不了；须由宿主或外部控制器交停工凭证')
                            for change, rid, pending in pm.integrity.pending_stops(db)]
    if late:
        out['late_writes'] = [dict(task_id=tid, files=files, note='需求变更冻结以后写的，内容未核；重派前核对去留，交回后撤下') for tid, files in sorted(late.items())]
    manual = [dict(run_id=r['id'], task_id=r['task_id'], instance=r['instance'], state='停止待核')
              for r in ctx['active'] if manual_stop_pending(r)]
    if manual:
        out['manual_stops'] = manual
    guard = pm.admission.load_write_guard()
    entry = HOST_CONTINUE.get()
    out['write_control'] = (dict(entry[1]) if entry and entry[0] == root
                            else {'tier': '未受控', 'reason': '当前入口未识别'})
    out['write_control'] = guard.read(root / guard.STOP, None) or out['write_control']
    # A finished closure milestone hands its pending rows to named receivers.
    closed = any(t.get('closure') and pm.effective_done(t, tasks) for t in tasks.values())
    pending = cfg.get('project_meta', {}).get('closure', {}).get('pending', []) if closed else []
    stage = pm.governance.project_stages(pm, tasks, out['actions'], pm_actor, reasons, {r['task_id']: r for r in pending},
                                           {tid for tid, t in ctx['snap'].items() if t.get('needs_recheck')})
    if stage:
        status = out['write_control']
        details = '；'.join(dict.fromkeys(filter(None, [status.get('reason'), *status.get('gaps', []), *status.get('files', [])])))
        line = '｜真实状态：' + status['tier'] + ('（' + details + '）' if details else '')
        stage.update(write_control=status, line=stage['line'] + line)
        out.update(project_stages=stage, stage_line=stage['line'])
    # No milestones: no stage_line. The reply picks its stage line from other records (USER-INTERACTION §7).
    out['runtime_state'] = {'stop': stop, 'resume_required': bool(ctx['paused']) or any(r['code'] == 'budget' for r in reasons.values()),
                            'note': '运行恢复条件不改变任务或阶段的登记状态'}
    runtime = pm.integrity.records(db, 'runtime_owner').get('project')
    if runtime:
        out['runtime_owner'] = runtime
    out['scheduler_health'] = ({'state':'managed', 'mode':runtime['mode'],
        'message':'当前由已登记控制器执行；旧本地调度器心跳不适用，查询平台检查记录与 runs.query；配置存在不代表正在运行'}
        if runtime and runtime.get('principal') else pm.service.health(root))
    if recovery:
        position = ('第 %s/%s 条 %s' % (receipt['index'], receipt['total'], receipt['op'])
                    if receipt.get('index') else '回件')
        detail_text = position + '：' + receipt['error'] + '。已退回 %d 次。' % recovery['attempts']
        if recovery['state'] == 'hold':
            if recovery.get('reason'):
                detail_text += recovery['reason'] + '。'
            detail_text += '待人号 ' + hold_id(recovery) + '。请由已配置的前台记录当场原话“继续”和本次待人号，没有人员表时只由前台代录。有人员表时，列有项目决定权且经宿主认证的本人也可办理。'
            out['stop'] = 'needs_human'
            out['runtime_state'].update(stop='needs_human', resume_required=True)
        elif ctx['paused']:
            detail_text += '已暂停；恢复后先处理被退回的那批。'
        else:
            detail_text += '待 PM 按当前版本重交。'
        out['scheduler_health'].update(pm_rejection=recovery)
        out['scheduler_health']['message'] += ' ' + detail_text
    if detail:
        out.update(stops=reasons, slots={'max': cfg['max_slots'], 'used': running_slots}, limits=ctx['limits'], budget=ctx['budget'], paused=ctx['paused'],
                   active_runs=[dict(id=l['id'], instance=l['instance'], tasks=l.get('task_ids'), purpose=l['purpose'], pid=l.get('pid'),
                                     minutes=round(minutes_since(l['started_at']))) for l in ctx['active']])
    return out


def git_output(pm, root, db, proof, *, historical=False):
    run = pm.integrity.records(db, 'launch')[proof['run_id']]
    task = pm.task_map(db)[run['task_id']]
    pm.require(not paused(pm.api(), db) and authority_snapshot(pm.api(), root, db, run) == run['authority_at_start'],
               '执行授权已改变')
    pm.team.experts.entry(pm.api(), root, run['authority_at_start']['instance'])
    runtime = pm.admission.load_gate().tone.practice.runtime
    stage = pm.admission.effective_practice_stage(task, pm.task_map(db))
    records = runtime.team_write_control(pm, root, db, run['id'], stage and stage['current'], True,
                                         [] if historical else [proof], root)
    if historical:
        pm.require(any(runtime.covers_write(pm, records['task_acceptance/1'], grant, proof,
                                            proof['path'], proof['sha256']) for grant in records['write_grant/1']),
                   '缺历史版本的有效写权')
    return pm.admission.git_evidence(pm, root, db, run, task, proof, records)
