"""Optional delivery/change records in the existing task database. No transport.

Actors and evidence are cooperative records, not authenticated identities.
Legacy tasks acquire no inferred requirements or retroactive approvals.
"""
import importlib.util
from contextvars import ContextVar
import hashlib
import json
import os
import time
from pathlib import Path

_spec = importlib.util.spec_from_file_location('integrity_ledger', Path(__file__).with_name('ledger_store.py'))
_ledger = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_ledger)

WRITE_OPS = {'register_instance', 'register_scope', 'bind_delivery', 'add_exit', 'record_change',
             'assess_change', 'apply_change_plan', 'close_change', 'pause_task', 'resume_task'}
READ_OPS = {'query', 'audit', 'changes'}
EXITS = {'production', 'qa', 'human', 'adoption'}
REVISION_HELP = 'expected_revision 取当前记录的修订号；新记录省略 expected_revision 或填 0'


def records(db, kind):
    db = _ledger.as_session(db)
    if not db.has_table('pm_records'):
        return {}
    try:
        return {r['id']: json.loads(r['data']) for r in db.fetch_all('tasks.records', kind)}
    except (ValueError, TypeError) as error:
        raise _ledger.LedgerUnavailable('invalid stored record: ' + kind) from error


def save(pm, db, kind, value):
    db = _ledger.as_session(db)
    db.apply('tasks.save_record', kind, value['id'], pm.canon(value))


# Trusted reference worker only, scoped to one synchronous result transaction.
candidate_digests = ContextVar('candidate_digests', default={})


def file_hash(pm, root, ref):
    path = pm.local(root, ref)
    pm.require(path.is_file(), 'missing evidence file: ' + ref)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    pm.require(candidate_digests.get().get(ref, digest) == digest, 'evidence changed after verification: ' + ref)
    return digest


def observe(pm, root, task):
    hashes = task.get('artifact_digests', {})
    actual = {}
    for ref in hashes:
        try:
            actual[ref] = file_hash(pm, root, ref)
        except (ValueError, OSError):
            actual[ref] = None
    if hashes:
        task['_observed_artifacts'] = actual
    else:
        task.pop('_observed_artifacts', None)
    return task


def project_level(task, cfg):
    return task.get('kind', 'work') == 'work' and task.get(
        'project_level', task['parent'] is None and task['manager'] == cfg['pm_actor'])


def exit_ok(pm, root, name):
    """A base exit, or production:<profession id> of a registered profession."""
    return name in EXITS or (isinstance(name, str) and name.startswith('production:') and name[11:] in pm.team.registries(pm, root))


def required(scope, member):
    """Exits a member must deliver: the scope's own plus those a master added for it."""
    return scope['required_exits'] + [e for e in scope.get('member_exits', {}).get(member, {}) if e not in scope['required_exits']]


def related(tasks, roots):
    found = set(roots)
    while True:
        more = {t['id'] for t in tasks.values() if t.get('parent') in found or
                set(t['dependencies'] + t.get('completion_requires', [])) & found}
        if more <= found:
            return found
        found |= more


def issue(code, task, action, **fields):
    return dict(code=code, task_id=task, action=action, **fields)




def _tree(path):
    """Everything below a folder; raises when any folder cannot be listed (rglob would silently skip it)."""
    def failed(error):
        raise error
    return [Path(base) / name for base, dirs, names in os.walk(path, onerror=failed) for name in dirs + names]


def output_observation(pm, root, task):
    files = {}
    for out in task['outputs']:
        path = pm.local(root, out)
        try:
            candidates = _tree(path) if path.is_dir() else [path]
        except OSError:
            return None  # A folder that cannot be listed is unknown, not empty.
        for item in candidates:
            if item.is_symlink():
                return None
            if item.is_file():
                if len(files) >= 1000 or item.stat().st_size > 20 * 1024 * 1024:
                    return None
                ref = pm.descendant_ref(root, out, item)
                files[ref] = file_hash(pm, root, ref)
    return files

def output_outline(pm, root, task):
    """Size and times of every output file, without reading contents: for outputs output_observation cannot take in."""
    seen = {}
    for out in task['outputs']:
        path = pm.local(root, out)
        for item in _tree(path) if path.is_dir() else [path]:
            if item.is_symlink() or item.is_file():
                info = item.lstat()
                seen['/'.join([out.rstrip('/'), *item.relative_to(path).parts])] = [info.st_size, info.st_mtime_ns, info.st_ctime_ns]
    return seen


def freeze_generation(db, task_id):
    return sorted(change['id'] for change in records(db, 'change').values()
                  if task_id in change.get('frozen_versions', {}))


def freeze(pm, root, db, tasks, scopes, change):
    db = _ledger.as_session(db)
    roots = change['affected_tasks'] + [scopes[s]['root_task'] for s in change['scope_ids']]
    affected = related(tasks, roots) - {change.get('analysis_task')}
    change.setdefault('frozen_versions', {}).update({tid: tasks[tid]['work_revision'] for tid in affected})
    pending = change.setdefault('pending_stops', {})
    for run in pm.platform.active(pm, db):
        if run['purpose'] != 'start' or run['task_id'] not in affected or run['id'] in pending:
            continue
        try:
            observation = output_observation(pm, root, tasks[run['task_id']])
        except (OSError, ValueError):
            observation = None
        pending[run['id']] = dict(task_id=run['task_id'], work_revision=run['work_revision'],
                                  state='停止待核', frozen_at_ns=time.time_ns(), observation=observation)
        run.update(cancel_requested='变更冻结 ' + change['id'], revision=run['revision'] + 1)
        save(pm, db, 'launch', run)
    if db.has_table('write_grants'):
        for rid, data in db.fetch_all('tasks.grants_by_id'):
            grant = json.loads(data)
            if grant['task_id'] in affected and grant.get('revoked') is False:
                grant['revoked'] = change['id']
                db.apply('tasks.update_grant', pm.canon(grant), rid)


def stop_records(db):
    return [*records(db, 'change').values(), *records(db, 'native_stop').values()]


def freeze_native_run(pm, root, db, run, reason):
    if any(change.get('native_conflict') for change, _, _ in pending_stops(db, run_id=run['id'])):
        return
    task = pm.task_map(db)[run['task_id']]
    try:
        observation = output_observation(pm, root, task)
    except (OSError, ValueError):
        observation = None
    stop = dict(task_id=task['id'], work_revision=run['work_revision'],
                state='停止待核', frozen_at_ns=time.time_ns(), observation=observation)
    save(pm, db, 'native_stop', dict(id=run['id'], native_conflict=True, revision=1,
                                    pending_stops={run['id']: stop}))
    run.update(stop_state='停止待核', cancel_requested=reason, revision=run['revision'] + 1)
    save(pm, db, 'launch', run)


def stop_reference(change):
    return ('native:' if change.get('native_conflict') else 'change:') + change['id']


LOCAL_STOPS = {'never started', 'process group gone', 'person confirmed'}


def stop_proved(change, stop):
    """A stop confirmed by the host (exit codes, files as frozen) or on the machine that ran it (late files were listed for the PM)."""
    proof, ref = stop.get('evidence'), stop_reference(change)
    if not (stop['state'] == '已停' and stop.get('verified_at') and isinstance(proof, dict)
            and proof.get('change_id') == change['id'] and proof.get('stop_ref', ref) == ref):
        return False
    if proof.get('local') in LOCAL_STOPS:
        return bool(not change.get('native_conflict') and proof.get('stop_ref')
                    and (proof['local'] == 'never started' or proof.get('machine')
                         or proof['local'] == 'person confirmed' and proof.get('person')))
    return bool(proof.get('terminations') and proof.get('observation') is not None and stop['observation'] == proof['observation'])


def pending_stops(db, *, task_id=None, run_id=None):
    return [(change, rid, stop) for change in stop_records(db)
            for rid, stop in change.get('pending_stops', {}).items()
            if stop['state'] == '停止待核' and (task_id is None or stop['task_id'] == task_id)
            and (run_id is None or rid == run_id)]


def _plain(output):
    return output.rstrip('/')


def unstopped_children(db, tasks, task_id):
    """Runs of subtasks that a change froze and nobody confirmed stopped, where the subtask shares outputs with this task."""
    below, queue = set(), [task_id]
    while queue:
        parent = queue.pop()
        more = [t['id'] for t in tasks.values() if t.get('parent') == parent and t['id'] not in below]
        below.update(more)
        queue += more
    def shared(a, b):
        return any(x == y or x.startswith(y + '/') or y.startswith(x + '/') for x in map(_plain, a) for y in map(_plain, b))
    return [(change, rid, stop) for change, rid, stop in pending_stops(db) if stop['task_id'] in below
            and shared(tasks[stop['task_id']]['outputs'], tasks[task_id]['outputs'])]


def check_stop(pm, db, task_id):
    pm.require(not pending_stops(db, task_id=task_id), '停止待核：缺少可信停工凭证，保留原写者占用')

def scope_bindings(scope):
    for member in scope['members']:
        for exit_name in required(scope, member):
            yield member, exit_name, scope['bindings'].get(member, {}).get(exit_name)


def scope_issues(pm, root, scope, tasks):
    problems = []
    tid = scope['root_task']
    try:
        current = file_hash(pm, root, scope['source']['path'])
    except (ValueError, OSError):
        current = None
    if current != scope['source_sha256']:
        problems.append(issue('scope_source_changed', tid, 'reconcile the collection through a recorded change', scope_id=scope['id']))
    if not scope['known_complete']:
        problems.append(issue('scope_unknown', tid, 'resolve or explicitly bound the remaining scope', scope_id=scope['id']))
    for member, exit_name, bound in scope_bindings(scope):
        code = None
        if not bound or bound['task_id'] not in tasks:
            code = 'delivery_unmapped'
        else:
            t = tasks[bound['task_id']]
            if t['work_revision'] != bound['work_revision'] or not pm.effective_done(t, tasks):
                code = 'delivery_not_current'
            elif exit_name == 'qa' and t['checker'] == t['owner']:
                code = 'independent_check_missing'
            elif exit_name == 'human' and not t['human_required']:
                code = 'human_gate_missing'
            elif exit_name == 'adoption':
                try:
                    valid = file_hash(pm, root, bound['adoption_source']) == bound['adoption_sha256']
                except (KeyError, ValueError, OSError):
                    valid = False
                if not valid:
                    code = 'adoption_evidence_missing'
        if code:
            problems.append(issue(code, tid, 'link or complete the current scoped delivery evidence',
                                  scope_id=scope['id'], member_id=member, exit=exit_name))
    return problems


def change_affected(db, tasks, change):
    roots = list(change['affected_tasks'])
    roots += [s['root_task'] for sid, s in records(db, 'scope').items() if sid in change['scope_ids']]
    return related(tasks, roots)


def blockers(pm, root, db, tasks, tid, closing=False, applying=None):
    result = []
    for change in records(db, 'change').values():
        if change['id'] == applying or change['state'] in {'closed', 'superseded'}:
            continue
        affected = change_affected(db, tasks, change)
        closing_affected = set(affected)
        if closing:
            for scope in records(db, 'scope').values():
                bound_ids = {b['task_id'] for row in scope['bindings'].values() for b in row.values()}
                if bound_ids & affected:
                    closing_affected.add(scope['root_task'])
            for child in list(closing_affected):
                parent = tasks.get(child, {}).get('parent')
                while parent:
                    closing_affected.add(parent)
                    parent = tasks[parent]['parent']
        if tid not in (closing_affected if closing else affected):
            continue
        if change['state'] != 'planned':
            result.append(issue('change_plan_pending', tid, 'complete impact assessments and apply the plan', change_id=change['id']))
        try:
            unchanged = file_hash(pm, root, change['source']) == change['source_sha256']
        except (ValueError, OSError):
            unchanged = False
        if not unchanged:
            result.append(issue('change_source_changed', tid, 'record the new input as a new change', change_id=change['id']))
    for change, rid, _ in pending_stops(db, task_id=tid):
        result.append(issue('stop_pending', tid, '等待可信控制器核验停工', change_id=change['id'], stop_ref=stop_reference(change), run_id=rid))
    for change, rid, stop in unstopped_children(db, tasks, tid):
        result.append(issue('child_stop_pending', tid, '子任务 ' + stop['task_id'] + ' 的运行还没核实停下，它和本任务写同一处成果；照 continue 的 pending_stops 停它，核不了的先把两边成果路径分开',
                            change_id=change['id'], stop_ref=stop_reference(change), run_id=rid))
    task = tasks[tid]
    if task.get('artifact_digests') and task.get('_observed_artifacts') != task['artifact_digests']:
        result.append(issue('artifact_changed', tid, 're-read the changed artifacts and update their registered digests'))
    if not closing and task['state'] not in pm.TERMINAL and task.get('executor'):
        instances = records(db, 'instance')
        mine = instances.get(task['executor'])
        if mine:
            for other in tasks.values():
                if other['id'] == tid or other['state'] != 'running':
                    continue
                theirs = instances.get(other.get('executor'))
                if not theirs:
                    continue
                overlap = any(a == b or a in b.parents or b in a.parents
                              for a in [pm.local(root, p) for p in mine.get('write_roots', [])]
                              for b in [pm.local(root, p) for p in theirs.get('write_roots', [])])
                if mine['endpoint'] == theirs['endpoint'] or overlap:
                    result.append(issue('instance_or_write_busy', tid, 'wait for the recorded executor to stop or partition write ownership', other_task=other['id']))
    if closing:
        for scope in records(db, 'scope').values():
            if scope['root_task'] == tid:
                result += scope_issues(pm, root, scope, tasks)
    return result


def audit(pm, root, db, tasks, cmd):
    selected = cmd.get('task_ids', list(tasks))
    pm.require(pm.strings(selected) and all(t in tasks for t in selected), 'unknown audit task ids')
    problems = []
    for tid in selected:
        problems += blockers(pm, root, db, tasks, tid, closing=True)
        problems += pm.team.blockers(pm, root, db, tasks, tid, closing=True)
    pauses = []
    for p in records(db, 'pause').values():
        if p['state'] != 'paused' or p['task_id'] not in selected:
            continue
        after = tasks.get(p['resume_after'])
        pauses.append(dict(task_id=p['task_id'], checkpoint=p['checkpoint'], remaining=p['remaining'],
                           resume_when=p['resume_when'], ready_to_review=bool(after and pm.effective_done(after, tasks)),
                           version_changed=tasks[p['task_id']]['work_revision'] != p['work_revision']))
    return dict(issues=problems, resume_candidates=pauses, checked_tasks=len(selected),
                limitation='Checks registered relationships and evidence, not unrecorded intent or professional quality.')


def query(pm, root, db, tasks, cfg, cmd):
    db = _ledger.as_session(db)
    instances = records(db, 'instance')
    level = cmd.get('level', 'project')
    pm.require(level in {'project', 'children', 'all'}, 'invalid query level')
    if level == 'children':
        pm.require(cmd.get('parent') in tasks, 'query parent missing')
    selected = []
    for t in tasks.values():
        if level == 'project' and not project_level(t, cfg):
            continue
        if level == 'children' and t['parent'] != cmd['parent']:
            continue
        role = instances.get(t['owner'], {}).get('role', t.get('role') or t['owner'])
        if cmd.get('role') and role != cmd['role']:
            continue
        if cmd.get('instance') and cmd['instance'] not in {t['owner'], t.get('executor')}:
            continue
        closing_issues = blockers(pm, root, db, tasks, t['id'], closing=True) + pm.team.blockers(pm, root, db, tasks, t['id'], closing=True)
        selected.append(dict(t, role=role, dispatcher=t['manager'], state_label=pm.STATE_NAMES[t['state']], integrity_issues=closing_issues,
                             _current_gate=bool(closing_issues), current_complete=pm.effective_done(t, tasks) and not closing_issues))
    return dict(level=level, registered_scope_only=True, counts=pm.counts(selected, tasks), tasks=selected,
                instances=instances, unmapped_owners=sorted({t['owner'] for t in tasks.values() if t['owner'] not in instances and not t.get('role')}), revision=db.scalar('tasks.revision'),
                observed_at=pm.now(), limitation='An observation time is not the last execution time; endpoints are not liveness proofs.')


def change_ledger(pm, db, tasks, cmd):
    db = _ledger.as_session(db)
    rows = []
    for change in records(db, 'change').values():
        if cmd.get('id') and cmd['id'] not in {change['id'], change.get('change_no')}:
            continue
        if cmd.get('state') and cmd['state'] != change['state']:
            continue
        ids = set(change['affected_tasks']) | {d['task_id'] for d in change.get('dispositions', [])}
        linked = [dict(id=tid, title=tasks[tid]['title'], state=tasks[tid]['state'],
                       state_label=pm.STATE_NAMES[tasks[tid]['state']],
                       remark=tasks[tid].get('deprecation', {}).get('remark', ''))
                  for tid in sorted(ids) if tid in tasks]
        rows.append(dict(change, change_no=change.get('change_no', change['id']), tasks=linked))
    rows.sort(key=lambda c: (c.get('sequence', 0), c['id']))
    return dict(changes=rows, total=len(rows), observed_at=pm.now(),
                revision=db.scalar('tasks.revision'))


def deprecation(pm, db, tid, change_id, applying=None):
    change = records(db, 'change').get(change_id)
    pm.require(change and (change['state'] == 'planned' or change['id'] == applying),
               'deprecation requires an assessed change plan')
    dispositions = change.get('dispositions', []) if change['state'] == 'planned' else [
        d for a in change['assessments'].values() for d in a.get('dispositions', [])]
    pm.require(any(d['task_id'] == tid and d['action'] == 'cancel' for d in dispositions),
               'deprecation requires an assessed change cancellation')
    number = change.get('change_no', change['id'])
    title = change.get('title') or change['quote']
    return dict(change_id=change['id'], change_no=number, requirement=title,
                remark='受 （' + number + '） ' + title + ' 需求调整变更', at=pm.now())


def plan_basis_unchanged(pm, db, task, plan_seq, work_revision):
    """Check every edit since synchronization, including edits later reverted.

    Handover and rework can advance work_revision under the same plan.
    Dispatch, including owner/executor transfers, leaves its basis intact.
    """
    # Follow-up details and the slot count still void the review but leave the
    # agreed plan intact. Resources may be a supplier or a budget, so they stay
    # in the plan. A new checker requires a new review.
    fields = (pm.SEMANTIC_FIELDS - {'next_action', 'source', 'slots'}) | {'checker'}

    def basis(t):
        return {key: t[key] for key in fields if key in t}

    for row in db.fetch_all('tasks.task_events_after', plan_seq, task['id']):
        if not row['after_data']:  # Timeline note without a task mutation.
            continue
        before = json.loads(row['before_data']) if row['before_data'] else {}
        after = json.loads(row['after_data'])
        if before.get('work_revision') != work_revision or basis(before) != basis(after):
            return False
        work_revision = after['work_revision']
    return work_revision == task['work_revision']


def execute(pm, root, db, cmd):
    op, actor = cmd['op'], cmd.get('actor')
    cfg, tasks = pm.config(db), pm.task_map(db)
    scopes, changes = records(db, 'scope'), records(db, 'change')
    if op == 'audit':
        return audit(pm, root, db, tasks, cmd)
    if op == 'query':
        return query(pm, root, db, tasks, cfg, cmd)
    if op == 'changes':
        return change_ledger(pm, db, tasks, cmd)
    kind = {'register_instance': 'instance', 'register_scope': 'scope', 'bind_delivery': 'scope', 'add_exit': 'scope',
            'record_change': 'change', 'assess_change': 'change', 'apply_change_plan': 'change',
            'close_change': 'change', 'pause_task': 'pause', 'resume_task': 'pause'}[op]
    table = records(db, kind)
    if op == 'record_change':
        sequence = max([c.get('sequence', 0) for c in changes.values()] or [0]) + 1
        reserved = {c.get('change_no', c['id']) for c in changes.values()} | set(changes)
        while 'CHG-' + str(sequence).zfill(6) in reserved:
            sequence += 1
        change_no = 'CHG-' + str(sequence).zfill(6)
        rid = cmd.get('id', change_no)
    else:
        rid = cmd['id']
    pm.require(pm.nonempty(rid), 'record id required')
    before = table.get(rid)
    expected = cmd.get('expected_revision')
    if before:
        pm.require(type(expected) is int and expected == before['revision'],
                   f"stale record revision，当前修订号 {before['revision']}。{REVISION_HELP}")
    else:
        pm.require(expected is None or type(expected) is int and expected == 0, REVISION_HELP)
    value = json.loads(pm.canon(before)) if before else {'id': rid, 'revision': 0}
    if op == 'register_instance':
        pm.require(actor == cfg['pm_actor'], 'only PM registers instances')
        pm.require(not records(db, 'instance_config'), 'derive from the confirmed instance configuration')
        spec = cmd['instance']
        pm.require(set(spec) <= {'role','endpoint','write_roots','batch_limit'}, 'unknown instance fields')
        pm.require(type(spec.get('batch_limit', 1000)) is int and 1 <= spec.get('batch_limit', 1000) <= 1000, 'invalid batch_limit')
        pm.require(all(pm.nonempty(spec.get(k)) for k in ['role', 'endpoint']), 'role and real endpoint required')
        pm.require(pm.strings(spec.get('write_roots', [])), 'write_roots must be paths')
        for ref in spec.get('write_roots', []):
            pm.require(pm.local(root, ref) != root, 'instance cannot own the whole project')
        if before and any(t['state'] == 'running' and rid in {t['owner'], t.get('executor')} for t in tasks.values()):
            pm.require(all(before.get(k) == v for k, v in spec.items()), 'stop active instance before changing its route')
        value.update(spec)
    elif op == 'register_scope':
        tid = cmd.get('root_task', value.get('root_task'))
        pm.require(tid in tasks and actor in {tasks[tid]['owner'], tasks[tid]['manager']}, 'scope owner/manager required')
        source = cmd['source']
        path = pm.local(root, source['path'])
        data = raw = json.loads(path.read_text(encoding='utf-8'))
        for key in source.get('keys', []):
            raw = raw[key]
        raw = list(raw.values()) if isinstance(raw, dict) else raw  # e.g. the items of a product-contract snapshot
        pm.require(isinstance(raw, list) and isinstance(source.get('where', {}), dict), 'scope source must select a JSON list or object; where is an object')
        raw = [v for v in raw if all(isinstance(v, dict) and v.get(k) == x for k, x in source.get('where', {}).items())]
        members = [v[source['id_key']] if isinstance(v, dict) else v for v in raw]
        pm.require(pm.strings(members) and len(members) == len(set(members)), 'unique stable member ids required')
        exits = cmd['required_exits']
        pm.require(bool(exits) and pm.strings(exits) and len(set(exits)) == len(exits) and all(exit_ok(pm, root, e) for e in exits), 'invalid delivery exits')
        pm.require(type(cmd['known_complete']) is bool, 'known_complete must be boolean')
        # A production exit of a profession comes from the items' own declared exits; the PM does not add it.
        # The version is the item's own, else the revision of the file it came from.
        revisions = {d.get('path'): d.get('revision') for d in data.get('sources', []) if isinstance(d, dict)} if isinstance(data, dict) and isinstance(data.get('sources'), list) else {}
        def version(v):
            return v.get('version') or revisions.get(v.get('source')) or (data.get('revision') if isinstance(data, dict) else None)
        sources = {}
        for e in exits:
            if e.startswith('production:'):
                silent = [m for m, v in zip(members, raw) if not (isinstance(v, dict) and isinstance(v.get('exits'), (list, dict)) and e[11:] in v['exits'])]
                pm.require(members and not silent, e + ' has no provenance: not declared by item ' + ','.join(silent or ['(none)'])
                           + '; return the item to product, or have a master add the exit with add_exit')
                sources[e] = {'declared_by': [{'item': m, 'version': version(v)} for m, v in zip(members, raw)]}
        keep = cmd.get('member_exits', {})
        pm.require(isinstance(keep, dict) and all(pm.strings(v) for v in keep.values()), 'member_exits maps members to the added exits to keep')
        added = {m: {e: p for e, p in row.items() if e in keep.get(m, list(row))} for m, row in value.get('member_exits', {}).items() if m in members}
        added = {m: row for m, row in added.items() if row}
        digest = file_hash(pm, root, source['path'])
        if before and (members != before['members'] or exits != before['required_exits'] or digest != before['source_sha256'] or cmd['known_complete'] != before['known_complete'] or tid != before['root_task'] or added != before.get('member_exits', {})):
            change = changes.get(cmd.get('change_id'))
            pm.require(change and rid in change['scope_ids'] and change['state'] != 'closed', 'scope amendment needs a recorded change')
            pm.require(pm.nonempty(cmd.get('scope_authorization')), 'scope amendment authorization required')
        value.update(root_task=tid, source=source, source_sha256=digest, members=members, known_complete=cmd['known_complete'],
                     required_exits=exits, exit_sources=sources, member_exits=added, bindings=value.get('bindings', {}))
    elif op == 'bind_delivery':
        pm.require(before is not None, 'scope missing')
        pm.require(actor in {tasks[value['root_task']]['owner'], tasks[value['root_task']]['manager']}, 'scope owner/manager required')
        member, exit_name = cmd['member_id'], cmd['exit']
        pm.require(member in value['members'] and exit_name in required(value, member), 'unknown member or exit')
        tid = cmd['task_id']
        pm.require(tid in tasks and cmd['work_revision'] == tasks[tid]['work_revision'], 'bind the current task version')
        pm.require(tid != value['root_task'], 'delivery evidence must not be the collection parent itself')
        owner = records(db, 'instance').get(tasks[tid]['owner'], {}).get('profession')
        pm.require(not exit_name.startswith('production:') or owner in {None, exit_name[11:]}, 'the bound task belongs to another profession')
        bound = dict(task_id=tid, work_revision=cmd['work_revision'])
        if exit_name == 'adoption':
            bound.update(adoption_source=cmd['adoption_source'], adoption_sha256=file_hash(pm, root, cmd['adoption_source']))
        value['bindings'].setdefault(member, {})[exit_name] = bound
    elif op == 'add_exit':
        pm.require(before is not None, 'scope missing')
        master = records(db, 'instance').get(actor, {})
        pm.require(master.get('master') and master.get('active'), 'an active master instance adds an exit')
        member, exit_name = cmd.get('member_id'), cmd.get('exit')
        pm.require(member in value['members'], 'unknown member')
        pm.require(exit_ok(pm, root, exit_name) and exit_name not in required(value, member), 'invalid or already required exit')
        pm.require(pm.nonempty(cmd.get('reason')), 'reason for the added exit required')
        value.setdefault('member_exits', {}).setdefault(member, {})[exit_name] = dict(added_by=actor, reason=cmd['reason'], at=pm.now())
    elif op == 'record_change' and before and before.get('message_id') and not before.get('analysis_task'):
        pm.require(actor == cfg['pm_actor'] and cmd.get('analysis_task') in tasks,
                   'PM attaches a registered impact-analysis task')
        pm.require(set(cmd) <= {'op', 'actor', 'id', 'event_id', 'expected_revision', 'analysis_task', 'participants'},
                   'attach impact analysis without rewriting the original message')
        parties = cmd.get('participants')
        pm.require(pm.strings(parties) and parties and len(set(parties)) == len(parties),
                   'unique impact participants required')
        value.update(analysis_task=cmd['analysis_task'], participants=parties)
    elif op == 'record_change':
        pm.require(before is None, 'new input requires a new change id')
        affected = cmd.get('affected_tasks', [])
        pm.require(pm.strings(affected) and all(t in tasks for t in affected), 'unknown affected tasks')
        allowed = {cfg['pm_actor'], cfg.get('frontdesk_actor')} | {tasks[t]['owner'] for t in affected}
        pm.require(actor in allowed, 'change receiver must be a coordinator or affected owner')
        early = cmd.get('analysis_task') is None
        message = cmd.get('message_id')
        pm.require(not early or (pm.nonempty(message) and actor in {cfg['pm_actor'], cfg.get('frontdesk_actor')}),
                   'the front desk freezes before impact analysis with the original message id')
        pm.require(early or cmd['analysis_task'] in tasks, 'register an impact-analysis task first')
        pm.require(not message or all(c.get('message_id') != message for c in changes.values()),
                   'original message already has a change record')
        parties = cmd.get('participants', [])
        pm.require(pm.strings(parties) and (early or parties) and len(set(parties)) == len(parties), 'unique impact participants required')
        pm.require(set(cmd.get('scope_ids', [])) <= set(scopes), 'unknown affected scopes')
        pm.require(cmd['type'] in {'add', 'modify', 'remove', 'mixed'} and pm.nonempty(cmd.get('quote')), 'change type and original quote required')
        inherited_tasks, inherited_scopes = set(affected), set(cmd.get('scope_ids', []))
        prior = changes.get(cmd.get('supersedes'))
        if cmd.get('supersedes'):
            pm.require(actor == cfg['pm_actor'] and prior and prior['state'] not in {'closed','superseded'}, 'PM may supersede an open change')
            pm.require(pm.nonempty(cmd.get('supersession_authorization')), 'explicit replacement basis required')
            inherited_tasks.update(prior['affected_tasks'])
            inherited_scopes.update(prior['scope_ids'])
            parties = list(dict.fromkeys(prior['participants'] + parties))
            prior.update(state='superseded', superseded_by=rid, revision=prior['revision']+1, updated_at=pm.now())
            save(pm, db, 'change', prior)
            value['supersedes'] = prior['id']
        pm.require('id' not in cmd or not (rid.startswith('CHG-') and rid[4:].isdigit()) or rid == change_no,
                   'CHG numbers are allocated by the ledger; omit id or use a non-numbered alias')
        pm.require(pm.nonempty(cmd.get('title', cmd['quote'])), 'requirement title required')
        value.update(change_no=change_no, sequence=sequence, created_at=pm.now(), title=cmd.get('title', cmd['quote']),
                     type=cmd['type'], source=cmd['source'], source_sha256=file_hash(pm, root, cmd['source']),
                     quote=cmd['quote'], affected_tasks=sorted(inherited_tasks), scope_ids=sorted(inherited_scopes),
                     analysis_task=cmd.get('analysis_task'), participants=parties, assessments={}, state='assessing')
        if message:
            value['message_id'] = message
            intake = pm.admission.load_gate().tone.practice.intake
            intake.workspace.capture_write_baseline(root, intake.evidence, early=False)
        freeze(pm, root, db, tasks, scopes, value)
    elif op == 'assess_change':
        pm.require(before and value['state'] == 'assessing' and actor in value['participants'], 'assigned impact participant required')
        a = cmd['assessment']
        pm.require(a.get('decision') in {'impacted', 'no_impact', 'pending'} and pm.nonempty(a.get('reason')), 'assessment decision and basis required')
        pm.require(isinstance(a.get('dispositions', []), list), 'dispositions must be a list')
        for d in a.get('dispositions', []):
            pm.require(d.get('action') in {'new', 'update', 'rework', 'keep', 'cancel', 'replace', 'defer'} and pm.nonempty(d.get('task_id')), 'task disposition required')
            if d['task_id'] in tasks:
                pm.require(actor == tasks[d['task_id']]['owner'], 'only the affected owner assesses a task disposition')
            if d['action'] in {'rework', 'replace'}:
                pm.require(d.get('replaces') in tasks, 'successor must name the historical task it replaces')
                pm.require(tasks[d['replaces']]['owner'] == actor, 'only the original owner may propose replacing a task')
                pm.require(tasks[d['replaces']]['state'] == 'done', 'rework a task that is not done in place (same id); successors replace done work')
            if d['action'] == 'defer':
                pm.require(pm.nonempty(d.get('trigger')), 'deferral needs a concrete trigger')
        for c in a.get('commands', []):
            pm.require(c.get('op') in {'create', 'update', 'transition'} and c.get('actor') == actor, 'participants prepare only their own task commands')
        if a['decision'] == 'no_impact':
            pm.require(not a.get('commands') and not a.get('dispositions'), 'no-impact assessment cannot mutate tasks')
        value['assessments'][actor] = a
        value['affected_tasks'] = sorted(set(value['affected_tasks']) | {d['task_id'] for d in a.get('dispositions', []) if d['task_id'] in tasks}
                                         | {d['replaces'] for d in a.get('dispositions', []) if d.get('replaces')})
        freeze(pm, root, db, tasks, scopes, value)
    elif op == 'apply_change_plan':
        pm.require(actor == cfg['pm_actor'] and before and value['state'] == 'assessing', 'PM applies an assessed plan')
        pm.require(value.get('analysis_task') in tasks, 'attach the impact-analysis task before applying the plan')
        pm.require(all(p in value['assessments'] and value['assessments'][p]['decision'] != 'pending' for p in value['participants']), 'impact assessment incomplete')
        pm.require(file_hash(pm, root, value['source']) == value['source_sha256'], 'input changed; record a new change')
        commands = list(cmd.get('pm_commands', []))
        pm.require(all(c.get('actor') == actor and c.get('op') in {'create', 'update', 'transition'} for c in commands), 'PM cannot impersonate a professional owner')
        dispositions = [d for a in value['assessments'].values() for d in a.get('dispositions', [])]
        covered = {d['task_id'] for d in dispositions}
        pm.require(set(value['affected_tasks']) <= covered, 'known affected task lacks a disposition')
        for p in value['participants']:
            prepared = value['assessments'][p].get('commands', [])
            limit = records(db, 'instance').get(p, {}).get('batch_limit', 1000)
            pm.require(len(prepared) <= limit, 'instance batch limit exceeded: '+p)
            commands += prepared
        for c in commands:
            target = c.get('task', {}).get('id') if c['op'] == 'create' else c.get('task_id')
            pm.require(target in covered, 'plan command has no assessed disposition: '+str(target))
        previous = {k: v['revision'] for k, v in tasks.items()}
        for n, c in enumerate(commands):
            child = dict(c, event_id=cmd['event_id'] + ':' + str(n))
            if c['op'] == 'transition' and c.get('state') in {'cancelled', 'deprecated'}:
                pm.require(any(d['task_id'] == c['task_id'] and d['action'] == 'cancel' for d in dispositions),
                           'retirement requires a cancellation disposition')
                pm.require(c.get('change_id', rid) == rid, 'deprecation linked to a different change')
                child.update(state='deprecated', change_id=rid)
            pm.execute(root, child, _db=db, _applying=pm._PlanTransaction(root,db,rid,child))
        current = pm.task_map(db)
        for party, assessment in value['assessments'].items():
            for d in assessment.get('dispositions', []):
                pm.require(current.get(d['task_id'], {}).get('owner') == party, 'disposition does not belong to the assessing owner')
        for d in dispositions:
            tid = d['task_id']
            pm.require(tid in current, 'disposition task missing: ' + tid)
            action = d['action']
            if action in {'new', 'rework', 'replace'}:
                pm.require(tid not in previous, 'new/rework/replace must link a new successor task')
            elif action == 'update':
                pm.require(current[tid]['revision'] != previous.get(tid), 'task update was not applied')
            elif action == 'cancel':
                pm.require(current[tid]['state'] == 'deprecated' and current[tid].get('deprecation', {}).get('change_id') == rid,
                           'change cancellation must be recorded as deprecated with its change reference')
            elif action == 'defer':
                pm.require(current[tid]['state'] in {'planned', 'blocked'}, 'deferred task still active')
        value.update(state='planned', dispositions=dispositions, plan_event=cmd['event_id'],
                     affected_tasks=sorted(set(value['affected_tasks']) | covered),
                     plan_versions={d['task_id']: current[d['task_id']]['work_revision'] for d in dispositions})
    elif op == 'close_change':
        pm.require(actor == cfg['pm_actor'] and before and value['state'] == 'planned', 'PM closes a synchronized change')
        pm.require(pm.effective_done(tasks[value['analysis_task']], tasks), 'impact analysis task is not complete')
        plan = db.fetch_one('tasks.replay', value['plan_event'])
        plan_seq = json.loads(plan['result']).get('event_seq') if plan else None
        for d in value['dispositions']:
            if d['action'] == 'cancel':
                retired = tasks[d['task_id']]
                pm.require(retired['state'] == 'deprecated' and retired.get('deprecation', {}).get('change_id') == rid,
                           'task retirement changed; reconcile before closing this change')
            if d['action'] not in {'keep', 'cancel'}:
                tid = d['task_id']
                pm.require(plan_seq and plan_basis_unchanged(pm, db, tasks[tid], plan_seq, value['plan_versions'][tid]),
                           'plan version changed; reconcile through a new change')
                pm.require(pm.effective_done(tasks[tid], tasks), 'changed delivery incomplete: ' + tid)
        for sid in value['scope_ids']:
            pm.require(not scope_issues(pm, root, scopes[sid], tasks), 'changed collection incomplete: ' + sid)
        pm.require(file_hash(pm, root, value['source']) == value['source_sha256'], 'change source changed')
        value['state'] = 'closed'
    elif op == 'pause_task':
        tid = cmd['task_id']
        pm.require(tid in tasks and actor == tasks[tid]['owner'], 'task owner pauses work')
        pm.require(not before or before['state'] != 'paused', 'pause already active')
        pm.require(cmd['resume_after'] in tasks and cmd['resume_after'] != tid, 'resume prerequisite missing/self')
        pm.require(all(pm.nonempty(cmd.get(k)) for k in ['checkpoint', 'resume_when', 'reason']) and pm.strings(cmd.get('remaining')) and cmd['remaining'], 'checkpoint, remaining work and resume condition required')
        graph = {p['task_id']: p['resume_after'] for p in records(db, 'pause').values() if p['state'] == 'paused'}
        graph[tid] = cmd['resume_after']
        seen, cursor = set(), tid
        while cursor in graph:
            pm.require(cursor not in seen, 'resume cycle')
            seen.add(cursor)
            cursor = graph[cursor]
        pm.require(tasks[tid]['state'] not in pm.TERMINAL, 'closed work cannot be paused')
        if tasks[tid]['state'] != 'blocked':
            pm.execute(root, dict(op='transition', actor=actor, task_id=tid,
                       expected_revision=cmd['task_revision'], state='blocked', reason=cmd['reason'],
                       stop_evidence=cmd.get('stop_evidence'), event_id=cmd['event_id']+':pause'), _db=db)
        else:
            pm.require(cmd['task_revision'] == tasks[tid]['revision'], 'stale task revision')
        value.update(task_id=tid, work_revision=tasks[tid]['work_revision'], checkpoint=cmd['checkpoint'],
                     remaining=cmd['remaining'], resume_after=cmd['resume_after'], resume_when=cmd['resume_when'], state='paused')
    elif op == 'resume_task':
        pm.require(before and value['state'] == 'paused', 'pause missing')
        tid = value['task_id']
        pm.require(actor == tasks[tid]['owner'], 'task owner resumes work')
        pm.require(pm.effective_done(tasks[value['resume_after']], tasks), 'interruption task not complete')
        pm.require(tasks[tid]['work_revision'] == value['work_revision'] or pm.nonempty(cmd.get('rebase_evidence')), 'changed checkpoint needs revalidation evidence')
        pm.require(not blockers(pm, root, db, tasks, tid), 'resume blocked by pending change/evidence')
        pm.execute(root, dict(op='transition', actor=actor, task_id=tid, expected_revision=cmd['task_revision'],
                   state='planned', reason=cmd['reason'], event_id=cmd['event_id']+':resume'), _db=db)
        value['state'] = 'resumed'
    value.update(revision=value['revision']+1, updated_at=pm.now())
    save(pm, db, kind, value)
    return dict(record=value, previous=before)
