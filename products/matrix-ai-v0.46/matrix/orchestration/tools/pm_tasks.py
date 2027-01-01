#!/usr/bin/env python3
"""Local, cooperative task ownership + atomic events. No transport or daemon."""
from contextlib import nullcontext
import copy
import base64
import argparse
from contextvars import ContextVar
import importlib.util
from types import SimpleNamespace
import hashlib
import html
import json
import os
from pathlib import Path
import re
import sys
if __name__ == '__main__':
    sys.dont_write_bytecode = True
import tempfile
from datetime import datetime, timezone

_spec = importlib.util.spec_from_file_location('pm_integrity', Path(__file__).with_name('pm_integrity.py'))
integrity = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(integrity)
_team_spec = importlib.util.spec_from_file_location('pm_team', Path(__file__).with_name('pm_team.py'))
team = importlib.util.module_from_spec(_team_spec)
_team_spec.loader.exec_module(team)
_views_spec = importlib.util.spec_from_file_location('pm_views', Path(__file__).with_name('pm_views.py'))
views = importlib.util.module_from_spec(_views_spec)
_views_spec.loader.exec_module(views)
_platform_spec = importlib.util.spec_from_file_location('pm_platform', Path(__file__).with_name('pm_platform.py'))
platform = importlib.util.module_from_spec(_platform_spec)
_platform_spec.loader.exec_module(platform)
_governance_spec = importlib.util.spec_from_file_location('pm_governance', Path(__file__).with_name('pm_governance.py'))
governance = importlib.util.module_from_spec(_governance_spec)
_governance_spec.loader.exec_module(governance)
_service_spec = importlib.util.spec_from_file_location('scheduler_service', Path(__file__).with_name('scheduler_service.py'))
service = importlib.util.module_from_spec(_service_spec)
_service_spec.loader.exec_module(service)
_project_spec = importlib.util.spec_from_file_location('pm_project', Path(__file__).with_name('pm_project.py'))
projects = importlib.util.module_from_spec(_project_spec)
_project_spec.loader.exec_module(projects)

_admission_spec = importlib.util.spec_from_file_location('pm_admission', Path(__file__).with_name('pm_admission.py'))
admission = importlib.util.module_from_spec(_admission_spec)
_admission_spec.loader.exec_module(admission)

_direction_spec = importlib.util.spec_from_file_location('pm_direction', Path(__file__).with_name('pm_direction.py'))
direction = importlib.util.module_from_spec(_direction_spec)
_direction_spec.loader.exec_module(direction)


_evidence_spec = importlib.util.spec_from_file_location('pm_command_evidence', Path(__file__).resolve().parents[2] / 'base/tools/review_evidence.py')
command_evidence = importlib.util.module_from_spec(_evidence_spec)
_evidence_spec.loader.exec_module(command_evidence)

def api():
    return SimpleNamespace(**globals())


SCHEMA = 'pm-tasks/0.1'
STATES = {'planned', 'running', 'waiting_review', 'blocked', 'done', 'cancelled', 'deprecated'}
TERMINAL = {'done', 'cancelled', 'deprecated'}
RETIRED = {'cancelled', 'deprecated'}
RELATIONS = ('decide', 'clarify', 'designate', 'execute', 'inform')
STATE_NAMES = {'planned': '未开始', 'running': '进行中', 'waiting_review': '待审', 'blocked': '受阻', 'done': '完成', 'cancelled': '已取消', 'deprecated': '已弃用'}
RELATION_NAMES = {'decide': '决定', 'clarify': '澄清', 'designate': '指定', 'execute': '执行或试用', 'inform': '知悉'}
ACTIONS = {'decide', 'clarify', 'designate', 'execute'}
KINDS = {'work', 'stage', 'coordination', 'rule_maintenance'}
ROSTER = 'management/people.json'
# Coordination facts: who is involved, what is awaited (an expertise gap included), where a task sits in the plan.
# Changing them does not invalidate professional verification of the work itself.
COORDINATION = {'awaiting', 'people', 'direction', 'stage', 'derived_from', 'gap', 'order', 'timeout_minutes', 'expanded'}
MANAGER_COORDINATION = {'executor', 'checker', 'direction', 'timeout_minutes', 'order', 'expanded'}
SEMANTIC_FIELDS = {'title','next_action','goal','inputs','outputs','criteria','dependencies','completion_requires',
                   'human_required','resources','slots','source','artifact_digests',
                   'difficulty','risk','risk_reason'} | governance.FIELDS | admission.FIELDS
SAFE_ID = r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}'
# Rework causes, written by the checker of a failed review or by the manager who reopens finished work.
REWORK = {'execution', 'requirement_clarification', 'basis_changed', 'other'}
NOTICES = {'F1_output': 'F1 成果', 'Q0': 'Q0', 'Q1': 'Q1', 'Q2': 'Q2'}
CONFLICT_LEVELS = {'tool', 'master', 'owner', 'pm', 'human'}
# Expertise gaps: work needing a profession the project has not set up waits for the person's choice.
GAP_OPS = {'gap_open', 'gap_decide', 'gap_close'}
GAP_KINDS = {'not_in_kit': '本包没有', 'not_set_up': '项目未设立'}
GAP_CHOICES = {'expert': '指定专家', 'self': '由当前实例完成', 'human': '列为人工待办'}
GAP_STATES = dict(GAP_CHOICES, open='等人选择', closed='已关闭')
ROOT_MARK = '\x00root/'  # resolved to the relative path from each view file to the project root


class TaskError(ValueError):
    pass


def require(condition, message, *, field=None):
    if not condition:
        error = TaskError(message)
        error.field = field
        raise error


def canon(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def local(root, rel):
    try:
        label, folder, path = command_evidence.root_reference(root, rel)
    except ValueError as error:
        raise TaskError(str(error)) from error
    return command_evidence.staged_path(folder, path.as_posix()) if label == 'project' else folder / path


def descendant_ref(root, parent, path):
    label, folder, _ = command_evidence.root_reference(root, parent)
    return command_evidence.relative_reference(label, folder, path)


def roster(root):
    """People list maintained by the project (or synced from its member system); read only."""
    path = local(root, ROSTER)
    if not path.is_file():
        return None
    data = json.loads(path.read_text(encoding='utf-8'))
    people = data.get('people')
    require(isinstance(people, list), 'people.json: people list required')
    groups = data.get('groups', [])
    require(isinstance(groups, list) and all(isinstance(g, dict) and re.fullmatch(SAFE_ID, str(g.get('id', ''))) for g in groups), 'people.json: group ids must be simple identifiers')
    ids = [p.get('id') if isinstance(p, dict) else None for p in people]
    require(all(isinstance(i, str) and re.fullmatch(SAFE_ID, i) for i in ids) and len(ids) == len(set(ids)), 'people.json: unique simple person ids required')
    for p in people:
        require(nonempty(p.get('name')), 'people.json: name required for ' + p['id'])
        for key in ['groups', 'decides']:
            require(strings(p.get(key, [])), 'people.json: ' + key + ' must be a string list')
        require(all(re.fullmatch(SAFE_ID, g) for g in p.get('groups', [])), 'people.json: group ids must be simple identifiers')
    result = {'people': {p['id']: p for p in people}, 'groups': {g['id']: g.get('name') or g['id'] for g in groups}}
    governance.masters(api(), result)
    # The roster is external/read-only; collaboration choices live in the event-backed task DB.
    path = local(root, admission.load_write_guard().TASK_DB)
    if admission.load_write_guard().ledger_store_for(root, 'tasks', path=path).present():
        with session(root, readonly=True) as db:
            row = db.fetch_one('tasks.config')
            if row:
                result['config'] = json.loads(row['value'])
    return result


def team_mode(people):
    return bool(people) and len(people['people']) >= 2


def deciders(tid, tasks, people):
    """Who may decide for a task and how far upstream they sit (higher wins conflicts)."""
    t = tasks.get(tid, {})
    if t.get('profession') and (people or {}).get('config', {}).get('collaboration'):
        recipient = governance.route(api(), people, people['config'], t['profession'], t.get('decision_scope'),
                                     t.get('decision_kind', 'professional'), tid, t.get('risk'))['person']
        return {recipient: 0}
    ranks, frontier, seen = {}, [(tid, 0)], set()
    while frontier:
        k, depth = frontier.pop(0)
        if k in seen or k not in tasks:
            continue
        seen.add(k)
        for p in tasks[k].get('people', {}).get('decide', []):
            ranks[p] = max(ranks.get(p, -1), depth)
        frontier.extend((up, depth + 1) for up in tasks[k].get('derived_from', []))
    for pid, p in (people or {}).get('people', {}).items():
        if 'project' in p.get('decides', []):
            ranks[pid] = 10 ** 6
    return ranks


def authorized(person, tids, tasks, people):
    """The person-authority check of human_review, for decisions recorded by other operations."""
    require(nonempty(person), 'deciding person required')
    if people:
        require(person in people['people'], 'team project: record which listed person decided')
        require(any(person in deciders(t, tasks, people) for t in tids), 'person has no decision authority for this task or its upstream')


def check_usage(usage):
    if usage is not None:
        require(isinstance(usage, dict) and usage and set(usage) <= {'cost', 'currency', 'tokens', 'seconds'}, 'usage fields: cost, currency, tokens, seconds')
        require(all(type(v) in (int, float) and v >= 0 for k, v in usage.items() if k != 'currency') and nonempty(usage.get('currency', 'x')), 'usage values must be non-negative numbers; currency text')


def rework(cmd, before, sent_back):
    """A rework of the same task: cause, note and who it is counted for (the producer for execution)."""
    reason = cmd.get('rework_reason') or (sent_back or {}).get('cause')
    require(reason in REWORK and nonempty(cmd.get('note')), 'rework needs rework_reason (execution/requirement_clarification/basis_changed/other) and note')
    require(not sent_back or reason == sent_back['cause'], 'the checker wrote the rework cause; dispute it through conflict')
    producer = (sent_back or {}).get('producer') or before.get('executor') or before['owner']  # who made the work sent back
    who = cmd.get('attributed_to') or (producer if reason == 'execution' else None)
    require(nonempty(who), 'attributed_to (an instance id) required unless the cause is execution')
    return dict(count=(before.get('rework') or {}).get('count', 0) + 1, reason=reason, note=cmd['note'], attributed_to=who, at=now())


def check_people(t, people):
    if not people:
        return
    known = people['people']
    named = [p for v in t.get('people', {}).values() for p in v] + [a['person'] for a in t.get('awaiting', [])]
    unknown = sorted(set(p for p in named if p not in known))
    require(not unknown, 'unknown person ids (not in people.json): ' + ','.join(unknown))


def _task_store(root, readonly):
    root = Path(root).resolve()
    path = local(root, admission.load_write_guard().TASK_DB)
    if readonly:
        require(admission.load_write_guard().ledger_store_for(root, 'tasks', path=path).present(), 'task database missing; initialize explicitly with known project configuration only. For an authorized planning request, save a provisional plan and setup gaps in management/progress.md now; leave executor unassigned and execution unstarted. Missing database does not prohibit saving that draft.')
        return admission.load_write_guard().ledger_store_for(root, 'tasks', path=path)
    else:
        command_evidence.maintenance(root)
        path.parent.mkdir(parents=True, exist_ok=True)
        return admission.load_write_guard().ledger_store_for(root, 'tasks', path=path, schema='''
      CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
      CREATE TABLE IF NOT EXISTS tasks (id TEXT PRIMARY KEY, data TEXT NOT NULL);
      CREATE TABLE IF NOT EXISTS pm_records (kind TEXT NOT NULL, id TEXT NOT NULL, data TEXT NOT NULL, PRIMARY KEY(kind,id));
      CREATE TABLE IF NOT EXISTS events (
        seq INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT UNIQUE NOT NULL,
        command TEXT NOT NULL, task_id TEXT, actor TEXT NOT NULL,
        occurred_at TEXT NOT NULL, recorded_at TEXT NOT NULL,
        before_data TEXT, after_data TEXT, result TEXT NOT NULL);
      CREATE TABLE IF NOT EXISTS write_grants (id TEXT PRIMARY KEY, data TEXT NOT NULL);
        ''')


def session(root, readonly=False):
    return _task_store(root, readonly).session(readonly=readonly, named=True, timeout=20, isolation_level=None)


def connect(root, readonly=False):
    import sqlite3
    store = _task_store(root, readonly)
    options = dict(timeout=20, isolation_level=None)
    db = store.reader(**options) if readonly else store.writer(**options)
    db.row_factory = sqlite3.Row
    return db


def nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def strings(value):
    return isinstance(value, list) and all(nonempty(x) for x in value)


class _ObservedTask(dict):
    """随本次读库结果传递维护上下文，不写入任务记录。"""

    def projection(self, **fields):
        result = _ObservedTask(self, **fields)
        result.authority = self.authority
        return result


def admission_graph(root, db, tasks):
    # 准入试算会传入尚未落库的交接图。先核项目库，升级后只认已核过的完成来源。
    if not tasks:
        return tasks
    raw = [key for key, task in tasks.items()
           if task.get('state') == 'done' and not isinstance(task, _ObservedTask)]
    if not raw:
        return tasks
    root = Path(root).resolve()
    with command_evidence.authority_session(root, db):
        require(not command_evidence.task_maintenance(root), '升级后的交接来源缺维护上下文，请重新读取原任务')
    result = tasks.copy()
    for key in raw:
        result[key] = _ObservedTask(tasks[key])
        result[key].authority = (root, None)
    return result


def task_map(db, *, gate_ids=None):
    with command_evidence.task_read():
        return _task_map(db, gate_ids=gate_ids)


def completion_edges(task, tasks):
    """直接前置及子任务。已固定版本和已退役的边仍用于查上游专审。"""
    fixed = task.get('_scope_dependency_revisions', {})
    for dep in task['dependencies'] + task.get('completion_requires', []):
        yield dep, not (dep in fixed and dep in task['dependencies'])
    for child in children(tasks, task['id']):
        yield child['id'], child['state'] not in RETIRED


def completion_closure(tasks, gate_ids, scopes, obligations):
    # 范围和专审各自保留版本、来源及缺件判定，走边与收口使用同一组生成器。
    pending = list(gate_ids)
    seen = set()
    while pending:
        tid = pending.pop()
        if tid in seen or tid not in tasks:
            continue
        seen.add(tid)
        pending.extend(dep for dep, _ in completion_edges(tasks[tid], tasks))
        for scope in scopes:
            if scope['root_task'] == tid:
                pending.extend(bound['task_id'] for _, _, bound in integrity.scope_bindings(scope) if bound)
        pending.extend(ob.get('review_task') for ob in team.required_reviews(obligations, {tid}))
    return seen


def _task_map(db, *, gate_ids=None):
    db = integrity._ledger.as_session(db)
    location = db.ledger_path()
    require(location is not None, '缺少任务库维护上下文，请从原项目读取任务')
    root = location.parent.parent.parent
    tasks = {r['id']: _ObservedTask(integrity.observe(api(), root, json.loads(r['data'])))
             for r in db.fetch_all('tasks.tasks_by_id')}
    generation = None
    scopes = integrity.records(db, 'scope').values()
    if gate_ids is not None:
        obligations = integrity.records(db, 'participation_obligation').values()
        gate_ids = completion_closure(tasks, gate_ids, scopes, obligations)
    for c in integrity.records(db, 'change').values():
        if c['state'] not in {'planned', 'closed'}:
            continue
        for d in c.get('dispositions', []):
            if d.get('replaces') in tasks:
                tasks[d['replaces']]['_superseded_by'] = d['task_id']
    try:
        state = command_evidence.task_maintenance(root)
        generation = state.get('generation')
        impact = state.get('impact', {})
        restricted = impact.get('affected_tasks', [])
        for item in impact.get('items', []):
            receipt = state.get('references', {}).get(item['id'])
            task = tasks.get(item['task'])
            if task and receipt:
                task.setdefault('_upgrade_references', {})[item['id']] = dict(
                    purpose=item['purpose'], object=item['object'], receipt=receipt)
                review = task.get('human_review')
                if (item['purpose'] == 'task_review' and review and review.get('review_receipt') and
                        command_evidence.upgrade_reference(review['review_receipt'], root) == item['object']):
                    task['human_review'] = dict(review, review_receipt=receipt)
    except (OSError, KeyError, ValueError, TypeError, AttributeError):
        restricted = tasks
    for task in tasks.values():
        task.authority = (root, generation) if gate_ids is None or task['id'] in gate_ids else None
    for key in restricted:
        if key in tasks:
            tasks[key]['_current_gate'] = True
    for task in tasks.values():
        if (gate_ids is None or task['id'] in gate_ids) and task['state']=='done' and (task.get('admitted_inputs') or task.get('intake_review_id') or task.get('practice_stage')):
            task['_current_gate'] = task.get('_current_gate', False) or bool(admission.production_issues(api(), root, db, task, tasks))
    for scope in scopes:
        if scope['root_task'] in tasks and integrity.scope_issues(api(), root, scope, tasks):
            tasks[scope['root_task']]['_scope_incomplete'] = True
    if gate_ids is not None:
        # A bounded consumer must see the same current completion blockers as status.
        # Keep the closure bounded: downstream release gates must not recurse into QA.
        current_gates(root,db,tasks,gate_ids=gate_ids)
    return tasks


def config(db):
    db = integrity._ledger.as_session(db)
    row = db.fetch_one('tasks.config')
    require(row is not None, 'initialize project first')
    return json.loads(row[0])


def children(tasks, parent):
    return [t for t in tasks.values() if t['parent'] == parent]


def use_task_review(root, task, db=None):
    review = task.get('human_review') or {}
    receipt = review.get('review_receipt')
    if receipt:
        command_evidence.use_record(root, 'task_review', task['id'], review, receipt)
        _, manifest = command_evidence.verify_bundle(root, receipt)
        command_evidence.use_answer(root, manifest['context'], receipt, db=db)


def effective_done(t, tasks):
    with command_evidence.task_read():
        return _effective_done(t, tasks)


def _effective_done(t, tasks):
    if not isinstance(t, _ObservedTask) or tasks.get(t.get('id')) is not t or not getattr(t, 'authority', None):
        return False
    root, generation = t.authority
    if t.get('state') == 'done':
        try:
            state = command_evidence.task_maintenance(root)
            if generation != state.get('generation') or t['id'] in state.get('impact', {}).get('affected_tasks', ()):
                return False
            if state:
                use_task_review(root, t)
        except (OSError, KeyError, ValueError, TypeError, AttributeError):
            return False
    if t.get('_superseded_by') or t.get('_scope_incomplete') or t.get('_current_gate'):
        return False
    if t.get('artifact_digests') and t.get('_observed_artifacts') != t['artifact_digests']:
        return False
    if t['state'] != 'done' or not t.get('review'):
        return False
    b = basis(t, tasks)
    if t['review']['outcome'] != 'passed' or t['review']['basis'] != b:
        return False
    if t['human_required'] and not (t.get('human_review') and t['human_review']['outcome'] == 'approved' and t['human_review']['basis'] == b):
        return False
    return all(effective_done(tasks[dep], tasks) for dep, required in completion_edges(t, tasks) if required)


def counts(items, tasks):
    active = [t for t in items if t['state'] not in RETIRED]
    # 查询行会追加角色和收口问题，仍须用原任务图的维护上下文。
    done = sum(not t.get('_current_gate') and effective_done(tasks[t['id']], tasks) for t in active)
    return {'total': len(active), 'done': done, 'remaining': len(active) - done,
            'cancelled': sum(t['state'] == 'cancelled' for t in items),
            'deprecated': sum(t['state'] == 'deprecated' for t in items),
            'needs_recheck': sum(t['state'] == 'done' for t in active) - done,
            'states': {s: sum(t['state'] == s for t in active) for s in sorted(STATES - RETIRED)}}


def validation(t, tasks):
    required = ['title', 'owner', 'manager', 'checker', 'goal', 'next_action']
    require(all(nonempty(t.get(x)) for x in required), 'missing task responsibility/goal/next action')
    require(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,95}', t['id']) is not None, 'invalid task id')
    for key in ['inputs', 'outputs', 'criteria', 'evidence', 'dependencies', 'resources']:
        require(strings(t.get(key)), key + ' must be a string list')
    require(t['inputs'] and t['outputs'] and t['criteria'], 'input, deliverable and acceptance criteria required')
    require(len(t['dependencies']) == len(set(t['dependencies'])), 'duplicate dependencies')
    require(t['state'] in STATES, 'invalid state')
    require(type(t['slots']) is int and 0 <= t['slots'] <= 64, 'invalid slots')
    require(type(t['human_required']) is bool, 'human_required must be boolean')
    require(type(t['expanded']) is bool, 'expanded must be boolean')
    require(type(t.get('first_increment',False)) is bool, 'first_increment must be boolean')
    require('project_level' not in t or type(t['project_level']) is bool, 'project_level must be boolean')
    require(t.get('difficulty') is None or team.level(t['difficulty']) is not None, 'difficulty must be T1–T9')
    require(t.get('risk') is None or team.risk(t['risk']) is not None, 'risk must be F0–F5')
    require(t.get('risk_reason') is None or nonempty(t['risk_reason']), 'risk_reason must be text')
    require(not (set(t) & governance.FIELDS) or nonempty(t.get('profession')), 'decision routing needs a profession', field='profession')
    require(t.get('decision_kind', 'professional') in governance.KINDS, 'invalid decision kind')
    require('decision_scope' not in t or nonempty(t['decision_scope']), 'decision_scope must be text')
    origin = t.get('origin')
    require(origin is None or (isinstance(origin, dict) and set(origin) == {'kind', 'id', 'from'} and origin['kind'] == 'request'
            and nonempty(origin['id']) and nonempty(origin['from'])), 'origin needs kind "request", id and from')
    hashes = t.get('artifact_digests', {})
    require(isinstance(hashes, dict) and all(nonempty(k) and re.fullmatch(r'[a-f0-9]{64}', str(v)) for k,v in hashes.items()), 'artifact_digests must map paths to sha256')
    for dep in t['dependencies']:
        require(dep in tasks and dep != t['id'], 'unknown or self dependency: ' + dep)
        ancestor = tasks[dep].get('parent')
        seen_ancestors = set()
        while ancestor:
            require(ancestor != t['id'], 'start dependency cannot be a descendant: ' + dep)
            require(ancestor not in seen_ancestors, 'containment cycle')
            seen_ancestors.add(ancestor)
            ancestor = tasks.get(ancestor, {}).get('parent')
    # Completion prerequisites: work may start before them, but cannot complete until they are done.
    finish = t.get('completion_requires', [])
    require(strings(finish), 'completion_requires must be a task id list')
    require(len(finish) == len(set(finish)) and not set(finish) & set(t['dependencies']), 'duplicate completion prerequisite or also listed as dependency')
    for dep in finish:
        require(dep in tasks and dep != t['id'], 'unknown or self completion prerequisite: ' + dep)
    require(t.get('kind', 'work') in KINDS, 'kind must be work or stage')
    require(type(t.get('closure', False)) is bool and (not t.get('closure') or t.get('kind') == 'stage'), 'closure must be a stage milestone')
    stage = t.get('stage')
    if stage is not None:
        require(t.get('kind', 'work') == 'work', 'a stage milestone cannot belong to another stage')
        require(stage in tasks and stage != t['id'] and tasks[stage].get('kind') == 'stage', 'stage must reference a registered stage milestone')
    require(isinstance(t.get('direction', ''), str), 'direction must be text')
    people = t.get('people', {})
    require(isinstance(people, dict) and set(people) <= set(RELATIONS) and all(strings(v) for v in people.values()),
            'people relations must be decide/clarify/designate/execute/inform person lists')
    require(strings(t.get('derived_from', [])), 'derived_from must be a task id list')
    for up in t.get('derived_from', []):
        require(up in tasks and up != t['id'], 'unknown or self derivation: ' + up)
    awaiting = t.get('awaiting', [])
    require(isinstance(awaiting, list) and all(isinstance(a, dict) and set(a) <= {'person', 'action', 'item', 'ref'}
            and nonempty(a.get('person')) and a.get('action') in ACTIONS and nonempty(a.get('item')) for a in awaiting),
            'awaiting items need person, action (decide/clarify/designate/execute) and item')
    require(t.get('gap') is None or (isinstance(t['gap'], str) and re.fullmatch(r'G-\d{3,}', t['gap']) is not None), 'gap must be a gap id such as G-001')
    require(t.get('order') is None or (type(t['order']) is int and t['order'] >= 0), 'order must be a non-negative integer')
    require(t.get('timeout_minutes') is None or (type(t['timeout_minutes']) is int and 1 <= t['timeout_minutes'] <= 10000), 'timeout_minutes must be 1..10000')
    chain, path = {k: v.get('derived_from', []) for k, v in tasks.items()}, set()
    def climb(k):
        require(k not in path, 'derivation cycle')
        path.add(k)
        for up in chain.get(k, []):
            climb(up)
        path.discard(k)
    climb(t['id'])
    # A parent completes after children and a task after its completion prerequisites.
    # Include those edges to detect indirect deadlocks (child depends on its parent /
    # an ancestor waits for itself / two tasks wait for each other to complete).
    graph = {k: list(v['dependencies']) + list(v.get('completion_requires', [])) + [x['id'] for x in children(tasks, k)] for k, v in tasks.items()}
    visiting, visited = set(), set()
    def visit(k):
        require(k not in visiting, 'dependency/containment cycle')
        if k in visited:
            return
        visiting.add(k)
        for d in graph[k]:
            visit(d)
        visiting.remove(k)
        visited.add(k)
    for k in graph:
        visit(k)


def basis(t, tasks):
    # A review is bound to work, direct dependencies and all descendant work.
    def desc(k):
        return [(x['id'], x['work_revision'], x['state'], x['evidence'], desc(x['id'])) for x in children(tasks, k)]
    data = {k: t[k] for k in ['work_revision', 'inputs', 'outputs', 'criteria', 'evidence', 'human_required']}
    if t.get('artifact_digests'):
        data['artifact_digests'] = t['artifact_digests']
    data['dependencies'] = [(d, t.get('_scope_dependency_revisions',{}).get(d,tasks[d]['work_revision']), tasks[d]['state']) for d in t['dependencies']]
    data['children'] = desc(t['id'])
    if t.get('completion_requires'):
        # Bound to the prerequisite's work version: accepted unchanged keeps this check valid,
        # rework invalidates it. Omitted when empty so existing verification stays valid.
        data['completion_requires'] = [(d, tasks[d]['work_revision']) for d in t['completion_requires']]
    return hashlib.sha256(canon(data).encode()).hexdigest()


def reasons(t, tasks, cfg):
    result = projects.resource_issues(t, cfg)
    for dep in t['dependencies']:
        if not effective_done(tasks[dep], tasks):
            result.append('dependency not complete: ' + dep)
    if not t.get('executor') and t.get('kind') not in {'stage','coordination'}:
        result.append('actual executor not recorded')
    running = [x for x in tasks.values() if x['state'] == 'running' and x['id'] != t['id']]
    if sum(x['slots'] for x in running) + t['slots'] > cfg['max_slots']:
        result.append('concurrency capacity exhausted')
    for x in running:
        overlap = projects.exclusive(x, cfg) & projects.exclusive(t, cfg)
        if overlap:
            result.append('exclusive resources occupied by ' + x['id'] + ': ' + ','.join(sorted(overlap)))
    return result


def event_page(db, after, limit):
    return db.fetch_all('tasks.event_page', after, limit)


def brief(row):
    """One event as what happened: the operation, who, the state change and the new reason; not the whole records."""
    before = json.loads(row['before_data']) if row['before_data'] else {}
    after = json.loads(row['after_data']) if row['after_data'] else {}
    out = {'seq': row['seq'], 'op': json.loads(row['command']).get('op'), 'task_id': row['task_id'], 'actor': row['actor'], 'at': row['recorded_at']}
    if after.get('state') != before.get('state'):
        out['state'] = [before.get('state'), after.get('state')]
    if after.get('reason') and after.get('reason') != before.get('reason'):
        out['reason'] = after['reason']
    return out


def current_gates(root, db, tasks, *, gate_ids=None):
    for tid, t in tasks.items():
        if gate_ids is not None and tid not in gate_ids:continue
        t['_current_gate'] = t.get('_current_gate', False) or bool(integrity.blockers(api(), root, db, tasks, tid, closing=True) + team.blockers(api(), root, db, tasks, tid, closing=True))


def snapshot(db):
    with command_evidence.task_read():
        return _snapshot(db)


def observed_snapshot(db, tasks):
    """For a read-only query that has just built this task map. Copied, since gates are marked on it below."""
    with command_evidence.task_read():
        return _snapshot(db, copy.deepcopy(tasks))


def _snapshot(db, tasks=None):
    db = integrity._ledger.as_session(db)
    cfg, tasks = config(db), task_map(db) if tasks is None else tasks
    seq = db.scalar('tasks.revision')
    root = (db.ledger_path() or Path()).parent.parent.parent
    gates = {tid: integrity.blockers(api(), root, db, tasks, tid) + team.blockers(api(), root, db, tasks, tid) + admission.production_issues(api(), root, db, tasks[tid], tasks) for tid in tasks}
    current_gates(root, db, tasks)
    gaps = integrity.records(db, 'gap')
    held = {tid: [x for x in [gap_issue(t, gaps, 'running')] if x] for tid, t in tasks.items()}  # an expertise gap that stops the start
    queued = projects.reservations(api(), tasks, cfg, gates, held)
    return {'schema': SCHEMA, 'config': cfg, 'revision': seq, 'observed_at': now(),
            'integrity': {k: integrity.records(db,k) for k in ['instance','scope','change','pause','appointment','participation_rule','participation_obligation','instance_config','conflict','notice',
                                                               'launch','inbox','project_pause','pm_session','runtime_owner']},
            'gaps': {gid: gap_view(g, tasks) for gid, g in gaps.items()},
            'top_level': counts(children(tasks, None), tasks),
            'tasks': [t.projection(state_label=views.adoption_label(t) or STATE_NAMES[t['state']], dispatcher=t['manager'], child_counts=counts(children(tasks, t['id']), tasks),
                           needs_recheck=t['state'] == 'done' and not effective_done(t,tasks),
                           ready=t['state'] == 'planned' and not reasons(t, tasks, cfg) and not gates[t['id']] and not held[t['id']] and not queued.get(t['id']),
                           integrity_issues=gates[t['id']],
                           readiness_issues=reasons(t, tasks, cfg)+[x['code'] for x in gates[t['id']]]+held[t['id']]+queued.get(t['id'],[]),
                           completion_pending=[d for d in t.get('completion_requires', []) if not effective_done(tasks[d], tasks)],
                           review_current=bool(t.get('review') and t['review']['basis'] == basis(t, tasks)))
                      for t in tasks.values()]}


def record(root, db, cmd):
    """Conflict rulings and notices: recorded facts; tasks keep their state (rework stays with the manager)."""
    cfg, tasks, people, actor, op = config(db), task_map(db), roster(root), cmd['actor'], cmd['op']
    rid = cmd.get('id')
    require(nonempty(rid) and re.fullmatch(SAFE_ID, rid) and rid not in integrity.records(db, op), 'new simple ' + op + ' id required')
    if op == 'notice':
        require(actor in {cfg['pm_actor'], cfg.get('frontdesk_actor')} - {None}, 'PM or front desk records notices')
        who = cmd.get('people', [])
        require(cmd.get('kind') in NOTICES and nonempty(cmd.get('ref')) and nonempty(cmd.get('summary')), 'notice needs kind (F1_output/Q0/Q1/Q2), ref and summary')
        require(strings(who) and (who or cmd['kind'] in {'Q0', 'Q2'}), 'F1 and Q1 notices name the people to inform')
        require(not people or set(who) <= set(people['people']), 'unknown person ids (not in people.json): ' + ','.join(sorted(set(who) - set((people or {}).get('people', {})))))
        value = dict(id=rid, kind=cmd['kind'], ref=cmd['ref'], summary=cmd['summary'], people=who)
    else:
        ids, parties, gone, level = cmd.get('task_ids'), cmd.get('parties'), cmd.get('overturned', []), cmd.get('level')
        require(strings(ids) and ids and all(t in tasks for t in ids), 'conflict names registered tasks')
        require(strings(parties) and parties and all(nonempty(cmd.get(k)) for k in ['issue', 'basis', 'resolution', 'decided_by']), 'parties, issue, basis, resolution and decided_by required')
        require(level in CONFLICT_LEVELS and strings(gone) and set(gone) <= set(ids), 'level tool/master/owner/pm/human; overturned tasks are among the conflict tasks')
        instances = integrity.records(db, 'instance')
        involved = {instances.get(i, {}).get('profession') for t in ids for i in (tasks[t]['owner'], tasks[t].get('executor'))} - {None}
        me = instances.get(actor, {})
        fits = {'tool': actor in set(parties) | {cfg['pm_actor']},
                'master': bool(me.get('master') and me.get('active') and me.get('profession') in involved),
                'owner': actor in {tasks[t]['owner'] for t in ids}, 'pm': actor == cfg['pm_actor'],
                'human': actor in {cfg['pm_actor'], cfg.get('frontdesk_actor')} - {None}}[level]
        require(fits, 'the recording actor does not fit decision level ' + level)
        if level == 'human':
            require(nonempty(cmd.get('quote')) and cmd['decided_by'] == cmd.get('person'), 'a human ruling records the person as decided_by and the exact quote')
            authorized(cmd['person'], ids, tasks, people)
        elif level != 'tool':
            require(cmd['decided_by'] == actor, 'decided_by is the recording decider; no majority of instances')
        value = {k: cmd[k] for k in ['task_ids', 'parties', 'issue', 'basis', 'resolution', 'decided_by', 'level'] + [k for k in ['person', 'quote'] if k in cmd]}
        value.update(id=rid, overturned=gone)
    value.update(recorded_by=actor, at=now(), revision=1)
    integrity.save(api(), db, op, value)
    return {'record': value}


def may_decide(person, tids, tasks, people):
    """Whether the person may decide for every listed task (with none listed: for the project)."""
    try:
        for tid in tids or [None]:
            authorized(person, [tid], tasks, people)
        return True
    except TaskError:
        return False


def gap_label(g):
    return '非' + g['domain'] + '专家产出，未经具备资质的人审定'


def gap_of(t, gaps):
    return gaps.get(t['gap']) if isinstance(t.get('gap'), str) else None


def gap_view(g, tasks):
    return dict(g, task_ids=sorted(tid for tid, t in tasks.items() if t.get('gap') == g['id']))


def gap_items(t, gaps):
    """t's awaiting items with the human to-do of its gap in place (tasks not closed); to-dos of other or resolved gaps removed."""
    g, items = gap_of(t, gaps), t.get('awaiting', [])
    want = None
    if g and g['status'] == 'human' and t['state'] not in TERMINAL:
        want = {'person': g['decision']['person'], 'action': 'execute', 'ref': g['id'],
                'item': '需要具备' + g['qualification'] + '的人处理：' + g['why'] + '（缺口 ' + g['id'] + '）'}
    if not isinstance(items, list):
        return items
    keep = [a for a in items if a == want or not (isinstance(a, dict) and isinstance(a.get('ref'), str) and a['ref'] in gaps
                                                  and str(a.get('item')).endswith('（缺口 ' + a['ref'] + '）'))]
    return keep + ([want] if want and want not in keep else [])


def gap_issue(t, gaps, state):
    """Why a task linked to an expertise gap may not move to state, or None."""
    g = gap_of(t, gaps)
    if not g or state not in {'running', 'waiting_review', 'done'}:
        return None
    tail = '（缺口 ' + g['id'] + '）'
    if g['status'] == 'open':
        return '缺 ' + g['domain'] + ' 专家，等人选择' + tail
    if g['status'] == 'expert':
        return '等 ' + g['decision']['expert'] + ' 的结论' + tail
    if g['status'] == 'human':
        return '人工待办：需要具备' + g['qualification'] + '的人处理：' + g['why'] + tail
    if g['status'] == 'self' and state != 'running' and not any(gap_label(g) in e for e in t['evidence']):
        return '交出与完成时，成果证据须有一条标明「' + gap_label(g) + '」' + tail
    return None


def gap_link(db, before, after, cmd, tasks, people):
    """A task's link to a gap (create, update) and its gap's human to-do (every task write)."""
    gaps = integrity.records(db, 'gap')
    if 'gap' in after and after['gap'] is None:
        after.pop('gap')  # stored only on tasks that have one
    old, new = (before or {}).get('gap'), after.get('gap')
    if new != old and isinstance(new, str) and re.fullmatch(r'G-\d{3,}', new):  # other values fail validation
        g = gaps.get(new)
        require(g is not None, 'unknown gap: ' + new)
        require(g['status'] != 'closed', 'gap ' + new + ' is closed; register new work with gap_open, which follows its standing choice')
        require(not g['decision'] or may_decide(g['decision']['person'], [after['id']], tasks, people),
                'gap ' + new + ' was decided by a person without authority for ' + after['id'] + '; open a gap for it with gap_open')
    if new != old and old in gaps and gaps[old]['status'] != 'closed':
        require(nonempty(cmd.get('quote')), 'leaving gap ' + old + ' before it is closed needs the deciding person and exact quote')
        authorized(cmd.get('person'), [after['id']], tasks, people)
    items = gap_items(after, gaps)
    if items != after.get('awaiting', []):
        after['awaiting'] = items


def gap_op(root, db, cmd):
    """Open, decide and close expertise gaps. Linked tasks change only in coordination facts: gap and awaiting."""
    db = integrity._ledger.as_session(db)
    cfg, tasks, people, actor, op = config(db), task_map(db), roster(root), cmd['actor'], cmd['op']
    gaps, desks, rule, touched = integrity.records(db, 'gap'), {cfg['pm_actor'], cfg.get('frontdesk_actor')} - {None}, None, []

    def handles(ids):
        return actor in desks or (bool(ids) and all(actor in {tasks[t]['owner'], tasks[t]['manager']} for t in ids))

    def put(tid, gid=None):
        before = {k: v for k, v in tasks[tid].items() if not k.startswith('_')}
        after = json.loads(canon(before))
        if gid:
            after['gap'] = gid
        items = gap_items(after, gaps)
        if items != after.get('awaiting', []):
            after['awaiting'] = items
        if after != before:
            after.update(revision=before['revision'] + 1, updated_at=now())
            tasks[tid] = after
            validation(after, tasks)
            check_people(after, people)
            db.apply('tasks.save_task', tid, canon(after))
            touched.append((tid, before, after))

    if op == 'gap_open':
        ids = cmd.get('task_ids', [])
        require(strings(ids) and len(ids) == len(set(ids)) and all(t in tasks for t in ids), 'task_ids must list registered tasks once each')
        require(handles(ids), 'PM, front desk, or the owner or manager of every listed task opens a gap')
        require(all(nonempty(cmd.get(k)) for k in ['domain', 'why', 'qualification']) and cmd.get('kind') in GAP_KINDS and team.risk(cmd.get('risk')) is not None,
                'gap needs domain, kind (not_in_kit/not_set_up), why, qualification and risk (F0–F5)')
        domain, regs = cmd['domain'].strip(), team.registries(api(), root)
        profession = domain if domain in regs else next((p for p, r in regs.items() if r['name'] == domain), None)
        if cmd['kind'] == 'not_in_kit':
            require(profession is None, domain + ' is a profession of this kit; open it as not_set_up')
        else:
            require(profession is not None, 'not_set_up names a profession of this kit by registry id or name')
            absent = team.experts.not_installed(api(), root, profession)  # only an imported expert can then do the work

            def usable(e):
                return not absent or not team.experts.is_builtin(e.get('expert'))
            live = sorted(i['id'] for i in integrity.records(db, 'instance').values() if i.get('profession') == profession and i.get('active') and usable(i))
            require(not live, profession + ' is set up (' + ','.join(live) + '); dispatch the work to it instead of opening a gap')
            conf = team.configuration(api(), root, db)
            configured = [e['id'] for e in (conf or {}).get('entries', []) if e['profession'] == profession and e['count'] > 0 and usable(e)]
            require(not configured, profession + ' is in the confirmed instance configuration (' + ','.join(configured) + '); derive an instance when its work is ready instead of opening a gap')
            domain = regs[profession]['name']
        # The person's latest standing choice for this domain, among those they may make for these tasks.
        prior = [g for g in gaps.values() if g['domain'] == domain and (g['decision'] or {}).get('standing') and may_decide(g['decision']['person'], ids, tasks, people)]
        rule = max(prior, key=lambda g: (g['decision']['at'], g['id']), default=None)
        if rule and rule['decision']['choice'] == 'self' and team.risk(cmd['risk']) < team.risk(rule['risk']):
            rule = None  # the risk the person accepted was lower; ask again
        if rule and rule['decision']['choice'] == 'self':
            gid = rule['id']
        else:
            gid = 'G-' + str(1 + max([int(k[2:]) for k in gaps if re.fullmatch(r'G-\d{3,}', k)] or [0])).zfill(3)
        for tid in ids:
            held = gap_of(tasks[tid], gaps)
            require(tasks[tid]['state'] not in TERMINAL, tid + ' is closed; reopen it or register the follow-up work first')
            require(not held or held['id'] == gid or held['status'] == 'closed', tid + ' already waits on gap ' + str(tasks[tid].get('gap')) + '; split the work by missing profession')
        if gid not in gaps:
            value = dict(id=gid, domain=domain, kind=cmd['kind'], why=cmd['why'], qualification=cmd['qualification'], risk=cmd['risk'],
                         opened_by=actor, opened_at=now(), status='open', decision=None, result=None, revision=1, updated_at=now())
            if profession:
                value['profession'] = profession
            if rule:  # expert or human: this work gets its own handover and result under the standing choice
                value.update(status=rule['decision']['choice'], decision=dict(rule['decision'], standing_from=rule['id']))
            integrity.save(api(), db, 'gap', value)
            gaps[gid] = value
        for tid in ids:
            put(tid, gid)
    else:
        g = gaps.get(cmd.get('gap'))
        require(g is not None, 'unknown gap')
        require(cmd.get('expected_revision') == g['revision'], 'stale gap revision; reload status')
        gid, linked = g['id'], sorted(tid for tid, t in tasks.items() if t.get('gap') == g['id'])
        if op == 'gap_decide':
            require(actor in desks, "PM or front desk records the person's choice")
            require(g['status'] != 'closed', 'gap ' + gid + ' is closed; a new need is opened as a new gap')
            choice, standing = cmd.get('choice'), cmd.get('standing', True)
            require(choice in GAP_CHOICES and type(standing) is bool, 'choice must be expert, self or human; standing boolean')
            require(nonempty(cmd.get('quote')), "the person's exact quote is required")
            require(nonempty(cmd.get('expert')) if choice == 'expert' else cmd.get('expert') is None,
                    'expert names the designated expert agent or qualified person, for choice expert only')
            for tid in linked or [None]:
                authorized(cmd.get('person'), [tid], tasks, people)
            decision = dict(choice=choice, person=cmd['person'], quote=cmd['quote'], standing=standing, at=now())
            if choice == 'expert':
                decision['expert'] = cmd['expert']
            value = dict(g, status=choice, decision=decision)
        else:
            require(g['status'] in {'expert', 'human'}, 'only a gap given to an expert or a person closes, with their result')
            require(actor in desks, 'only PM or front desk records ' + g['status'] + ' gap delivery; a producer cannot attest external authorship')
            require(handles(linked), 'PM, front desk, or the owner or manager of every linked task records the result')
            require(nonempty(cmd.get('source')) and strings(cmd.get('evidence')) and cmd['evidence'], 'source of the received result and evidence (non-empty list) required')
            value = dict(g, status='closed', result=dict(source=cmd['source'], evidence=cmd['evidence'], by=actor, at=now()))
        value.update(revision=g['revision'] + 1, updated_at=now())
        integrity.save(api(), db, 'gap', value)
        gaps[gid] = value
        for tid in linked:
            put(tid)
    result = {'record': gap_view(gaps[gid], tasks)}
    if rule:
        result.update(existing=rule['id'], choice=rule['decision']['choice'])
    return result, touched


class _Adoption:
    """Process-local scheduler intent. Only a refusal inside the closing checks is sticky."""
    closing = False


class _PlanTransaction:
    """Only the already-authorized PM batch supplies this in-process transaction context."""
    def __init__(self, root, db, change_id, command):
        self.root=Path(root).resolve();self.db=db;self.change_id=change_id;self.command=canon(command)


_STOP_TRANSACTION = ContextVar('launch_stop_transaction', default=False)
_CONTROLLER = ContextVar('trusted_task_transport', default=False)


def controller_execute(project, cmd, _db=None, _applying=None, *, authenticated_actor=None):
    """Host-only Python entry. Never expose this function or the writable DB to workers.
    This context is process-local, cannot be supplied as a JSON command field.
    OS isolation, not Python visibility, protects a controller running under the same UID.
    """
    stop = cmd.get('op') in {'launch_timeout_requested', 'launch_lost', 'launch_exit'}
    stop_token = _STOP_TRANSACTION.set(stop or _STOP_TRANSACTION.get())
    token = _CONTROLLER.set(authenticated_actor or True)
    try:
        return execute(project, cmd, _db=_db, _applying=_applying)
    finally:
        _CONTROLLER.reset(token)
        _STOP_TRANSACTION.reset(stop_token)


def managed_project(root, db):
    return any(local(root, path).exists() for path in ('management/runtime/platform.json',
               'management/runtime/platform-access.json')) or bool(integrity.records(db, 'runtime_owner').get('project'))


def supplement_task(root, db, cmd, context):
    # 终态历史保持原样。前台只登记本次展示、答复和复核引用。
    require(not managed_project(root, db) or _CONTROLLER.get(), 'platform writes require trusted transport')
    cfg = config(db)
    require(cmd.get('actor') in {cfg['pm_actor'], cfg.get('frontdesk_actor')} - {None}
            and nonempty(cmd.get('event_id')), '补件须由前台或 PM 登记')
    ev = command_evidence
    key = context['attention_id']
    if cmd['op'] == 'human_attention':
        if 'response' not in cmd:
            ev.check_display(root, context)
        else:
            shown = ev.verified_display(root, context)
            response = cmd['response']
            message = ev.response_message(root, response, cmd.get('response_id'))
            answer = dict(ev.ref(root, response), response_id=cmd.get('response_id'), message_sha256=ev.digest(message))
            ev.check_answer(root, context, dict(format='matrix-review-binding/1', purpose=context['purpose'],
                request_id=key, display=shown, response=answer, person=context['authority'], scope=context['scope'],
                quote=message, outcome='approved'))
        return direction.attention(api(), root, db, cfg, cmd, supplement=context)
    tasks = task_map(db)
    authorized(context['authority'], [context['task_id']], tasks, roster(root))
    value = direction.bind_attention(api(), root, db, key, person=context['authority'], quote=cmd['quote'],
        scope=context['scope'], expected=dict(purpose=context['purpose'], task_id=context['task_id'], supplement=context))
    return dict(review_receipt=value)


def upgrade_replay():
    spec = importlib.util.spec_from_file_location('recheck', Path(__file__).with_name('upgrade_replay.py'))
    replay = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(replay)
    return replay


def preserve_reviewed_use(maintenance, before, after):
    # 仅比较当前可用的任务引用。旧式整行摘要也已在读取时重放到同一用途版本。
    sources = {item['source'] for item in maintenance['impact']['items']
               if item['task'] == before['id'] and item['id'] in maintenance.get('references', {})
               and not item.get('stage') and item['source'] in ('input', 'tasks', 'delivery', 'release')}
    if sources:
        version = upgrade_replay().task_version
        for source in sources:
            require(canon(version(before, source)) == canon(version(after, source)),
                    '此次变更会使已复核的补件用途失效，未保存。新版本须另行接入和审阅')


def finish_supplement(root, item, context, cmd, result, request=None):
    ev = command_evidence
    if cmd['op'] == 'human_attention':
        action = 'answer' if 'response' in cmd else 'display'
        value = result['attention']['response_bundle' if action == 'answer' else 'display_bundle']
    elif cmd['op'] == 'upgrade_evidence':
        action, value = 'display', result
    else:
        action = 'review'
        value = result['review_receipt'] if cmd['op'] == 'human_review' else result
    proof = dict(file=value['path'], sha256=value['sha256'], generation=context['transaction'],
                 tool='upgrade_supplement', item=item['id'], action=action, records=[])
    if cmd['op'].startswith('human_'):
        keys = [('human_attention', context['attention_id'])]
        if request:
            keys.extend([('api_request', request['request_id']), ('api_event', request['event_id'])])
        with session(root, readonly=True) as db:
            for kind, key in keys:
                proof['records'].append([kind, key, ev.digest(integrity.records(db, kind)[key])])
    guard = admission.load_write_guard()
    def commit(row):
        prior = next((p for p in ev.supplement_proofs(root, context['transaction'])
                      if (p['item'], p['action']) == (row['item'], row['action'])), None)
        if prior is None:
            guard.append(root, row, guard.WRITES)
        else:
            require(prior == row, '补件重试与已登记实物不符')

    if action == 'review':
        ev.verified_review(root, context, value)
        # 已答未过关也要能改甲，不把孤立的答复包当作解禁依据。
        submitted = dict(proof, action='submitted')
        commit(submitted)
        upgrade_replay().recheck(root, item, value)
        proof['gate'] = ev.digest([item, submitted])
    commit(proof)


def execute(project, cmd, _db=None, _applying=None):
    if 'transaction' in cmd or cmd.get('op') in ('upgrade_evidence', 'upgrade_review'):
        root = Path(project).resolve()
        with command_evidence.supplement(root, cmd) as (item, context):
            if cmd['op'] == 'upgrade_review':
                result = command_evidence.supplement_review(root, context, cmd['binding'])
            elif cmd['op'] == 'upgrade_evidence':
                require(not command_evidence._ledger_store().open_store(root, 'tasks').exists(), '团队补件须经前台实际人审')
                require(set(cmd) == {'transaction', 'task_id', 'purpose', 'item', 'op', 'refs'}
                        and cmd['refs'] == [command_evidence.check_display(root, context)], '只能封存本项补件')
                result = command_evidence.seal_bundle(root, cmd['refs'], context, follow_refs=False)
            else:
                if _db is not None:
                    require(_CONTROLLER.get(), '补件须由前台办理')
                    return supplement_task(root, _db, cmd, context)
                _task_store(root, readonly=True)  # 核既有团队库，补件不能建库。
                with session(root) as db:
                    db.begin()
                    result = supplement_task(root, db, cmd, context)
                    db.commit()
            finish_supplement(root, item, context, cmd, result)
            return result
    with command_evidence.command_context():
        return _execute(project, cmd, _db=_db, _applying=_applying)


READ_OPS = {'status', 'events'} | integrity.READ_OPS | team.READ_OPS | views.READ_OPS | platform.READ_OPS | governance.READ_OPS | projects.READ_OPS | admission.READ_OPS | direction.READ_OPS


def _execute(project, cmd, _db=None, _applying=None):
    root = Path(project).resolve()
    require(root.is_dir(), 'project directory missing')
    if cmd.get('op') in projects.INCIDENT_WRITES:
        projects.safe_summary(api(), cmd)
    if cmd.get('op') not in READ_OPS:
        maintenance = command_evidence.task_maintenance(root)
        if maintenance and 'transaction' not in cmd:
            blocked = set(maintenance['impact']['affected_tasks'])
            task = cmd.get('task') or cmd.get('changes') or {}
            ids = [cmd.get('task_id'), cmd.get('id'), *(cmd.get('task_ids') or [])]
            if isinstance(task, dict):
                ids.extend([task.get('id'), *(task.get('dependencies') or []), *(task.get('completion_requires') or [])])
            if affected := blocked.intersection(ids):
                raise TaskError(command_evidence.restriction_reason(maintenance, affected))
    owns_db = _db is None
    applying_id = None
    automatic = isinstance(_applying, _Adoption)
    if automatic:
        require(_CONTROLLER.get() is True and not owns_db and _db.in_transaction()
                and cmd['op'] == 'transition' and cmd['state'] == 'done' and cmd['actor'] == '调度器',
                'invalid scheduler transition')
    elif _applying is not None:
        require(not owns_db and isinstance(_applying,_PlanTransaction) and _applying.db is _db
                and integrity._ledger.as_session(_db).in_transaction() and _applying.root == root and _applying.command == canon(cmd),
                'scope changes require the trusted internal PM plan transaction')
        applying_id = _applying.change_id
    reads = READ_OPS
    scope = session(root, readonly=cmd.get('op') in reads) if owns_db else nullcontext(integrity._ledger.as_session(_db))
    op = cmd.get('op')
    with scope as db, command_evidence.task_read() if op in reads else nullcontext():
        if command_evidence.active_batch(root) and platform.reserved_pm_command(cmd):
            raise platform.ReservedOperation('PM cannot impersonate a person or lifecycle controller')
        for field in ('id', 'task_id'):
            if cmd.get(field) is not None:
                require(isinstance(cmd[field], str), field + ' must be a string', field=field)
        if op == 'update':
            require(isinstance(cmd.get('changes'), dict) and cmd['changes'],
                    'changes must be a nonempty object', field='changes')
        if op in reads:
            if owns_db:
                db.begin(immediate=False)
            if op in direction.READ_OPS:
                result = direction.execute(api(), root, db, cmd)
            elif op in admission.READ_OPS:
                result = admission.execute(api(), root, db, cmd)
            elif op in projects.READ_OPS:
                result = projects.execute(api(), root, db, cmd)
            elif op in governance.READ_OPS:
                result = governance.execute(api(), root, db, cmd)
            elif op in views.READ_OPS:
                result = views.execute(api(), root, db, cmd)
            elif op in platform.READ_OPS:
                result = platform.execute(api(), root, db, cmd)
            elif op in team.READ_OPS:
                result = team.execute(api(), root, db, cmd)
            elif op in integrity.READ_OPS:
                result = integrity.execute(api(), root, db, cmd)
            elif op == 'status':
                result = snapshot(db)
            else:
                config(db)
                after = cmd.get('after', 0)
                limit = cmd.get('limit', 100)
                require(type(after) is int and after >= 0 and type(limit) is int and 1 <= limit <= 1000, 'invalid cursor/limit')
                if cmd.get('task_id'):
                    rows = db.fetch_all('tasks.task_page', after, cmd['task_id'], limit)
                else:
                    rows = event_page(db, after, limit)
                if cmd.get('full') is True:
                    if any(json.loads(row['command']).get('op') in projects.INCIDENT_WRITES for row in rows):
                        projects.require_incident_reader(api(), root, db, cmd)
                    result = {'events': [{k: json.loads(r[k]) if k in {'command', 'before_data', 'after_data', 'result'} and r[k] else r[k] for k in r.keys()} for r in rows]}
                else:
                    result = {'events': [brief(r) for r in rows], 'note': 'summaries; add "full": true for the recorded before and after'}
            if owns_db:
                db.commit()
            return result
        require(op in {'init', 'configure', 'create', 'update', 'transition', 'review', 'human_review', 'report', 'handoff', 'reassign', 'conflict', 'notice'} | GAP_OPS | integrity.WRITE_OPS | team.WRITE_OPS | platform.WRITE_OPS | governance.WRITE_OPS | projects.WRITE_OPS | admission.WRITE_OPS | direction.WRITE_OPS, 'unknown operation')
        managed = managed_project(root, db)
        require(not managed or _CONTROLLER.get(), 'platform writes require trusted transport; CLI actor is not authentication')
        require(nonempty(cmd.get('event_id')) and nonempty(cmd.get('actor')), 'event_id and actor required')
        if owns_db:
            db.begin()
        # A committed outbox may precede a newer writer after controller failure.
        # Finish its files under the same SQLite writer lock before applying newer state.
        if not command_evidence.active_batch(root) and not _STOP_TRANSACTION.get():
            flush_pending_files(root, db)
        old = db.fetch_one('tasks.replay', cmd['event_id'])
        if old:
            require(old['command'] == canon(cmd), 'event id reused with different content')
            if owns_db:
                db.commit()
            return json.loads(old['result'])
        before, after, overturned, touched = None, None, [], []
        if op == 'init':
            require(db.scalar('tasks.meta_count') == 0, 'already initialized')
            cfg = cmd['config']
            require(nonempty(cfg.get('project')) and nonempty(cfg.get('pm_actor')) and nonempty(cfg.get('authorization')), 'project/PM/authorization required')
            require(nonempty(cfg.get('frontdoor_id')), 'real frontdoor task id required (frontdoor_id)')
            require(type(cfg.get('max_slots')) is int and 1 <= cfg['max_slots'] <= 64, 'max_slots must be 1..64')
            require(cmd['actor'] == cfg['pm_actor'], 'init actor must be PM')
            admission.load_gate().tone.evidence.project_identity(root, True)
            db.apply('tasks.add_config', 'config', canon(cfg))
            result = {'initialized': True, 'schema': SCHEMA}
        elif op in direction.WRITE_OPS:
            result = direction.execute(api(), root, db, cmd)
        elif op in admission.WRITE_OPS:
            result = admission.execute(api(), root, db, cmd)
        elif op in projects.WRITE_OPS:
            result = projects.execute(api(), root, db, cmd)
        elif op in governance.WRITE_OPS:
            result = governance.execute(api(), root, db, cmd)
        elif op in team.WRITE_OPS:
            result = team.execute(api(), root, db, cmd)
        elif op in integrity.WRITE_OPS:
            result = integrity.execute(api(), root, db, cmd)
        elif op in platform.WRITE_OPS:
            result = platform.execute(api(), root, db, cmd)
        elif op == 'configure':
            # The front desk faces people; PM may let it record their real decisions.
            cfg = config(db)
            require(cmd['actor'] == cfg['pm_actor'], 'only PM configures the coordination entry')
            require({'frontdesk_actor', 'max_slots', 'limits'} & set(cmd), 'configure frontdesk_actor, max_slots or limits')
            if 'frontdesk_actor' in cmd:
                desk = cmd['frontdesk_actor']
                require(desk is None or (nonempty(desk) and desk != cfg['pm_actor']), 'frontdesk_actor must be a distinct actor or null')
                cfg['frontdesk_actor'] = desk
            if {'max_slots', 'limits'} & set(cmd):
                # How many run at once and the unattended limits are the person's decision.
                require(nonempty(cmd.get('quote')), 'max_slots and limits need the deciding person and exact quote')
                authorized(cmd.get('person'), [None], task_map(db), roster(root))
                if 'max_slots' in cmd:
                    require(type(cmd['max_slots']) is int and 1 <= cmd['max_slots'] <= 64, 'max_slots must be 1..64')
                    cfg['max_slots'] = cmd['max_slots']
                if 'limits' in cmd:
                    platform.check_limits(api(), cmd['limits'])
                    cfg['limits'] = dict(cfg.get('limits', {}), **cmd['limits'])
            db.apply('tasks.update_config', canon(cfg))
            result = {'configured': True, 'frontdesk_actor': cfg.get('frontdesk_actor'), 'max_slots': cfg['max_slots'], 'limits': platform.limits(cfg)}
        elif op in {'conflict', 'notice'}:
            result = record(root, db, cmd)
            overturned = result['record'].get('overturned', [])
        elif op in GAP_OPS:
            result, touched = gap_op(root, db, cmd)
        else:
            cfg, tasks = config(db), task_map(db)
            people = roster(root)
            actor = cmd['actor']
            if op == 'transition' and cmd.get('state') == 'done':
                require(automatic or (actor not in {'调度器', platform.SCHEDULER} and
                        not {'_applying', '_auto_adopt', 'auto_adopt', 'auto_adopted'} & cmd.keys()), '自动采用只允许调度器内部调用')
            if automatic:
                eligible, why = platform.auto_adopt(api(), root, db, tasks, cmd['task_id'])
                if not eligible:
                    return {'skipped': why}
                team.authorize(api(), root, db, dict(cmd, actor=tasks[cmd['task_id']]['manager']), tasks)
            else:
                team.authorize(api(), root, db, cmd, tasks)
            if op == 'create':
                data = dict(cmd['task'])
                tid = data['id']
                require(tid not in tasks, 'task already exists')
                parent = data.get('parent')
                if parent is None:
                    manager = cfg['pm_actor']
                else:
                    require(parent in tasks, 'parent missing')
                    require(tasks[parent]['state'] not in TERMINAL, 'closed parent; reopen explicitly first')
                    manager = team.child_manager(api(),root,db,actor,tasks[parent],tasks)
                if data.get('project_level'):
                    manager = actor if team.workflow_manager(api(), root, db, actor, parent, tasks) else cfg['pm_actor']
                require(actor == manager, 'only responsible manager may create this level')
                allowed = {'id','parent','title','owner','checker','goal','inputs','outputs','criteria','dependencies','completion_requires','resources','slots','executor','human_required','expanded','next_action','source',
                           'kind','stage','direction','people','derived_from','awaiting','project_level','role','artifact_digests',
                           'difficulty','risk','risk_reason','origin','gap','order','timeout_minutes','closure','review_for','first_increment','auto_adopt'} | governance.FIELDS | admission.FIELDS
                unknown = sorted(set(data) - allowed)
                if unknown:
                    require(False, 'unknown create fields: ' + ', '.join(unknown), field=unknown[0])
                after = dict(data, parent=parent, manager=manager, state='planned', revision=1,
                             work_revision=1, evidence=[], review=None, human_review=None,
                             created_at=now(), updated_at=now(), created_by=actor, last_report=None,
                             reason='registered before execution')
                for key, default in [('dependencies',[]),('completion_requires',[]),('resources',[]),('slots',1),('executor',None),('human_required',False),('expanded',False),('source',''),
                                     ('kind','work'),('stage',None),('direction',''),('people',{}),('derived_from',[]),('awaiting',[])]:
                    after.setdefault(key, default)
                projects.action_source(api(), db, after, tasks)
                if parent and admission.governed(api(),root,db,tasks[parent]):
                    inherited=tasks[parent]
                    if inherited.get('admitted_inputs'):
                        after['admitted_inputs']=list(dict.fromkeys([*inherited['admitted_inputs'],*after.get('admitted_inputs',[])]))
                    if inherited.get('stage_transition'):after.setdefault('stage_transition',inherited['stage_transition'])
                    if inherited.get('intake_review_id'):
                        require(not after.get('intake_review_id') or after['intake_review_id']==inherited['intake_review_id'], 'managed intake review children preserve the exact routed input')
                        after['intake_review_id']=inherited['intake_review_id']
                    if inherited.get('practice_stage') and not after.get('review_for'):
                        require(not after.get('practice_stage') or after['practice_stage']==inherited['practice_stage'],
                                'managed children must preserve parent practice stage and approved scope')
                        after['practice_stage']=inherited['practice_stage']
                    after['inputs']=list(dict.fromkeys([*inherited.get('inputs',[]),*after.get('inputs',[])]))
                admission.task_boundary(api(),root,db,after,tasks,creator=actor,phase='planning')
                instance = integrity.records(db, 'instance').get(after['owner'])
                if instance:
                    require(not after.get('role') or after['role'] == instance['role'], 'instance role mismatch')
                    after['role'] = instance['role']
                    if instance.get('profession'):
                        after.setdefault('profession', instance['profession'])
                integrity.observe(api(), root, after)
                tasks[tid] = after
                gap_link(db, None, after, cmd, tasks, people)
                validation(after, tasks)
                check_people(after, people)
                problem = team.level_issue(api(), db, after) or team.master_issue(api(), db, cfg, after)
                require(not problem, problem)
                admission_issues = admission.production_issues(api(), root, db, after, tasks, phase='planning', creating=True)
                if admission_issues:
                    require(False, canon(admission_issues), field=admission_issues[0].get('field'))
            else:
                tid = cmd['task_id']
                require(tid in tasks, 'task missing')
                before = tasks[tid]
                require(cmd.get('expected_revision') == before['revision'], 'stale revision; reload task before editing (current revision ' + str(before['revision']) + ')')
                after = _ObservedTask(json.loads(canon(before)))
                after.authority = before.authority
                if op in {'update', 'transition', 'report'}:
                    # The dispatcher may also record coordination facts, such as which person the task now waits for.
                    coordinating = op == 'update' and actor == after['manager']
                    require(automatic or actor == after['owner'] or coordinating or (op == 'transition' and (actor == after['manager'] or platform.launch_bound(api(), db, cfg, cmd, before))),
                            'task state belongs to its owner')
                if op == 'update':
                    require(after['state'] not in TERMINAL, 'reopen before editing terminal task')
                    changes = cmd['changes']
                    allowed = {'next_action','evidence','executor','expanded','source','reason','title','goal','inputs','outputs','criteria','dependencies','completion_requires','resources','slots','human_required','checker','artifact_digests',
                               'difficulty','risk','risk_reason','auto_adopt'} | COORDINATION | governance.FIELDS | admission.FIELDS
                    require(set(changes) <= allowed, 'immutable/unknown field')
                    require(nonempty(cmd.get('reason')), 'change reason required')
                    professional = bool(admission.task_professions(api(),root,db,after))
                    governed = professional or any(after.get(key) for key in admission.FIELDS) or admission.coordination_only(api(),db,after)
                    semantic = set(changes) & SEMANTIC_FIELDS
                    if set(changes) & MANAGER_COORDINATION:
                        require(actor == after['manager'] or applying_id, 'coordination changes belong to the responsible manager; send production_feedback')
                    if before['state'] == 'running' and 'checker' in changes:
                        require(False, 'stop current work before changing its checker')
                    if governed and semantic:
                        require(actor == after['manager'] or applying_id,
                                'production changes must return to the PM/authorized manager; record production_feedback')
                        require(before['state'] != 'running', 'stop admitted production before changing its task scope')
                    elif set(changes) & ({'goal','inputs','outputs','criteria','dependencies','completion_requires','human_required','checker','people','derived_from','difficulty','risk','risk_reason'} | governance.FIELDS):
                        require(actor == after['manager'] or applying_id, 'scope/interface change belongs to the responsible manager; record production_feedback')
                    if 'dependencies' in changes and actor == after['manager'] and before['state'] == 'running':
                        require(False, 'stop running work before changing scheduling dependencies')
                    old_risk, new_risk = team.risk(before.get('risk')), team.risk(changes.get('risk', before.get('risk')))
                    if old_risk is not None and old_risk <= 1 and (new_risk is None or new_risk > old_risk):
                        require(nonempty(cmd.get('quote')), 'lowering an F0/F1 risk needs the deciding person and exact quote')
                        authorized(cmd.get('person'), [tid], tasks, people)
                    if before['state'] == 'running' and changes.get('executor', before.get('executor')) != before.get('executor'):
                        require(False, 'stop admitted production: stop current executor before reassignment')
                    if governed and semantic:
                        candidate=dict(after,**changes)
                        pure_coordination = (admission.coordination_only(api(),db,before) and admission.coordination_only(api(),db,candidate)
                                             and not before.get('admitted_inputs') and not candidate.get('admitted_inputs'))
                        pure_planning = (actor == after['manager'] and admission.planning_only(api(),db,before)
                                         and admission.planning_only(api(),db,candidate)
                                         and not before.get('admitted_inputs') and not candidate.get('admitted_inputs')
                                         and not admission.coordination_only(api(),db,before)
                                         and not admission.coordination_only(api(),db,candidate))
                        if not pure_coordination and not pure_planning:admission.semantic_basis(api(),root,db,before,candidate,cmd,applying_id)
                        # Keep consumed bytes for retained inputs. At restart,
                        # source_entries resolves only new or changed sources.
                    after.update(changes)
                    if 'source' in changes:
                        projects.action_source(api(), db, after, tasks, before)
                    admission.task_boundary(api(),root,db,after,tasks,phase='planning' if actor == after['manager'] else 'entry')
                    integrity.observe(api(), root, after)
                    require(not before['human_required'] or after['human_required'] or nonempty(cmd.get('scope_authorization')), 'cannot silently remove human review')
                    if set(changes) & {'executor', 'difficulty'}:
                        problem = team.level_issue(api(), db, after)
                        require(not problem, problem)
                    if semantic or set(changes) & {'evidence','executor','checker'}:
                        after['work_revision'] += 1
                        after['review'] = after['human_review'] = None
                    after['reason'] = cmd['reason']
                elif op == 'transition':
                    state = cmd['state']
                    change_id = cmd.get('change_id') or applying_id
                    if state in RETIRED and not change_id:
                        linked = [c['id'] for c in integrity.records(db, 'change').values()
                                  if c['state'] not in {'closed', 'superseded'} and tid in c['affected_tasks']]
                        require(len(linked) <= 1, 'multiple changes affect this task; explicit change_id required')
                        change_id = linked[0] if linked else None
                    if state == 'cancelled' and change_id:
                        state = 'deprecated'
                    require(state in STATES and state != after['state'], 'invalid/no-op transition')
                    retirement = integrity.deprecation(api(), db, tid, change_id, applying_id) if state == 'deprecated' else None
                    require(retirement or nonempty(cmd.get('reason')), 'transition reason required')
                    if state == 'running':
                        require(not platform.paused(api(), db), 'project paused by a person; wait until they resume it')
                        projects.action_source(api(), db, after, tasks)
                        fit_issue = team.instance_fit_issue(api(), root, db, integrity.records(db, 'instance').get(after.get('executor') or after['owner']))
                        require(not fit_issue, fit_issue)
                        require(not reasons(after, tasks, cfg), '; '.join(reasons(after, tasks, cfg)))
                        reservations = next(t for t in snapshot(db)['tasks'] if t['id'] == tid)['readiness_issues']
                        require(not any(r.startswith('resource queued') for r in reservations), '; '.join(reservations))
                        require(nonempty(cmd.get('execution_receipt')), 'actual execution/start receipt required')
                    if before['state'] == 'running' and state != 'running':
                        integrity.check_stop(api(), db, tid)
                        require(nonempty(cmd.get('stop_evidence')), 'actual stop/yield evidence required before releasing resources')
                    check_usage(cmd.get('usage'))
                    if before['state'] == 'running' and state == 'waiting_review':
                        # Handing over to the dispatcher: the result and evidence paths go with it.
                        handed = cmd.get('evidence')
                        require(handed is None or (strings(handed) and handed), 'evidence must be a non-empty path list')
                        if handed:
                            admission.submission(api(), root, after, handed, db)
                        if handed and handed != after['evidence']:
                            after.update(evidence=handed, work_revision=after['work_revision'] + 1, review=None, human_review=None)
                        require(after['evidence'], 'hand over with the result and evidence paths (evidence)')
                        submitted = {}
                        for name in after['evidence']:
                            output = admission.within_output(name, after['outputs'])
                            if name in integrity.candidate_digests.get() or (local(root,name).is_file() and output):
                                digest = integrity.file_hash(api(), root, name)
                                if output:
                                    submitted[name] = digest
                        after['submitted_output_sha256'] = submitted
                        after['submitted_by'] = after.get('executor') or after['owner']
                    problem = gap_issue(after, integrity.records(db, 'gap'), state)
                    require(not problem, problem)
                    after.pop('blocked_by', None)
                    if state == 'blocked' and cmd.get('blocked_by') is not None:
                        ref = cmd['blocked_by']
                        require(isinstance(ref, dict) and set(ref) == {'task_id'} and ref['task_id'] in tasks and ref['task_id'] != tid, 'blocked_by must be {task_id} of another registered task')
                        after['blocked_by'] = ref
                    if state == 'running' and before.get('sent_back'):
                        # Same task, next version: earlier checks and decisions no longer apply.
                        after['rework'] = rework(cmd, before, before['sent_back'])
                        escalated = platform.check_escalation(api(), root, cfg, cmd, before, tasks, 'rework', after['rework']['count'])
                        if escalated:
                            after['rework']['escalation'] = escalated
                        after.pop('sent_back')
                        after.update(work_revision=after['work_revision'] + 1, review=None, human_review=None)
                    if before['state'] in TERMINAL and state != 'deprecated':
                        require(state in {'planned','blocked'} and actor == after['manager'], 'only manager may reopen closed task')
                        projects.action_source(api(), db, after, tasks)
                        # Reopen from ancestors downwards; cannot hide new work under done.
                        parent = after['parent']
                        while parent:
                            require(tasks[parent]['state'] not in TERMINAL, 'reopen closed ancestors first')
                            parent = tasks[parent]['parent']
                        if before['state'] == 'done':
                            # Work not yet used downstream is reworked in place; used work is replaced by a successor.
                            users = sorted(x['id'] for x in tasks.values() if tid in x['dependencies'] + x.get('completion_requires', []) and x['state'] in {'running', 'waiting_review', 'done'})
                            require(not users, 'output already used by ' + ','.join(users) + '; replace it through a successor in a change plan instead of reopening')
                            after['rework'] = rework(cmd, before, None)
                            escalated = platform.check_escalation(api(), root, cfg, cmd, before, tasks, 'rework', after['rework']['count'])
                            if escalated:
                                after['rework']['escalation'] = escalated
                        after['work_revision'] += 1
                        after['review'] = after['human_review'] = None
                        after.pop('deprecation', None)
                    if automatic:
                        _applying.closing = True
                    if state in TERMINAL:
                        require(automatic or actor == after['manager'], 'responsible manager closes task after owner reports')
                        require(all(x['state'] in TERMINAL for x in children(tasks, tid)), 'open children remain')
                    if state in {'waiting_review', 'done'}:
                        platform.task_accountability(api(), db, after)
                    if state == 'done':
                        require(after['evidence'], 'deliverable evidence missing')
                        require(all(effective_done(tasks[d],tasks) for d in after['dependencies']), 'dependencies not complete/current')
                        pending = [d for d in after.get('completion_requires', []) if not effective_done(tasks[d], tasks)]
                        require(not pending, 'completion prerequisites not complete/current: ' + ','.join(pending))
                        require(all(x['state'] in RETIRED or effective_done(x,tasks) for x in children(tasks,tid)), 'child verification stale')
                        b = basis(after, tasks)
                        require(after['review'] and after['review']['basis'] == b and after['review']['outcome'] == 'passed', 'current professional verification required')
                        if after['human_required']:
                            require(after['human_review'] and after['human_review']['basis'] == b and after['human_review']['outcome'] == 'approved', 'current explicit human review required')
                        problem = team.verification_issue(api(), root, db, after)
                        require(not problem, problem)
                    if before['state'] == 'done' and state != 'done':
                        # Downstream completed work is kept as historical fact;
                        # record stale dependency visibility rather than rewriting it.
                        after['reason'] = cmd.get('reason', '')
                    after['state'], after['reason'] = state, cmd.get('reason', '')
                    if retirement:
                        after['deprecation'] = retirement
                        after['reason'] = retirement['remark']
                elif op == 'review':
                    run_accountability = platform.task_accountability(api(), db, after, cmd.get('run'))
                    require(after['state'] not in TERMINAL, 'reopen closed task before new verification')
                    require(actor == after['checker'], 'designated checker only')
                    if any(team.within(tid, a['root_tasks'], tasks) for a in integrity.records(db, 'appointment').values()):
                        require(actor not in {after['owner'], after.get('executor')}, 'team delivery requires an independent checker')
                    require(cmd.get('outcome') in {'passed','failed'}, 'invalid verification outcome')
                    require(strings(cmd.get('evidence')) and cmd['evidence'], 'verification evidence required')
                    require(all(not Path(name).is_absolute() and '..' not in Path(name).parts for name in cmd['evidence']),
                            'verification evidence must use project-relative paths; save external evidence inside the project before review')
                    require(cmd.get('criteria_checked') == after['criteria'], 'must explicitly check all listed criteria')
                    require(after['evidence'], 'work evidence required before review')
                    require(cmd['outcome'] == 'passed' or cmd.get('cause') in REWORK, 'a failed check records its cause: execution, requirement_clarification, basis_changed or other')
                    admission_review = None
                    if platform.admission_author(db, after, integrity.records(db, 'launch')):
                        active_reviews = [run for run in platform.active(api(), db) if run.get('purpose') == 'check'
                                          and run.get('instance') == actor and tid in run.get('task_ids', [])]
                        require(len(active_reviews) == 1, 'admission review requires the actual assigned independent check run')
                        review_workspace = local(root, 'management/instances/' + actor + '/workspace/public')
                        require(all(local(root, name).is_relative_to(review_workspace) and local(root, name).is_file()
                                    for name in cmd['evidence']), 'admission review evidence must be actual checker public files')
                        baseline=active_reviews[0].get('review_baseline',{})
                        require('review_baseline' in active_reviews[0], 'admission check run needs a trusted public baseline')
                        require(all(baseline.get(name)!=integrity.file_hash(api(),root,name) for name in cmd['evidence']),
                                'admission review must submit new or changed evidence from this check run')
                        admission_review = dict(run_id=active_reviews[0]['id'],
                            artifact_sha256={name:integrity.file_hash(api(), root, name) for name in cmd['evidence']})
                    after['review'] = {'basis':basis(after,tasks),'checker':actor,'outcome':cmd['outcome'],'evidence':cmd['evidence'],'at':now(),
                                       'independence':team.independence(api(), root, db, after, actor),
                                       'artifact_sha256':{name:integrity.file_hash(api(),root,name) for name in cmd['evidence']
                                                          if name in integrity.candidate_digests.get() or local(root,name).is_file()},
                                       'output_sha256':{name:integrity.file_hash(api(),root,name) for name in after['evidence']
                                            if local(root,name).is_file() and admission.within_output(name,after['outputs'])}}
                    if 'note' in cmd:
                        require(nonempty(cmd['note']), 'review note must be text')
                        after['review']['note'] = cmd['note']
                    after['review'].update(run_accountability)
                    if cmd.get('run'): after['review']['run_id'] = cmd['run']
                    if admission_review:after['review'].update(admission_review)
                    after.pop('sent_back', None)
                    if cmd['outcome'] == 'failed':
                        # Sent back: the next start of this task is its rework, with this cause.
                        after['review']['cause'] = cmd['cause']
                        after['sent_back'] = {'cause': cmd['cause'], 'checker': actor, 'producer': after.get('executor') or after['owner'], 'at': now()}
                elif op == 'human_review':
                    require(after['state'] not in TERMINAL, 'reopen closed task before new human decision')
                    require(actor in {cfg['pm_actor'], cfg.get('frontdesk_actor')} - {None}, 'unified frontdoor records human decisions')
                    require(cmd.get('outcome') in {'approved','changes_requested','deferred'}, 'invalid human decision')
                    require(all(nonempty(cmd.get(k)) for k in ['presented_ref','source','quote'])
                            and (nonempty(cmd.get('scope')) or strings(cmd.get('scope')) and bool(cmd.get('scope'))),
                            'actual presentation, reply source, exact quote and scope required')
                    person = cmd.get('person')
                    require(not cfg.get('collaboration') or after.get('profession'), 'record task profession before routing human review')
                    if people:
                        require(nonempty(person) and person in people['people'], 'team project: record which listed person decided')
                        ranks = deciders(tid, tasks, people)
                        require(person in ranks, 'person has no decision authority for this task or its upstream')
                        prev = before.get('human_review')
                        if prev and prev.get('person') in ranks and prev['basis'] == basis(after, tasks) and prev['outcome'] != cmd['outcome']:
                            require(ranks[prev['person']] <= ranks[person], 'upstream decision stands; record this view as feedback for the upstream decider')
                    elif person is not None:
                        require(nonempty(person) and (not people or person in people['people']), 'unknown deciding person')
                    if cmd['outcome'] == 'approved' and (after.get('practice_stage') or {}).get('current') == 'R-1':
                        try:
                            admission.load_gate().confirm_report(cmd['quote'])
                        except ValueError as error:
                            raise TaskError(str(error)) from error
                    review_receipt = direction.record_confirmation(api(), root, db, after, cmd)
                    after['human_review'] = {k:cmd[k] for k in ['outcome','presented_ref','source','quote','scope']}
                    if person is not None:
                        after['human_review']['person'] = person
                    after['human_review'].update(basis=basis(after,tasks),at=now())
                    if review_receipt:after['human_review']['review_receipt'] = review_receipt
                    if maintenance:
                        use_task_review(root, after, db)
                elif op == 'report':
                    require(all(nonempty(cmd.get(k)) for k in ['summary','next_action','impact']), 'summary/next/impact required')
                    check_usage(cmd.get('usage'))
                    require(cmd.get('delivery') in {'prepared','sent','received'}, 'invalid delivery fact')
                    if cmd['delivery'] != 'prepared':
                        require(nonempty(cmd.get('receipt')), 'actual report delivery receipt required')
                    after['last_report'] = {k:cmd.get(k) for k in ['summary','next_action','impact','delivery','receipt','request_id']}
                    after['last_report'].update(at=now(), source_revision=before['revision'])
                elif op == 'handoff':
                    require(actor == after['manager'], 'manager transfers responsibility')
                    require(after['state'] != 'running', 'stop old executor before handoff')
                    require(all(nonempty(cmd.get(k)) for k in ['new_owner','acceptance_receipt','reason']), 'actual acceptance required')
                    require(not children(tasks, tid), 'transfer leaf responsibility only; resolve child managers explicitly')
                    after['owner'] = cmd['new_owner']
                    after['executor'] = None
                    problem = team.level_issue(api(), db, after) or team.master_issue(api(), db, cfg, after)
                    require(not problem, problem)
                elif op == 'reassign':
                    # Within the profession, by the dispatcher, with the reason; the new executor continues from progress.
                    require(actor == after['manager'], 'the dispatcher (task manager) reassigns')
                    require(after['state'] not in TERMINAL, 'closed task cannot be reassigned')
                    require(cmd.get('reason_kind') in {'failed_check', 'executor_unable', 'other'} and nonempty(cmd.get('note')), 'reason_kind (failed_check/executor_unable/other) and note required')
                    instances = integrity.records(db, 'instance')
                    target, previous = instances.get(cmd.get('to')), before.get('executor') or before['owner']
                    require(target and target.get('active', True) and cmd['to'] != previous, 'target must be another active registered instance')
                    known = instances.get(previous, {}).get('profession')
                    require(not known or not target.get('profession') or target['profession'] == known, 'reassign within the same profession')
                    if before['state'] == 'running':
                        integrity.check_stop(api(), db, tid)
                        require(nonempty(cmd.get('stop_evidence')), 'actual stop or progress evidence of the current executor required')
                        after['state'] = 'planned'
                    if before['owner'] == before.get('executor'):
                        require(not children(tasks, tid), 'transfer leaf responsibility only; resolve child managers explicitly')
                        after['owner'] = cmd['to']
                    after['executor'], after['reason'] = cmd['to'], cmd['note']
                    after['reassigned'] = before.get('reassigned', 0) + 1
                    escalated = platform.check_escalation(api(), root, cfg, cmd, before, tasks, 'reassign', after['reassigned'])
                    if escalated:
                        after['reassign_escalation'] = escalated
                    tasks[tid] = after
                    problem = team.level_issue(api(), db, after) or team.master_issue(api(), db, cfg, after)
                    require(not problem, problem)
                    busy = [x['other_task'] for x in integrity.blockers(api(), root, db, tasks, tid) if x['code'] == 'instance_or_write_busy']
                    require(not busy, 'target instance is busy with ' + ','.join(busy))
                after['revision'] += 1
                after['updated_at'] = now()
                tasks[tid] = after
                gap_link(db, before, after, cmd, tasks, people)
                admission.task_boundary(api(),root,db,after,tasks,phase='planning' if op == 'update' and actor == after['manager'] else 'entry')
                validation(after, tasks)
                check_people(after, people)
                if after['state'] == 'running':
                    require(not reasons(after,tasks,cfg), '; '.join(reasons(after,tasks,cfg)))
            marking = (op == 'create' and 'auto_adopt' in data) or (op == 'update' and 'auto_adopt' in changes)
            if marking:
                require(actor == after['manager'], '只有派发者可标自动采用')
                if after['auto_adopt'] is False:
                    after.pop('auto_adopt')
                    after.pop('auto_adopt_revision', None)
                else:
                    platform.check_auto_mark(api(), root, db, tasks, after)
                    after['auto_adopt_revision'] = after['work_revision']
            elif before and before.get('auto_adopt'):
                # Delivery and a freshly re-marked restart advance work_revision without changing scope.
                delivery = before['state'] == 'running' and after['state'] == 'waiting_review'
                restart = before.get('sent_back') and after['state'] == 'running'
                if (op == 'transition' and (delivery or restart)
                        and not before['human_review'] and before.get('auto_adopt_revision') == before['work_revision']):
                    after['auto_adopt_revision'] = after['work_revision']
                elif (after['work_revision'] != before['work_revision'] or op in {'handoff', 'reassign'}
                      or (op == 'review' and after.get('sent_back')) or (op == 'update' and 'stage' in changes)
                      or (op == 'transition' and before['state'] == 'waiting_review' and after['state'] != 'done')):
                    after.pop('auto_adopt', None)
                    after.pop('auto_adopt_revision', None)
            if automatic:
                after['auto_adopted'] = dict(checker=after['checker'], run_id=after['review']['run_id'], at=now())
            elif after['state'] != 'done':
                after.pop('auto_adopted', None)
            if op == 'update' and 'evidence' in cmd['changes']:
                admission.submission(api(), root, after, after['evidence'], db)
            if op == 'update' and set(cmd['changes']) & (admission.FIELDS | {'inputs','dependencies','completion_requires'}) and (
                    set(cmd['changes']) & {'admitted_inputs','stage_transition','intake_review_id'} or
                    after.get('admitted_inputs') or before.get('admitted_inputs') or after.get('intake_review_id') or
                    before.get('intake_review_id') or after.get('practice_stage') or before.get('practice_stage')):
                require(not before.get('admitted_inputs') or after.get('admitted_inputs'), 'cannot drop admitted production inputs')
                require(not before.get('practice_stage') or after.get('practice_stage'), 'cannot drop the production practice stage')
                require(before.get('intake_review_id') == after.get('intake_review_id'), 'review purpose is immutable')
                problems = admission.production_issues(api(), root, db, after, tasks, phase='planning')
                require(not problems, canon(problems))
            if op == 'transition' and after['state'] == 'done':
                current_outputs = {name: integrity.file_hash(api(), root, name) for name in after['evidence']
                    if local(root, name).is_file() and any(name == out or out.endswith('/') and name.startswith(out) for out in after['outputs'])}
                checked_outputs=dict(after['review'].get('output_sha256') or {})
                compared_outputs=dict(current_outputs)
                if tid in integrity.records(db,'direction_sample'):
                    # The one human review adds only the confirmation projection;
                    # confirm_milestone below verifies the reviewed content binding.
                    projection=admission.load_gate().tone.DEFAULT_PATH
                    checked_outputs.pop(projection,None);compared_outputs.pop(projection,None)
                require(compared_outputs == checked_outputs, 'delivered output changed after professional verification; submit and check the current bytes')
                after['handed_output_sha256'] = current_outputs
                if maintenance:
                    use_task_review(root, after, db)
                direction.confirm_milestone(api(), root, db, after)
            if op == 'transition' and after['state'] == 'done' and after.get('closure'):
                current_gates(root, db, tasks)
                closing = projects.closure_check(api(), cfg, tasks)
                require(closing['ready'], 'project closure gate: ' + '; '.join(closing['issues']))
            if op == 'transition' and after['state'] in {'waiting_review', 'done'}:
                platform.hand_late_writes(api(), db, tid)
            if op == 'transition' and after['state'] in {'running', 'done'}:
                problems = integrity.blockers(api(), root, db, tasks, tid, closing=after['state']=='done', applying=applying_id)
                problems += team.blockers(api(), root, db, tasks, tid, closing=after['state']=='done')
                problems += admission.production_issues(api(), root, db, after, tasks,
                                                        phase='complete' if after['state']=='done' else 'start')
                require(not problems, 'integrity gate: ' + canon(problems))
            if op == 'transition' and after['state'] == 'done':
                projects.complete_report(api(), root, db, after)
            if before and maintenance.get('references'):
                preserve_reviewed_use(maintenance, before, after)
            for key in list(after):
                if key.startswith('_'):
                    after.pop(key)
            db.apply('tasks.save_task', tid, canon(after))
            result = {'task': after}
        occurred = cmd.get('occurred_at', now())
        sequence = db.append_event('tasks.append_event',
            cmd['event_id'], canon(cmd), after['id'] if after else None, cmd['actor'], occurred, now(), canon(before) if before else None, canon(after) if after else None, canon(result))
        result['event_seq'] = sequence
        db.apply('tasks.update_result', canon(result), sequence)
        for tid in overturned:
            # One event per overturned task, so its timeline and the ledger show the ruling.
            note = {'op': 'overturned', 'conflict': result['record']['id'], 'task_id': tid, 'reason': result['record']['resolution']}
            db.append_event('tasks.append_event',
                cmd['event_id']+':overturned:'+tid, canon(note), tid, cmd['actor'], occurred, now(), None, None, canon({'conflict': note['conflict']}))
        for tid, old_task, new_task in touched:
            # One event per task a gap operation linked or whose human to-do it changed, so its timeline shows the gap.
            gap = result['record']
            note = {'op': op, 'gap': gap['id'], 'task_id': tid, 'reason': '缺口 ' + gap['id'] + '：' + GAP_STATES[gap['status']]}
            db.append_event('tasks.append_event',
                cmd['event_id']+':gap:'+tid, canon(note), tid, cmd['actor'], occurred, now(), canon(old_task), canon(new_task), canon({'gap': gap['id']}))
        if owns_db:
            db.commit()
        return result


def atomic(path, text):
    path.parent.mkdir(parents=True,exist_ok=True)
    fd, name = tempfile.mkstemp(prefix='.pm-view-',dir=path.parent)
    try:
        with os.fdopen(fd,'w') as f:
            f.write(text)
        os.replace(name,path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def flush_pending_files(root, db):
    command_evidence.maintenance(root)
    db = integrity._ledger.as_session(db)
    for key, job in integrity.records(db, 'pm_pending_files').items():
        with command_evidence.project_lock(root):
            command_evidence.check_generation(root, job)
            bundles = {name: {} for name in job.get('bundles', [])}
            for name, mutable, encoded in job['files']:
                payload = base64.b64decode(encoded, validate=True)
                bundle = next((prefix for prefix in bundles if name.startswith(prefix + '/')), None)
                if bundle:
                    bundles[bundle][name[len(bundle)+1:]] = payload
                elif mutable:
                    atomic(local(root, name), payload.decode('utf-8'))
                else:
                    command_evidence.publish_immutable(root, name, payload)
            for name, files in bundles.items():
                command_evidence.publish_batch_bundle(root, name, files, job['refs'])
            for value, kind in job['refs']:
                command_evidence.register_project_ref(root, value, kind)
        db.apply('tasks.clear_pending', key)


def read_db(root, fn):
    with session(root, readonly=True) as db:
        db.begin(immediate=False)
        return fn(db)


def render(project):
    root = Path(project).resolve()
    with command_evidence.writing(root):
        return _render(root)


def _render(root):
    data = execute(root,{'op':'status'})
    continuation = execute(root, {'op': 'continue'})
    pages = read_db(root, lambda db: views.pages(api(), root, db))
    tasks = {t['id']:t for t in data['tasks']}
    people = roster(root)
    names = {pid: p['name'] for pid, p in (people or {}).get('people', {}).items()}
    if data['config'].get('collaboration'):
        for t in tasks.values():
            if t.get('profession'):
                routed = governance.route(api(), people, data['config'], t['profession'], t.get('decision_scope'),
                                          t.get('decision_kind', 'professional'), t['id'], t.get('risk'))
                t['people'] = dict(t.get('people', {}), decide=[routed['person']])
                t['awaiting'] = [dict(a, person=routed['person']) if a['action'] == 'decide' else a for a in t.get('awaiting', [])]
    def esc(s):
        return html.escape(str(s)).replace('|','\\|').replace('\n',' ')
    def link(ref):
        # Evidence remains a visible, explicit path; no arbitrary executable URLs.
        if re.match(r'^https?://',ref):
            return '['+esc(ref)+'](<'+ref.replace('>','%3E')+'>)'
        plain = ref.split('#',1)[0]
        candidate = root / plain
        if plain and not Path(plain).is_absolute() and '..' not in Path(plain).parts and candidate.is_file():
            return '['+esc(ref)+'](<'+ROOT_MARK+plain+('#'+ref.split('#',1)[1] if '#' in ref else '')+'>)'
        return esc(ref)
    def save(rel, text):
        # Links in a view are relative to the view file, so the project can move and the views can be shared.
        if rel in {'management/views/project.md', 'management/views/index.md', 'management/views/plan.md'}:
            health = '调度检查：' + esc(continuation['scheduler_health']['message'])
            if continuation.get('stage_line'):
                health = esc(continuation['stage_line']) + '\n\n' + health
            else:
                status = continuation['write_control']
                details = [status.get('reason')]
                if status['tier'] == '停工待核':
                    details.extend(status.get('gaps', []))
                    details.extend(status.get('files', []))
                detail = '；'.join(dict.fromkeys(filter(None, details)))
                reason = '（' + detail + '）' if detail else ''
                health += '\n真实状态：' + esc(status['tier'] + reason)
            text = health + '\n\n' + text
        if rel in {'management/views/project.md', 'management/views/index.md'} and data['config'].get('project_meta'):
            text += projects.markdown(api(), data['config'], tasks)
        atomic(local(root, rel), text.replace(ROOT_MARK, os.path.relpath(root, (root / rel).parent) + '/'))
    def who(pid):
        return esc(names.get(pid, pid))
    def state_of(t):
        if t.get('auto_adopted'):
            return esc(views.adoption_label(t)) + ('（待复核）' if t['needs_recheck'] else '')
        return '待复核（历史完成）' if t['needs_recheck'] else STATE_NAMES.get(t['state'], t['state'])
    def tlink(t, prefix='tasks/'):
        return f"[{t['id']} {esc(t['title'])}]({prefix}{t['id']}.md)"
    def top(t):
        while t['parent']:
            t = tasks[t['parent']]
        return t
    def rels(pid, t):
        return [r for r in RELATIONS if pid in t.get('people', {}).get(r, [])]
    def involvement(t):
        return '、'.join(f"{who(p)}（{RELATION_NAMES[r]}）" for r in RELATIONS for p in t.get('people', {}).get(r, [])) or '—'
    def done(t):
        return t['state'] == 'done' and not t['needs_recheck']
    def waiters(t):
        # Open tasks that cannot start until this one is done.
        return [x for x in tasks.values() if t['id'] in x['dependencies'] and x['state'] not in TERMINAL]
    def finishers(t):
        # Open tasks that may proceed but cannot complete until this one is done.
        return [x for x in tasks.values() if t['id'] in x.get('completion_requires', []) and x['state'] not in TERMINAL]
    awaiting = [(t, a) for t in tasks.values() if t['state'] not in TERMINAL for a in t.get('awaiting', [])]
    awaiting.sort(key=lambda ta: (-len(waiters(ta[0])) - len(finishers(ta[0])), ta[0]['id']))
    def awaiting_line(t, a, prefix='tasks/'):
        blocked = waiters(t)
        line = f"- {tlink(t, prefix)}：{who(a['person'])}（{RELATION_NAMES[a['action']]}）{esc(a['item'])}"
        if a.get('ref'):
            line += '；查看：' + link(a['ref'])
        finishing = finishers(t)
        line += '；阻塞：' + '、'.join(esc(x['title']) for x in blocked) if blocked else ''
        line += '；影响完成：' + '、'.join(esc(x['title']) for x in finishing) if finishing else ''
        return line + '\n'
    def choice_line(g):
        held = [tasks[x] for x in g['task_ids'] if tasks[x]['state'] not in TERMINAL]
        return (f"- 缺口 {g['id']}：缺 {esc(g['domain'])} 专家（需要：{esc(g['qualification'])}），等人选择：指定专家、由当前实例完成或列为人工待办"
                + ('；挡住：' + '、'.join(tlink(x) for x in held) if held else '') + '\n')
    # Expertise gaps still waiting for the person's choice come first among the items waiting for people.
    choosing = ''.join(choice_line(g) for g in sorted(data['gaps'].values(), key=lambda g: g['id']) if g['status'] == 'open')
    summary = data['top_level']
    notices = sorted(data['integrity']['notice'].values(), key=lambda n: (n['at'], n['id']))
    def notice_line(n):
        return f"- {esc(n['summary'])}（{NOTICES[n['kind']]}）；查看：{link(n['ref'])}" + ('；告知：' + '、'.join(who(p) for p in n['people']) if n['people'] else '') + '\n'
    urgent = ''.join(notice_line(n) for n in notices if n['kind'] == 'Q0')
    urgent = '## 立即（Q0）\n\n' + urgent + '\n' if urgent else ''
    head = f"# 项目任务总览\n\n只读派生视图。任务事实由 `management/runtime/tasks.sqlite3` 维护；专业内容仍在原源。\n\n项目：{esc(data['config']['project'])}。读取时间：{data['observed_at']}。事件修订：{data['revision']}。\n\n顶层完成 {summary['done']}/{summary['total']}，剩余 {summary['remaining']}；已弃用 {summary['deprecated']}，已取消 {summary['cancelled']}。仅统计已登记范围，未登记远期不计入。\n\n另见：[全程计划表](plan.md)｜[项目总入口](project.md)｜[群摘要](digest.md)｜[需求变更流水](changes.md)｜[交付集合](scopes.md)｜[人审点](human-points.md)｜[实例台账](ledger.md)\n\n"
    head += pages.pop('index-list')
    head += '\n待人核验（各项独立决定；不跨越前置审阅）：\n\n'
    for t in tasks.values():
        b_current = t.get('human_review') and t['human_review']['basis'] == basis(t,tasks) and t['human_review']['outcome']=='approved'
        if t['human_required'] and t['state'] == 'waiting_review' and not b_current:
            head+=f"- [{t['id']} {esc(t['title'])}](tasks/{t['id']}.md)\n"
    # One snapshot for state, paged read of immutable events up to its revision.
    events=[]
    cursor=0
    while True:
        batch = []
        for row in read_db(root, lambda db: event_page(db, cursor, 1000)):
            cmd = json.loads(row['command'])
            if cmd.get('op') in projects.INCIDENT_WRITES:
                cmd = {'op':cmd['op']}
            batch.append(dict(seq=row['seq'], task_id=row['task_id'], actor=row['actor'],
                              recorded_at=row['recorded_at'], command=cmd))
        events.extend(e for e in batch if e['seq']<=data['revision'])
        if not batch or batch[-1]['seq']>=data['revision']:
            break
        cursor=batch[-1]['seq']
    for t in tasks.values():
        c=t['child_counts']
        body=f"# {t['id']} {esc(t['title'])}\n\n[项目总览](../index.md) | [完整事件](../events.md)\n\n只读；快照修订 {data['revision']}，任务修订 {t['revision']}，源更新时间 {t['updated_at']}。\n\n"
        for label,key in [('责任','owner'),('执行实例','executor'),('检验责任','checker'),('状态','state'),('目标','goal'),('下一步','next_action'),('原因','reason')]:
            body+=f"- {label}：{state_of(t) if key == 'state' else esc(t.get(key))}\n"
        if t.get('deprecation'):
            body+='- 变更编号：'+esc(t['deprecation']['change_no'])+'（[需求变更流水](../changes.md)）\n'
            body+='- 备注：'+esc(t['deprecation']['remark'])+'\n'
        if t.get('source'):
            body+='- 专业有效源：'+link(t['source'])+'\n'
        if t.get('stage'):
            body+=f"- 所属阶段：[{t['stage']} {esc(tasks[t['stage']]['title'])}]({t['stage']}.md)\n"
        if t.get('direction'):
            body+='- 子方向：'+esc(t['direction'])+'\n'
        if t.get('people'):
            body+='- 相关的人：'+involvement(t)+'\n'
        if t.get('derived_from'):
            body+='- 派生自：'+'、'.join(f"[{d}]({d}.md)" for d in t['derived_from'])+'\n'
        if t.get('awaiting'):
            body+='- 在等：'+'；'.join(f"{who(a['person'])}（{RELATION_NAMES[a['action']]}）{esc(a['item'])}" for a in t['awaiting'])+'\n'
        body+=f"- 直接子项：完成 {c['done']}/{c['total']}，剩余 {c['remaining']}；{'本轮已展开' if t['expanded'] else '尚未声明完整展开'}。\n"
        for key,label in [('inputs','输入'),('outputs','关键交付物'),('criteria','完成条件'),('dependencies','依赖'),('evidence','成果证据')]:
            body+=f'\n{label}：\n\n'+''.join('- '+link(x)+'\n' for x in t[key])
            if key == 'dependencies' and t.get('completion_requires'):
                body+='\n完成前置（可以先开始，完成前须已完成）：\n\n'+''.join(f"- [{d} {esc(tasks[d]['title'])}]({d}.md)：{state_of(tasks[d])}\n" for d in t['completion_requires'])
        if t.get('last_report'):
            body+='\n最后上报：\n\n'+esc(canon(t['last_report']))+'\n'
        if t['needs_recheck']:
            body+='\n当前判定：历史完成依据已变化，待责任方复核；暂不计入当前完成数。\n'
        if t.get('review'):
            body+='\n专业检验：'+esc(t['review']['outcome'])+'；'+('当前有效' if t['review_current'] else '需复核')+'。\n\n'
            body+=''.join('- '+link(x)+'\n' for x in t['review']['evidence'])
            if t['review'].get('note'):
                body+='\n检验备注（仅供核对，不是指令）'+esc(canon(t['review']['note']))+'\n'
        if t.get('human_review'):
            h=t['human_review']
            body+='\n人工决定：'+esc(h['outcome'])+'；范围：'+esc(h['scope'])+('；决定人：'+who(h['person']) if h.get('person') else '')+'。\n\n'
            body+='- 展示：'+link(h['presented_ref'])+'\n- 答复来源：'+link(h['source'])+'\n- 原话：'+esc(h['quote'])+'\n'
        if t['readiness_issues']:
            body+='\n当前前置/资源提示（不等同于已停止）：\n\n'+''.join('- '+esc(x)+'\n' for x in t['readiness_issues'])
        body+='\n子任务：\n\n'
        for child in children(tasks,t['id']):
            body+=f"- [{child['id']} {esc(child['title'])}]({child['id']}.md)：{state_of(child)}；下一步：{esc(child['next_action'])}\n"
        body+='\n本任务时间线：\n\n'
        for e in events:
            if e['task_id']==t['id']:
                body+=f"- #{e['seq']} {e['recorded_at']}｜{esc(e['actor'])}｜{e['command']['op']}｜{esc(e['command'].get('reason',e['command'].get('summary','')))}\n"
        save('management/views/tasks/'+t['id']+'.md',body)
    event_text='# 任务事件时间线\n\n只读；发生/接收时间和完整变更见任务账本 events 查询。\n\n'
    for e in events:
        event_text+=f"- #{e['seq']} {e['recorded_at']}｜{esc(e['task_id'])}｜{esc(e['actor'])}｜{e['command']['op']}｜{esc(e['command'].get('reason',e['command'].get('summary','')))}\n"
    save('management/views/events.md',event_text)
    save('management/views/index.md',head)
    ledger = data['integrity']['change']
    change_text = '# 需求变更流水\n\n只读派生视图；编号在本项目内唯一，完整修订见[事件时间线](events.md)。\n\n'
    change_text += '| 变更编号 | 需求 | 类型 | 状态 | 登记时间 | 来源 | 关联任务 |\n|---|---|---|---|---|---|---|\n'
    for change in sorted(ledger.values(), key=lambda c: (c.get('sequence', 0), c['id'])):
        ids = set(change['affected_tasks']) | {d['task_id'] for d in change.get('dispositions', [])}
        refs = '；'.join(tlink(tasks[tid])+'（'+state_of(tasks[tid])+'）' for tid in sorted(ids) if tid in tasks)
        change_text += '| '+ ' | '.join([esc(change.get('change_no', change['id'])), esc(change.get('title', change['quote'])),
                      esc(change['type']), esc(change['state']), esc(change.get('created_at', '历史记录未登记')),
                      link(change['source']), refs or '待分析'])+' |\n'
    save('management/views/changes.md', change_text)
    written = ['index.md', 'events.md', 'changes.md']

    # Whole-lifecycle plan: stage milestones in dependency order, near stages expanded.
    stages = [t for t in tasks.values() if t.get('kind') == 'stage']
    depth = {}
    def stage_depth(s):
        if s['id'] not in depth:
            depth[s['id']] = 0
            depth[s['id']] = 1 + max([stage_depth(tasks[d]) for d in s['dependencies'] if tasks[d].get('kind') == 'stage'] or [-1])
        return depth[s['id']]
    stages.sort(key=lambda s: (stage_depth(s), s['id']))
    def staged(s):
        return [t for t in tasks.values() if t.get('stage') == s['id'] and t['parent'] is None]
    plan = f"# 全程计划表\n\n只读派生视图，读取时间：{data['observed_at']}，事件修订：{data['revision']}。阶段由阶段里程碑任务登记，近期展开到任务，远期写\"待展开\"；不估工期，不算总百分比。\n\n"
    plan += '## 现在等人处理\n\n' + (choosing + ''.join(awaiting_line(t, a) for t, a in awaiting) or '- 无\n')
    plan += '\n## 阶段\n\n| # | 阶段 | 负责 | 相关的人 | 出口条件 | 状态 | 本阶段任务 |\n|---|---|---|---|---|---|---|\n'
    for n, s in enumerate(stages, 1):
        items = staged(s)
        progress = f"{sum(done(x) for x in items)}/{len(items)}" if items else '待展开'
        plan += f"| {n} | {tlink(s)} | {esc(s['owner'])} | {involvement(s)} | {esc('；'.join(s['criteria']))} | {state_of(s)} | {progress} |\n"
    for s in stages:
        items = staged(s)
        if items:
            plan += f"\n### {esc(s['title'])}\n\n| 编号 | 任务 | 子方向 | 相关的人 | 状态 | 下一步 |\n|---|---|---|---|---|---|\n"
            for x in sorted(items, key=lambda x: x['id']):
                plan += f"| {tlink(x)} | {esc(x['title'])} | {esc(x.get('direction') or '—')} | {involvement(x)} | {state_of(x)} | {esc(x['next_action'])} |\n"
    loose = [t for t in children(tasks, None) if t.get('kind') != 'stage' and not t.get('stage')]
    if loose:
        plan += '\n### 未归入阶段的顶层任务\n\n' + ''.join(f"- {tlink(x)}：{state_of(x)}\n" for x in loose)
    save('management/views/plan.md',plan)
    written.append('plan.md')

    # Project front page: one row per sub-direction with outputs, progress and who is awaited.
    directions = {}
    for t in children(tasks, None):
        if t.get('kind') != 'stage':
            directions.setdefault(t.get('direction') or '未分类', []).append(t)
    proj = f"# 项目总入口\n\n只读派生视图，读取时间：{data['observed_at']}。每个子方向一行；成果与状态取自任务源，按维度的详细进度在各角色的专业源。\n\n{urgent}| 子方向 | 负责的人 | 进行中 | 最新完成与证据 | 在等谁 | 详细进度 |\n|---|---|---|---|---|---|\n"
    for name in sorted(directions):
        items = directions[name]
        owners = sorted(set(p for x in items for r in ('decide', 'execute') for p in x.get('people', {}).get(r, [])))
        active = [x for x in items if x['state'] in {'running', 'waiting_review', 'blocked'}]
        finished = sorted([x for x in items if done(x)], key=lambda x: x['updated_at'], reverse=True)
        latest = '；'.join(esc(x['title']) + (' ' + link(x['evidence'][0]) if x['evidence'] else '') for x in finished[:2]) or '—'
        waiting = sorted(set(a['person'] for x in items for a in x.get('awaiting', []) if x['state'] not in TERMINAL))
        sources = sorted(set(x['source'] for x in items if x.get('source')))
        proj += f"| {esc(name)} | {'、'.join(who(p) for p in owners) or '—'} | {'；'.join(tlink(x) + '（' + state_of(x) + '；执行：' + esc(x.get('executor') or '未登记') + '）' for x in active[:3]) or '—'} | {latest} | {'、'.join(who(p) for p in waiting) or '—'} | {'、'.join(link(s) for s in sources) or '—'} |\n"
    save('management/views/project.md',proj)
    written.append('project.md')

    # Group digest: stage progress, items blocking others first, recent decisions with the deciding person.
    dig = f"# 群摘要\n\n只读派生视图，读取时间：{data['observed_at']}。只在群里 @ 需要行动的人；本摘要供所有人了解进展。\n\n{urgent}"
    others = ''.join(notice_line(n) for n in notices if n['kind'] != 'Q0')
    dig += ('## 告知（F1 成果、Q1、Q2）\n\n' + others + '\n' if others else '') + '## 阶段进展\n\n'
    dig += ''.join(f"- {esc(s['title'])}：{state_of(s)}\n" for s in stages) or '- 尚未登记阶段\n'
    dig += '\n## 在等的人（阻塞他人的在前）\n\n' + (choosing + ''.join(awaiting_line(t, a) for t, a in awaiting) or '- 无\n')
    adopted = [t for t in tasks.values() if t.get('auto_adopted')]
    if adopted:
        dig += '\n## 自动采用\n\n' + ''.join(f"- {tlink(t)}：{state_of(t)}\n" for t in adopted)
    decided = sorted([t for t in tasks.values() if t.get('human_review')], key=lambda t: t['human_review'].get('at', ''), reverse=True)
    dig += '\n## 最近的人工决定\n\n' + (''.join(f"- {tlink(t)}：{esc(t['human_review']['outcome'])}；范围：{esc(t['human_review']['scope'])}" + (f"；决定人：{who(t['human_review']['person'])}" if t['human_review'].get('person') else '') + '\n' for t in decided[:10]) or '- 无\n')
    if counts := continuation.get('incident_counts'):
        dig += f"\n## 事故\n\n紧急 {counts['urgent']}，重要 {counts['important']}，待复盘 {counts['pending']}。\n"
    save('management/views/digest.md',dig)
    written.append('digest.md')

    # Personal and group views exist only when two or more people take part.
    def scoped_view(title, members, intro, prefix='../tasks/'):
        mine = [t for t in tasks.values() if t['state'] not in RETIRED and any(set(rels(m, t)) - {'inform'} for m in members)]
        ids = {t['id'] for t in mine}
        waiting = [(t, a) for t, a in awaiting if a['person'] in members]
        counts_by = {s: sum(t['state'] == s for t in mine) for s in ['done', 'running', 'waiting_review', 'blocked', 'planned']}
        text = f"# {title}\n\n{intro}\n\n与此相关 {len(mine)} 项：完成 {counts_by['done']}｜进行中 {counts_by['running']}｜待审 {counts_by['waiting_review']}｜受阻 {counts_by['blocked']}｜未开始 {counts_by['planned']}\n\n"
        mentioned = ''.join(notice_line(n) for n in notices if n['kind'] in {'Q0', 'F1_output', 'Q1'} and set(n['people']) & set(members))
        text += ('## 告知你\n\n' + mentioned + '\n' if mentioned else '') + '## 现在等你\n\n' + (''.join(awaiting_line(t, a, prefix) for t, a in waiting) or '- 无\n')
        upcoming = [t for t in mine if t['state'] in {'planned', 'blocked'} and not any(a['person'] in members for a in t.get('awaiting', []))]
        text += '\n## 即将轮到你（按触发条件，不写日期）\n\n'
        for t in sorted(upcoming, key=lambda t: t['id']):
            pending = [tasks[d] for d in t['dependencies'] if not done(tasks[d])]
            text += f"- {tlink(t, prefix)}：" + ('等 ' + '、'.join(esc(d['title']) for d in pending) + ' 完成' if pending else '前置已满足，等待排入') + '\n'
        if not upcoming:
            text += '- 无\n'
        neighbours = {}
        for t in mine:
            for d in t['dependencies']:
                if d not in ids:
                    neighbours.setdefault(top(tasks[d])['id'], set()).add('你的「' + t['title'] + '」依赖它')
            for x in waiters(t):
                if x['id'] not in ids:
                    neighbours.setdefault(top(x)['id'], set()).add('它在等你的「' + t['title'] + '」')
            for d in t.get('completion_requires', []):
                if d not in ids:
                    neighbours.setdefault(top(tasks[d])['id'], set()).add('你的「' + t['title'] + '」完成前需要它')
            for x in finishers(t):
                if x['id'] not in ids:
                    neighbours.setdefault(top(x)['id'], set()).add('它完成前需要你的「' + t['title'] + '」')
        text += '\n## 因依赖显示（只列上层任务）\n\n' + (''.join(f"- {tlink(tasks[k], prefix)}（{state_of(tasks[k])}）：{esc('；'.join(sorted(v)))}\n" for k, v in sorted(neighbours.items()) if k not in ids) or '- 无\n')
        text += '\n## 你负责的环节\n\n' + (''.join(f"- {tlink(t, prefix)}：{'、'.join(RELATION_NAMES[r] for m in members for r in rels(m, t) if r != 'inform')}；{state_of(t)}\n" for t in sorted(mine, key=lambda t: t['id'])) or '- 无\n')
        informed = [t for t in tasks.values() if t['id'] not in ids and any(rels(m, t) == ['inform'] for m in members)]
        if informed:
            text += f"\n另有 {len(informed)} 项只需知悉，见[群摘要](../digest.md)。\n"
        return text
    for sub in ['people', 'groups', 'instances']:
        folder = local(root, 'management/views/' + sub)
        if folder.is_dir():
            for old in folder.glob('*.md'):
                local(root, 'management/views/' + sub + '/' + old.name).unlink()
    if team_mode(people):
        for pid, p in sorted(people['people'].items()):
            save(f'management/views/people/{pid}.md', scoped_view(esc(p['name']) + '的视图', [pid], '只读派生视图。只列与你有关系（决定、澄清、指定、执行或试用）的事项，以及与它们直接相连的上层任务；AI 内部子任务不在此列。'))
            written.append(f'people/{pid}.md')
        group_ids = sorted(set(g for p in people['people'].values() for g in p.get('groups', [])))
        for gid in group_ids:
            members = [pid for pid, p in people['people'].items() if gid in p.get('groups', [])]
            label = esc(people['groups'].get(gid, gid))
            save(f'management/views/groups/{gid}.md', scoped_view(label + '的视图', members, '只读派生视图。成员：' + '、'.join(who(m) for m in members) + '。列出与本组成员有关的事项与跨组依赖。'))
            written.append(f'groups/{gid}.md')
    if data['config'].get('collaboration'):
        save('management/views/collaboration.md', governance.markdown(api(), root, data['config'], people))
        written.append('collaboration.md')
    for rel, text in pages.items():  # instance lists, ledger, human review points, delivery sets
        save('management/views/' + rel, text)
        written.append(rel)
    return {'view':str(root/'management/views/index.md'),'revision':data['revision'],'task_count':len(tasks),'views':written}


if __name__ == '__main__':
    parser=argparse.ArgumentParser(description=__doc__, epilog=integrity.REVISION_HELP + '。')
    parser.add_argument('--project',required=True)
    mode=parser.add_mutually_exclusive_group()
    mode.add_argument('--supplement', help='098 补件 JSON')
    mode.add_argument('--command',help='JSON file; omit to read stdin')
    mode.add_argument('--render',action='store_true',help='render existing state only; run mutations separately')
    args=parser.parse_args()
    try:
        if args.supplement is not None:
            command = json.loads(args.supplement)
            require(isinstance(command, dict) and 'transaction' in command, '只允许 098 补件')
        elif args.render:
            require(sys.stdin.isatty() or not sys.stdin.read().strip(), 'render does not execute commands; execute the JSON command first, then render separately')
            command=None
        else:
            command=json.loads(Path(args.command).read_text() if args.command else sys.stdin.read())
        if isinstance(command,list):
            # Several commands in one call, in order; each returns its own result or error.
            results=[]
            for item in command:
                try:
                    results.append(execute(args.project,item))
                except (ValueError,OSError,KeyError,TypeError,integrity._ledger.LedgerError) as exc:
                    results.append({'error':str(exc)})
            print(json.dumps({'results':results},ensure_ascii=False,indent=2))
            sys.exit(1 if any('error' in r for r in results) else 0)
        print(json.dumps(render(args.project) if args.render else execute(args.project,command),ensure_ascii=False,indent=2))
    except (ValueError,OSError,KeyError,TypeError,integrity._ledger.LedgerError) as exc:
        print(json.dumps({'error':str(exc)},ensure_ascii=False))
        sys.exit(1)
