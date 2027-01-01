"""Versioned input intake and production checks in the task transaction."""

from collections.abc import Mapping
from functools import lru_cache
import importlib.util
import json
import time
import hashlib
from pathlib import Path
import re


READ_OPS = {'intake_status'}
WRITE_OPS = {'intake_register', 'intake_submit', 'intake_review', 'intake_admit', 'production_feedback', 'resolve_production_feedback', 'grant_write', 'revoke_write'}
FIELDS = {'admitted_inputs', 'stage_transition', 'intake_review_id', 'practice_stage', 'practice_completion'}


@lru_cache(maxsize=1)
def load_gate():
    path = Path(__file__).resolve().parents[2] / 'base/tools/stage_gate.py'
    spec = importlib.util.spec_from_file_location('production_stage_gate', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def ref_latest(records):
    return {r.get('source_id', r['path']): r for r in sorted(records.values(), key=lambda r: r['sequence'])}


def master(pm, root, db, instance_id, profession):
    entry = pm.integrity.records(db, 'instance').get(instance_id, {})
    pm.require(entry.get('active') and entry.get('master') and entry.get('profession') == profession,
               'assign an active ' + profession + ' master to review this input')
    saved = entry.get('expert')
    requested = {k: saved[k] for k in ('id','version')} if saved else None
    pm.command_evidence.use_record(root, 'instance', instance_id, entry)
    pm.team.experts.available(pm, root, profession, requested)
    identity = pm.team.experts.binding(pm, root, profession, requested)
    pm.require(identity == entry.get('expert', identity), 'reviewer expert binding changed; reload the appointment')
    return identity


def resume_admit(pm, root, db, cfg, records, rec, cmd):
    items = load_gate().tone.practice.intake.items
    request = dict(cmd['resume'])
    page = items.checked_context(root, request['page'], items.PAGE)
    person = cmd['person']
    pm.require(person == page['person'] and request['approved'] and
               set(request['approved']) <= set(page['scope']), 'approval outside displayed scopes')
    receipt = pm.direction.bind_attention(pm, root, db, cmd.get('attention_id'), person=person,
        quote=cmd['quote'], scope=page['scope'], expected=dict(purpose='resume', resume_page=request['page']))
    roster = pm.roster(root)
    reviews, admissions = {}, {}
    def authorized(scope):
        if cfg.get('collaboration'):
            return pm.governance.route(pm, roster, cfg, 'product', scope)['person'] == person
        return not roster or bool(set(roster['people'].get(person, {}).get('decides', [])) & {'project', 'product'})

    _, withdrawn = items.reply_scopes(cmd['quote'], page['scope'])
    authorized_scopes = {scope for scope in set(request['approved']) | withdrawn if authorized(scope)}
    for scope in request['approved']:
        if scope not in authorized_scopes:
            continue
        artifacts = page['records'][scope]['artifacts']
        matched, bound = [], {}
        for ref in artifacts:
            candidates = [r for r in ref_latest(records).values() if r['path'] == ref['path']
                          and r['sha256'] == ref['sha256'] and r['source'] == 'legacy' and r['profession'] == 'product'
                          and r['state'] in ('reviewing', 'admitted') and (r.get('review') or {}).get('outcome') == 'approved']
            if len(candidates) != 1:
                break
            r = candidates[0]
            review = r['review']
            if review.get('resume_attention') != cmd['attention_id'] or scope not in review.get('resume_reviews', {}):
                break
            master(pm, root, db, r['master'], 'product')
            matched.append(review['resume_reviews'][scope])
            bound[ref['path']] = r['id']
        if matched and len(matched) == len(artifacts) and all(x == matched[0] for x in matched):
            for key in set(bound.values()):
                use_admission(root, db, records[key])
            reviews[scope] = matched[0]
            admissions[scope] = bound
    pm.require(any(rec['path'] in {r['path'] for r in page['records'][scope]['artifacts']} for scope in reviews),
               'current legacy input lacks reviewed authorized coverage')
    reference = items.register(root, dict(request, approved=list(reviews), reviews=reviews, person=person),
                               receipt=receipt, db=db, authorized_scopes=authorized_scopes, admissions=admissions)
    registration = items.checked_context(root, reference, items.BASELINE)
    pm.require(any(row['artifacts'].get(rec['path']) == rec['sha256'] for row in registration['coverage'].values()), 'legacy input excluded from registration')
    return reference


def resume_covered(pm, root, db, task, files, *, bindings=None):
    intake = load_gate().tone.practice.intake
    stage = task.get('practice_stage') or {}
    scope = stage.get('scope', [])
    covered, reference = set(), None
    candidates = (ref_latest(pm.integrity.records(db, 'input_admission')).values()
                  if bindings is None else bindings)
    remaining = set()
    for rec in candidates:
        path = rec['path']
        if (rec['profession'] != 'product' or not rec.get('resume') or path not in files
                or rec['state'] != 'admitted' or files[path] != rec['sha256']):
            remaining.add(path)
            continue
        state, _ = intake.items.source(root, rec['resume'], db=db)
        use_admission(root, db, rec)
        if scope and intake.usable(state, scope, stage.get('role'), stage.get('current')) and any(
                state['coverage'][key]['artifacts'].get(path) == files[path] for key in scope):
            covered.add(path)
            reference = rec['resume']
        else:
            remaining.add(path)
    if bindings is not None:
        covered -= remaining
    return covered, reference if covered else None


def execute(pm, root, db, cmd):
    if cmd['op'] in {'grant_write', 'revoke_write'}:
        return write_grant(pm, root, db, cmd)
    op = cmd['op']
    cfg = pm.config(db)
    records = pm.integrity.records(db, 'input_admission')
    if op == 'intake_status':
        return {'inputs': records, 'feedback': pm.integrity.records(db, 'production_feedback')}
    actor = cmd['actor']
    if op == 'production_feedback':
        task = pm.task_map(db).get(cmd.get('task_id'))
        actors = {task.get(k) for k in ('owner', 'executor', 'manager')} if task else set()
        pm.require(task and actor in actors, 'feedback requires the current task and its assigned actor')
        pm.require(pm.nonempty(cmd.get('instruction')), 'record the actual instruction as feedback')
        rec = dict(id=cmd['event_id'], task=task['id'], actor=actor, recipient=cfg['pm_actor'],
                   instruction=cmd['instruction'], at=pm.now(), status='pending')
        pm.integrity.save(pm, db, 'production_feedback', rec)
        return {'feedback': rec}

    if op == 'resolve_production_feedback':
        pm.require(actor == cfg['pm_actor'], 'PM disposes production feedback')
        rec=pm.integrity.records(db,'production_feedback').get(cmd.get('id'))
        pm.require(rec and rec['status']=='pending','pending production feedback required')
        action=cmd.get('disposition');pm.require(action in {'intake','change','rejected'} and pm.nonempty(cmd.get('reason')),'feedback disposition and reason required')
        target=cmd.get('target_id')
        if action!='rejected':
            kind='input_admission' if action=='intake' else 'change'
            target_record=pm.integrity.records(db,kind).get(target)
            pm.require(target_record,'feedback disposition must name an actual intake/change record')
            path=target_record['path'] if action=='intake' else target_record['source']
            digest=target_record['sha256'] if action=='intake' else target_record['source_sha256']
            pm.require(pm.integrity.file_hash(pm,root,path)==digest and rec['instruction'] in pm.local(root,path).read_text(encoding='utf-8'),
                       'feedback target must preserve the complete recorded instruction and current source bytes')
        rec.update(status='resolved',disposition=action,target_id=target,reason=cmd['reason'],resolved_by=actor,resolved_at=pm.now())
        pm.integrity.save(pm,db,'production_feedback',rec)
        return {'feedback':rec}

    key = cmd.get('id')
    pm.require(pm.nonempty(key) and re.fullmatch(pm.SAFE_ID, key), 'input id required')
    rec = records.get(key)
    if op != 'intake_review':
        pm.require(actor == cfg['pm_actor'], 'PM manages intake registration, routing and admission')
    if op == 'intake_register':
        pm.require(rec is None, 'register a new id for a new input version')
        path, version, source, profession = (cmd.get(k) for k in ('path', 'version', 'source', 'profession'))
        source_id = cmd.get('source_id')
        pm.require(pm.nonempty(source_id), 'stable source_id required for the input document family')
        supersedes = cmd.get('supersedes')
        if supersedes:
            old = records.get(supersedes)
            pm.require(old and old.get('source_id') == source_id and ref_latest(records).get(source_id, {}).get('id') == supersedes,
                       'supersedes must name the latest version of the same source_id')
        pm.require(all(pm.nonempty(v) for v in (path, version, source, profession)), 'path, version, source and profession required')
        path = Path(path).as_posix()
        pm.require(profession in pm.team.registries(pm, root), 'intake requires a registered profession')
        pm.require(not any(r['path'] == path and r['version'] == version for r in records.values()), 'input path/version already registered')
        peers=[r['id'] for r in ref_latest(records).values() if r['state']=='admitted' and r['profession']==profession and r['source_id']!=source_id]
        new_family=source_id not in ref_latest(records)
        pm.require(not (new_family and peers) or pm.nonempty(cmd.get('new_family_reason')),
                   'new source family alongside current admitted inputs needs new_family_reason and master coexistence review')
        rec = dict(id=key, state='registered', sequence=max((r['sequence'] for r in records.values()), default=0)+1,
                   path=path, version=version, source=source, source_id=source_id, supersedes=supersedes, profession=profession,
                   sha256=pm.integrity.file_hash(pm, root, path),new_family_reason=cmd.get('new_family_reason'),family_review_required=bool(new_family and peers))
    else:
        pm.require(rec and ref_latest(records)[rec.get('source_id', rec['path'])]['id'] == key, 'PM: input is missing or superseded')
        pm.require(pm.integrity.file_hash(pm, root, rec['path']) == rec['sha256'], 'PM: input changed; register a new version')
        if op == 'intake_submit':
            pm.require(rec['state'] in {'registered', 'reviewing'}, 'only pending versions can be routed')
            reviewer = cmd.get('master')
            pm.require(reviewer is not None,
                       f"assign an active {rec['profession']} master to review this input; "
                       "fill the missing master field with the active master's instance id", field='master')
            identity = master(pm, root, db, reviewer, rec['profession'])
            rec.update(state='reviewing', master=reviewer, expert=identity, review=None)
        elif op == 'intake_review':
            pm.require(rec['state'] == 'reviewing' and actor == rec['master'], 'the assigned master records the review conclusion')
            pm.require(master(pm, root, db, actor, rec['profession']) == rec['expert'], 'master binding changed; PM must route again')
            for keyname in ('resolved_risks', 'resolved_conflicts'):
                pm.require(pm.strings(cmd.get(keyname)), keyname + ' must be a list (empty when none)')
            pm.require(cmd.get('outcome') in {'approved','changes_requested'} and pm.nonempty(cmd.get('conclusion'))
                       and pm.strings(cmd.get('open_items')), 'review outcome, conclusion and open_items list required')
            pm.require(cmd['outcome'] != 'approved' or not cmd['open_items'], 'resolve open risks and conflicts before approval')
            pm.require(type(cmd.get('human_required')) is bool, 'declare whether human confirmation is required')
            peers={r['id'] for r in ref_latest(records).values() if r['state']=='admitted' and r['profession']==rec['profession'] and r['source_id']!=rec['source_id']}
            coexist,conflict=cmd.get('coexists_with',[]),cmd.get('conflicts_with',[])
            pm.require(pm.strings(coexist) and pm.strings(conflict) and not set(coexist)&set(conflict) and
                       set(coexist)|set(conflict)==peers,'master must classify current same-profession admitted families with coexists_with/conflicts_with')
            rec['review'] = {k:cmd[k] for k in ('outcome','conclusion','resolved_risks','resolved_conflicts','open_items','human_required')}
            if 'resume_reviews' in cmd:
                attention = pm.integrity.records(db, 'human_attention').get(cmd.get('attention_id'), {})
                pm.require(rec['source'] == 'legacy' and attention.get('seconds') is not None and
                           attention['context'].get('purpose') == 'resume', 'review the legacy inputs after the actual reply')
                rec['review'].update(resume_attention=cmd['attention_id'], resume_reviews=cmd['resume_reviews'])
            rec['review'].update(coexists_with=coexist,conflicts_with=conflict)
        elif op == 'intake_admit':
            use_admission(root, db, rec)
            peers={r['id'] for r in ref_latest(records).values() if r['state']=='admitted' and r['profession']==rec['profession'] and r['source_id']!=rec['source_id']}
            review=rec.get('review') or {}
            pm.require(set(review.get('coexists_with',[]))|set(review.get('conflicts_with',[]))==peers,
                       'current source families changed after review; master must review their coexistence again')
            pm.require(not peers or rec.get('new_family_reason') or any(r['source_id']==rec['source_id'] and r['id']!=rec['id'] for r in records.values()),
                       'new source family alongside current admitted inputs needs new_family_reason')
            pm.require(rec['state'] == 'reviewing' and (rec.get('review') or {}).get('outcome') == 'approved', 'assigned master approval is missing')
            pm.require(master(pm, root, db, rec['master'], rec['profession']) == rec['expert'], 'master binding changed; route again')
            if rec['source'] == 'legacy' and cmd.get('resume'):
                rec['resume'] = resume_admit(pm, root, db, cfg, records, rec, cmd)
            elif rec['review']['human_required']:
                people = pm.roster(root)
                pm.require(pm.nonempty(cmd.get('person')) and pm.nonempty(cmd.get('quote')), 'authorized person and actual confirmation quote required')
                if people:
                    person = people['people'].get(cmd['person'], {})
                    pm.require(set(person.get('decides', ())) & {'project', rec['profession']}, 'confirmation requires the relevant deciding person')
                expected = dict(input={k:rec[k] for k in ('id','source_id','version','path','sha256')},
                                master_review_sha256=load_gate().tone.practice.digest(rec['review']))
                receipt = pm.direction.bind_attention(pm, root, db, cmd.get('attention_id'), person=cmd['person'],
                    quote=cmd['quote'], scope=cmd.get('scope'), expected=expected)
                rec['confirmation'] = dict(person=cmd['person'], quote=cmd['quote'], review_receipt=receipt)
            for old_id in rec['review'].get('conflicts_with',[]):
                old=records[old_id];old.update(state='superseded',superseded_by=rec['id']);pm.integrity.save(pm,db,'input_admission',old)
            rec.update(state='admitted', admitted_by=actor)
    rec['updated_at'] = pm.now()
    pm.integrity.save(pm, db, 'input_admission', rec)
    return {'input': rec}



def receive_task(pm, root, db, run, receipt):
    """Record the executor's readback on the authenticated runtime channel."""
    pm.require(run['purpose'] == 'start', 'only a production start run receives a task')
    task_id = run['task_id']
    task = pm.task_map(db)[task_id]
    identity = pm.platform.run_identity(pm, root, db, run)
    pm.require(task['state'] == 'running' and task['executor'] == run['instance'],
               'task is not running under this executor')
    guard = load_write_guard()
    binding = None if run.get('runtime_owner') else guard.native_binding(pm, db, run)
    pm.require(binding or run.get('runtime_owner'), '未受控：接单缺宿主会话绑定')
    version = identity['versions'][task_id]
    validate_receipt(pm, task_id, dict(version, inputs=task['inputs'], input_sha256=version['binding']), receipt)
    previous = pm.integrity.records(db, 'task_received').get(run['id'])
    pm.require(not previous or previous['outcome'] == 'needs_input', 'task already received by this run')
    value = dict(receipt, id=run['id'], run_id=run['id'], instance=run['instance'],
                 host_handle=identity['host_handle'], recorded_at=pm.now(), received_at_ns=time.time_ns(),
                 freeze_generation=pm.integrity.freeze_generation(db, task_id), generation=run.get('generation'))
    if binding:
        value.update({key: binding[key] for key in ('host', 'session', 'transcript')})
    pm.integrity.save(pm, db, 'task_received', value)
    return {'task_received': value}


def validate_receipt(pm, task_id, version, receipt):
    pm.require(isinstance(receipt, dict) and set(receipt) <= {
        'task_id', 'work_revision', 'inputs', 'input_sha256', 'outcome', 'missing'},
        'expected bounded task_received readback')
    pm.require(receipt.get('task_id') == task_id and type(receipt.get('work_revision')) is int
               and receipt['work_revision'] == version['work_revision']
               and receipt.get('inputs') == version['inputs'] and receipt.get('input_sha256') == version['input_sha256'],
               'task_received must match the assigned task, work version and input snapshot')
    outcome, missing = receipt.get('outcome'), receipt.get('missing', [])
    pm.require(outcome in {'received', 'needs_input'} and isinstance(missing, list)
               and bool(missing) == (outcome == 'needs_input')
               and all(isinstance(row, dict) and set(row) == {'item', 'by'}
                       and all(pm.nonempty(v) for v in row.values()) for row in missing),
               'needs_input must name each missing item and who supplies it')



@lru_cache(maxsize=1)
def load_write_guard():
    spec = importlib.util.spec_from_file_location('pm_write_guard', Path(__file__).with_name('write_guard.py'))
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)
    return guard


def write_grant(pm, root, db, cmd):
    db = pm.integrity._ledger.as_session(db)
    cfg = pm.config(db)
    pm.require(pm._CONTROLLER.get() and cmd['actor'] in {cfg['pm_actor'], cfg.get('frontdesk_actor')},
               '写权只由可信项目控制入口登记或撤回')
    pm.require(pm.nonempty(cmd.get('id')) and re.fullmatch(pm.SAFE_ID, cmd['id']), '写权编号无效')
    existing = db.fetch_one('tasks.grant', cmd['id'])
    if cmd['op'] == 'revoke_write':
        pm.require(existing, '没有该写权')
        result = json.loads(existing[0])
        if result.get('revoked') is False:
            result['revoked'] = cmd['event_id']
            db.apply('tasks.update_grant', pm.canon(result), cmd['id'])
        return {'grant': result}
    pm.require('delegated_decision' not in cmd, '缺可信决定：请由前台核验本次写入确认')
    pm.require(existing is None, '写权编号已使用')
    run = pm.integrity.records(db, 'launch').get(cmd.get('run_id'))
    pm.require(run and run['purpose'] == 'start', '写权须绑定实际在途执行')
    identity = pm.platform.run_identity(pm, root, db, run)
    guard = load_write_guard()
    binding, external_probe = write_session(guard, pm, root, db, run)
    pm.require(binding, '未受控：写权缺宿主会话绑定')
    tid = run['task_id']
    task = pm.task_map(db)[tid]
    pm.integrity.check_stop(pm, db, tid)
    received = pm.integrity.records(db, 'task_received').get(run['id'])
    pm.command_evidence.check_generation(root, received or {})
    version = identity['versions'][tid]
    generation = pm.integrity.freeze_generation(db, tid)
    pm.require(task['state'] == 'running' and task['executor'] == run['instance']
               and received and received['outcome'] == 'received'
               and received['input_sha256'] == version['binding']
               and received['work_revision'] == version['work_revision'] == task['work_revision']
               and received.get('freeze_generation') == generation
               and (run.get('runtime_owner') or guard.match_native_event(binding, received)), '本版本缺真实接单')
    decision = pm.integrity.records(db, 'write_decision').get(cmd.get('decision_ref', cmd.get('decision')))
    pm.command_evidence.check_generation(root, decision or {})
    pm.require(current_write_decision(decision, task, version, generation),
               '缺本次展示后经可信原话核验的确认')
    pm.authorized(decision['person'], [tid], pm.task_map(db), pm.roster(root))
    pm.require(not production_issues(pm, root, db, task, pm.task_map(db)), '当前输入或阶段未通过准入')
    probe = external_probe if run.get('runtime_owner') else bound_probe(guard, root, binding)
    pm.require(probe.get('nonce'), '本次写权缺有效自检')
    pm.require(all(json.loads(row[0]).get('nonce') != probe['nonce'] for row in db.fetch_all('tasks.grants')), '每次授予须重新自检')
    paths, roots = cmd.get('paths'), identity['instance'].get('write_roots', [])
    pm.require(pm.strings(paths) and paths, '须列清本次具体输出')
    for ref in paths:
        path = pm.local(root, ref)
        pm.require(ref.removeprefix('project:') == canonical_input(ref) and within_output(ref, task['outputs'])
                   and any(path.is_relative_to(pm.local(root, scope)) for scope in roots)
                   and guard.scope(root, path, {}) != 'protected' and outside_run_channels(root, run, path), '目标超出任务、任职或可写范围：' + ref)
    result = dict(id=cmd['id'], run_id=run['id'], task_id=tid, instance=run['instance'],
                  work_revision=version['work_revision'], binding=version['binding'], decision=decision['id'],
                  paths=paths, host=binding['host'], session=binding['session'], child=None, nonce=probe['nonce'], at=pm.now(), at_ns=time.time_ns(),
                  revoked=False, freeze_generation=generation, generation=run.get('generation'))
    db.apply('tasks.add_grant', cmd['id'], pm.canon(result))
    return {'grant': result}


@lru_cache(maxsize=1)
def load_run_channels():
    spec = importlib.util.spec_from_file_location('pm_write_channels', Path(__file__).with_name('isolated_runner.py'))
    boundary = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(boundary)
    return boundary


def outside_run_channels(root, run, path):
    boundary = load_run_channels()
    workspace = root / 'management/instances' / run['instance'] / 'workspace'
    literal, review = boundary.run_channels(workspace, run['id'], write_request=True)
    normalize = load_write_guard().folded_path
    folded = normalize(path)
    return not (normalize(workspace / 'public').is_relative_to(folded)
                or any(folded.is_relative_to(normalize(channel)) for channel in literal)
                or any(re.fullmatch(review, str(parent), re.IGNORECASE) for parent in (path, *path.parents)))


def current_write_decision(decision, task, version, generation):
    return (decision and 'delegated_decision' not in decision and decision.get('revoked') is False
            and decision.get('decision') == 'confirm' and decision.get('task_id') == task['id']
            and decision.get('version') == version['binding']
            and decision.get('work_revision') == task['work_revision'] == version['work_revision']
            and decision.get('freeze_generation') == generation)


def write_session(guard, pm, root, db, run):
    if not run.get('runtime_owner'):
        return guard.native_binding(pm, db, run), None
    # The external controller assigns the run ID as the session for its managed channel.
    matches = []
    for host in guard.HOST_CONFIG:
        probe = guard.status(root, host, run['id'])
        if (probe.get('passed') and probe.get('nonce') and not probe.get('protection_failed')
                and probe.get('tier') in {'受控', '部分受控'}):
            matches.append((dict(host=host, session=run['id']), probe))
    return matches[0] if len(matches) == 1 else (None, None)


def bound_probe(guard, root, binding):
    probe = guard.status(root, binding['host'], binding['session'])
    if (probe.get('passed') and not probe.get('protection_failed') and probe.get('at', 0) >= binding['at']
            and probe.get('tier') in {'受控', '部分受控'}
            and probe.get('transcript_path', binding['transcript']) == binding['transcript']):
        return probe
    return {}


def live_write_grant(pm, root, db, grant, run, paths):
    pm.command_evidence.check_generation(root, grant)
    pm.require(not (root / load_write_guard().STOP).exists(), '停工待核：受保护记录发生未登记变动')
    pm.require(grant.get('revoked') is False and grant['run_id'] == run['id'], '写权已撤回或不属于当前运行')
    pm.integrity.check_stop(pm, db, grant['task_id'])
    identity = pm.platform.run_identity(pm, root, db, run)
    version = identity['versions'][grant['task_id']]
    decision = pm.integrity.records(db, 'write_decision').get(grant['decision'])
    pm.require('delegated_decision' not in grant and (not decision or 'delegated_decision' not in decision),
               '缺可信决定：请由前台核验本次写入确认')
    task = pm.task_map(db)[grant['task_id']]
    generation = pm.integrity.freeze_generation(db, task['id'])
    pm.require(current_write_decision(decision, task, version, generation) and grant['binding'] == version['binding']
               and grant['work_revision'] == version['work_revision']
               and grant.get('freeze_generation') == generation, '写权依据已改变')
    pm.require(task['state'] == 'running' and task['executor'] == run['instance'], '写者已不在任')
    pm.authorized(decision['person'], [task['id']], pm.task_map(db), pm.roster(root))
    guard = load_write_guard()
    binding, external_probe = write_session(guard, pm, root, db, run)
    pm.require(binding and (binding['host'], binding['session']) == (grant['host'], grant['session']),
               '未受控：写权缺原宿主会话绑定')
    probe = external_probe if run.get('runtime_owner') else bound_probe(guard, root, binding)
    pm.require(probe.get('nonce') == grant['nonce'], '本次写权自检已过期或保护失效')
    for path in paths:
        pm.require(any(path == pm.local(root, name) or name.endswith('/') and path.is_relative_to(pm.local(root, name))
                       for name in grant['paths']) and guard.scope(root, path, {}) != 'protected'
                   and outside_run_channels(root, run, path)
                   and (not path.exists() or path.is_file() and path.stat().st_nlink == 1), '目标超出写权范围或路径不安全')

def task_professions(pm, root, db, task):
    registries=pm.team.registries(pm,root)
    aliases={name:profession for profession,registry in registries.items() for name in [profession,*registry.get('skills',[])]}
    instances=pm.integrity.records(db,'instance')
    names={task.get('role'),task.get('profession')}
    for key in ('owner','executor'):
        instance=instances.get(task.get(key),{})
        names.update((instance.get('profession'),instance.get('role')))
    return {aliases[name] for name in names if name in aliases}


def effective_practice_stage(task, tasks):
    return task.get('practice_stage') or tasks.get(task.get('parent'), {}).get('practice_stage')


RETRO_INPUTS = 'management/retrospectives/inputs/'


def retro_role(pm, db, task, stage):
    instances = pm.integrity.records(db, 'instance')
    assigned = {task.get('owner'), task.get('executor')} - {None, pm.config(db)['pm_actor']}
    pm.require(assigned and all((instances.get(key, {}).get('profession') or instances.get(key, {}).get('role'))
                                == 'retrospective' for key in assigned), '仅复盘岗位可用摘录，请核对负责人和执行人岗位')
    pm.require(isinstance(stage, dict) and (stage.get('role'), stage.get('current')) == ('retrospective', 'R-1'),
               '仅复盘岗位的 R-1 阶段可用摘录，请核对派发阶段')
    pm.require(task.get('kind') in {'work', 'stage'}, '摘录任务类型须为 work 或 stage')
    pm.require(not task.get('intake_review_id'), 'intake_review 接入审阅任务不可使用复盘摘录')
    pm.require(task.get('human_required') is True, 'R-1 须保留人审')


def extract_bytes(pm, root, db, selection, frozen_progress=None):
    facts = []
    records = pm.integrity.records(db, 'incident')
    for key in selection['incidents']:
        row = records.get(key)
        pm.require(row and not row.get('dismissed'), '事故来源不存在')
        facts.append({k:row[k] for k in ('id','revision','phenomenon','impact','severity','progress','versions','duration','usage')})
        facts[-1]['revision'] = pm.projects.fact_revision(row)
        if frozen_progress is not None:
            facts[-1]['progress'] = frozen_progress[key]
    if selection['events']:
        events = {r['seq']:r for r in pm.views.event_rows(db)}
        for seq in selection['events']:
            row = events.get(seq)
            pm.require(row and row['task_id'] and row['after_data'], '摘录须引用实际任务事件')
            task = json.loads(row['after_data'])
            facts.append(dict(seq=seq, task=row['task_id'], state=task['state'], revision=task['revision'],
                              work_revision=task['work_revision'], at=row['recorded_at']))
    payload = dict(schema='retrospective-input/1', project=pm.command_evidence.project_identity(root)['project_id'],
                   task_id=selection['task_id'], scope=selection['scope'], facts=facts)
    pm.projects.safe_summary(pm, payload)
    return pm.canon(payload).encode()


def make_extract(pm, root, db, cmd):
    selection = dict(task_id=cmd.get('task_id'), scope=cmd.get('scope'),
                     incidents=cmd.get('incidents', []), events=cmd.get('events', []))
    pm.require(cmd.keys() <= selection.keys() | {'actor','op','event_id','share_approved','occurred_at'}
               and cmd.get('share_approved') is True, '只接收已获准分享的登记事实选择')
    pm.require(pm.nonempty(selection['task_id']) and re.fullmatch(pm.SAFE_ID, selection['task_id'])
               and pm.strings(selection['scope']) and selection['scope']
               and all(re.fullmatch(r'[\w.-]{1,96}', s) for s in selection['scope'])
               and pm.strings(selection['incidents']) and isinstance(selection['events'], list)
               and all(type(i) is int for i in selection['events'])
               and (selection['incidents'] or selection['events'])
               and all(len(set(selection[k])) == len(selection[k]) for k in ('scope','incidents','events')),
               '摘录须有任务、唯一范围编号和登记来源')
    payload = extract_bytes(pm, root, db, selection)
    digest = hashlib.sha256(payload).hexdigest()
    path = RETRO_INPUTS + digest + '.json'
    value = dict(id=path, sha256=digest, selection=selection)
    pm.command_evidence.batch_file(root, path, payload)
    if pm.integrity.records(db, 'retrospective_input').get(path) == value:
        return dict(record=value, unchanged=True)
    pm.integrity.save(pm, db, 'retrospective_input', value)
    return dict(record=value)


def extract_source(pm, root, db, task, path, stage):
    retro_role(pm, db, task, stage)
    record = pm.integrity.records(db, 'retrospective_input').get(path)
    pm.require(record and not within_output(path, task.get('outputs', [])), '摘录未登记或落在可写输出内')
    selection = record['selection']
    pm.require(task['id'] == selection['task_id'] and stage['scope'] == selection['scope'], '摘录任务或范围不符')
    # 保留获准分享时的进展。先核登记摘要，再从同一份原件取值，其余事实按当前库复算。
    pm.require(pm.integrity.file_hash(pm, root, path) == record['sha256'], '摘录字节已变化')
    raw = pm.local(root, path).read_bytes()
    pm.require(hashlib.sha256(raw).hexdigest() == record['sha256'], '摘录字节已变化')
    progress = {r['id']:r['progress'] for r in json.loads(raw)['facts'] if 'id' in r}
    payload = extract_bytes(pm, root, db, selection, progress)
    digest = hashlib.sha256(payload).hexdigest()
    pm.require(record['sha256'] == digest and path == RETRO_INPUTS + digest + '.json', '摘录项目或事实版本已变化')
    return dict(kind='retrospective', files={path:digest},
                incidents={r['id']:r['revision'] for r in json.loads(payload)['facts'] if 'id' in r})


def practice_check(pm, root, db, task, tasks, direction, phase):
    if task.get('intake_review_id') or coordination_only(pm,db,task):
        return
    gate = load_gate()
    state = effective_practice_stage(task, tasks)
    professions = task_professions(pm,root,db,task)
    retro = 'retrospective' in professions or (isinstance(state, dict) and state.get('role') == 'retrospective')
    if retro and task.get('review_for') and not task.get('practice_stage') and review_child(pm, task, tasks):
        return
    if retro and (state or phase != 'planning'):
        retro_role(pm, db, task, state)
        pm.require(task['id'] not in direction, '复盘不得借用方向样本')
    if task['id'] in direction:
        record=direction[task['id']]
        gate.tone.practice.intake.check(root,dict(role='product',current='P-1',scope=[record['id']],
                                                intake_basis=record.get('intake_basis')))
        return
    governed = {reg['id'] for reg in pm.team.registries(pm, root).values()
                if reg.get('framework_requirements') or reg.get('delivery_requirements')}
    inherited = state is not None and not task.get('practice_stage')
    if state is None:
        if phase != 'planning' and task.get('kind') in {'work','stage'}:
            sandbox_run = phase in {'entry','start'} and any(
                run.get('admission_expert') and run['task_id'] == task['id'] and run['state'] in pm.platform.ACTIVE
                for run in pm.integrity.records(db, 'launch').values())
            pm.require(sandbox_run or not professions & governed,
                       'record the professional practice stage and current prerequisites')
        return
    pm.require(isinstance(state, dict) and set(state) <= {'role', 'current', 'scope', 'practice_scope', 'tone_contract',
                                                          'practice_evidence', 'upstream', 'upstream_bundle', 'implementation_handoff', 'delivery_kind', 'intake_basis'},
               'practice_stage must contain the professional stage and its current prerequisite records')
    role, current = state['role'], state['current']
    pm.require(current in gate.STAGES.get(role, [])[:-1], 'practice_stage must name a registered professional stage')
    stage_profession, requirements = gate.framework(root, role, current)
    pm.require(professions & governed <= {stage_profession},
               'practice_stage must match the assigned and executing professions')
    scope = state.get('scope')
    pm.require(pm.strings(scope) and scope and len(scope) == len(set(scope)), 'practice_stage needs a unique workflow scope')
    if role=='design' and current=='D-4':
        pm.require(not state.get('practice_scope') or set(state['practice_scope'])==set(scope),
                   'D-4 practice_scope must match the assigned scope before dispatch')
    if phase == 'planning':
        return
    if task['state'] == 'done' and task.get('practice_receipt'):
        receipt = task['practice_receipt']
        snapshot, _ = gate.tone.evidence.use_bundle(root, receipt['bundle'], 'delivery', 'intake')
        frozen = json.loads(gate.checked_file(snapshot, receipt['state_path']).read_text())
        gate.check(snapshot, frozen, registry_root=root, seal=False)
        return
    intake_context = {'inputs': gate.tone.practice.intake.business_inputs(dict(task, practice_stage=state))} if phase in {'entry','start'} else None
    historical=direction_scope_review(pm,root,db,task,state) if task['state']=='done' else None
    if historical:
        task['_direction_scope_review']=historical
        gate.check_entry(root,dict(state,tone_contract=historical['current_contract']),runtime_task_id=task['id'],task_context=intake_context)
        return
    gate.check_entry(root, state,runtime_task_id=task['id'],task_context=intake_context)
    increment = increment_context(pm,root,db,task,tasks,phase)
    if phase != 'complete':
        return
    ref = task.get('practice_completion')
    parent=tasks.get(task.get('parent'),{})
    implementation_child=(parent.get('practice_stage') or {}).get('current')=='E-3.2' and not review_child(pm,task,tasks)
    if retro:
        pm.require(ref and ref in task['evidence'], 'R-1 须交回本版 practice_completion')
    if implementation_child and not increment and not ref:
        return  # Later implementation items consume the first increment's receipt.
    if not ref and not requirements.get('complete') and task.get('kind') != 'stage' and not increment:
        return     # Finishing a work item does not advance its entire professional stage.
    pm.require(pm.nonempty(ref) and ref in task['evidence'],
               'hand over the current practice stage completion record')
    completed = json.loads(gate.checked_file(root, ref).read_text(encoding='utf-8'))
    pm.require(all(completed.get(key) == state.get(key) for key in ('role', 'current', 'scope', 'practice_scope')),
               'practice stage completion must match the dispatched stage and scope')
    pm.require(not state.get('tone_contract') or completed.get('tone_contract') == state['tone_contract'],
               'practice stage completion must use the dispatched tone contract')
    if 'intake_basis' in requirements.get('entry',[]):
        completed = completion_intake(gate, root, state, completed)
    context=completion_context(pm,root,db,task,tasks,ref)
    if increment:context['increment_review']=True
    checked = gate.check(root, completed, registry_root=root,task_context=context)
    if retro:
        _, sealed = gate.tone.evidence.verify_bundle(root, checked['review_bundle'])
        approval = sealed['context']['confirmation_receipt']
        pm.require(approval and approval == (task.get('human_review') or {}).get('review_receipt'),
                   '复盘阶段与任务须引用同一展示和人答')
        task['_retrospective'] = checked['delivery']['completed'][0]['result']
    task['practice_receipt'] = {'bundle':checked['review_bundle'], 'state_path':checked['upstream_state'],
                                'tone_contract':completed.get('tone_contract'), 'increment_review':bool(checked.get('increment_review'))}


def completion_intake(gate, root, dispatched, completed):
    """PM derives a completion permit without changing the worker's handed file."""
    intake = gate.tone.practice.intake
    prior = intake.check(root, dispatched)['request']
    supplied = intake.check(root, completed)['request']
    if {k:v for k,v in prior.items() if k != 'outputs'} != {k:v for k,v in supplied.items() if k != 'outputs'}:
        raise ValueError('intake_basis: completion replaced dispatched input basis')
    if intake.refs(root, supplied['outputs']) == intake.refs(root, completed['artifacts']):
        return completed
    # Only the unchanged dispatch permit may be refreshed by the controller.
    intake.require(completed['intake_basis'] == dispatched['intake_basis'],
                   'completion permit must bind the current output version')
    reference = intake.record(root, dict(prior, outputs=completed['artifacts']))
    return dict(completed, intake_basis=reference)


class InstalledRules(Mapping):
    """Receipt entries. A path is checked on disk each time it is used; one that fails counts as unregistered."""

    def __init__(self, files, safe):
        self.files, self.safe = files, safe

    def __getitem__(self, path):
        if path not in self.files or not self.safe(path):
            raise KeyError(path)
        return self.files[path]

    def __iter__(self):
        return filter(self.safe, self.files)

    def __len__(self):
        return sum(1 for _ in self)


def installed_rules(pm, root):
    receipt=pm.local(root,'management/install-receipt.json')
    if receipt.is_file():
        data=json.loads(receipt.read_text(encoding='utf-8'))
        managed=data.get('managed')
        if isinstance(managed,dict) and isinstance(managed.get('files'),list):
            dirs=managed.get('skills_dirs')
            prefixes=['matrix/']
            for directory in dirs if isinstance(dirs,list) else []:
                if isinstance(directory,str) and len(directory.split('/'))==2 and all(
                        part not in ('','.','..') for part in directory.split('/')):
                    prefixes.append(directory+'/')
            prefixes=tuple(prefixes)

            def safe_rule(path):
                if not path.startswith(prefixes) or any(c in path for c in ('\\', ':', '\x00')):
                    return False
                if any(part in ('', '.', '..') for part in path.split('/')):
                    return False
                try:
                    target = pm.local(root, path)
                    return target.is_file() and target.stat().st_nlink == 1
                except (ValueError, OSError, RuntimeError):
                    return False

            return InstalledRules({row['path']:row['sha256'] for row in managed['files'] if isinstance(row,dict)
                                   and isinstance(row.get('path'),str)
                                   and isinstance(row.get('sha256'),str) and row['sha256']}, safe_rule)
        skills=data.get('skills_dir','.agents/skills').rstrip('/')+'/'
        return {row['path']:row['after'] for row in data.get('written',[]) if isinstance(row,dict)
                and isinstance(row.get('path'),str) and row['path'].startswith(('matrix/',skills)) and row.get('after')}
    manifest=pm.team.KIT/'MANIFEST.json'
    if manifest.is_file():
        return json.loads(manifest.read_text(encoding='utf-8')).get('files',{})
    return {}


def canonical_input(value):
    path=Path(value.removeprefix('project:')).as_posix()
    return path+'/' if value.endswith('/') and path != '.' else path


def within_output(path, outputs):
    path = canonical_input(path)
    return any(path == name or name.endswith('/') and path.startswith(name)
               for name in map(canonical_input, outputs))


def coordination_only(pm,db,task):
    return task.get('kind')=='coordination' or (task.get('kind')=='stage' and task['owner']==pm.config(db)['pm_actor'] and
        not task.get('executor') and not task.get('practice_stage') and task.get('outputs') and
        all(name.startswith('management/') for name in task['outputs']))


def governed(pm,root,db,task):
    return bool(task_professions(pm,root,db,task) or any(task.get(key) for key in FIELDS) or task.get('kind','work') in {'work','stage'})


def review_child(pm, task, tasks):
    """A declared independent inspection cannot deliver the parent's implementation."""
    target=task.get('review_for')
    if not target:return False
    parent=tasks.get(task.get('parent'),{})
    pm.require(target==parent.get('id'), 'review_for must name the managed parent')
    producers={parent.get('owner'),parent.get('executor')}-{None}
    pm.require(not producers & {task.get('owner'),task.get('executor')}, 'review child must be independent of the parent producers')
    outputs=task.get('outputs',[])
    ancestors=[];ancestor=parent;seen=set()
    while ancestor and ancestor.get('id') not in seen:
        seen.add(ancestor['id']);ancestors.extend(ancestor.get('outputs',[]))
        ancestor=tasks.get(ancestor.get('parent'),{})
    pm.require(outputs and all(not name.endswith('/') and Path(name).suffix.lower() in {'.json','.md','.txt'} and
               not within_output(name,[*parent.get('inputs',[]),*ancestors]) for name in outputs),
               'review child outputs must be separate inspection records, never ancestor declared outputs')
    return True


def increment_context(pm,root,db,task,tasks,phase):
    state=task.get('practice_stage') or tasks.get(task.get('parent'),{}).get('practice_stage') or {}
    explicit=task.get('first_increment',False) or state.get('delivery_kind')=='first_operable_increment'
    parent=tasks.get(task.get('parent'),{})
    impl=(parent.get('practice_stage') or {}).get('current')=='E-3.2' and not review_child(pm,task,tasks)
    if not impl:return bool(explicit)
    siblings=[row for row in tasks.values() if row.get('parent')==parent['id'] and row.get('kind','work')=='work'
              and row.get('state') not in {'cancelled','deprecated'} and not review_child(pm,row,tasks)]
    # A registered child is not an increment until it actually starts or closes.
    active=[row for row in siblings if row.get('state') in {'running','waiting_review','done'} or row.get('input_provenance')]
    first=next((row for row in active if row.get('first_increment')),active[0] if active else task)
    if first['id']!=task['id'] and phase != 'planning':
        receipt=first.get('practice_receipt',{})
        pm.require(pm.effective_done(first,tasks) and receipt.get('increment_review'),
                   'complete the first actual increment and its fit/D6 receipt before subsequent implementation starts')
        gate=load_gate();view,_=gate.tone.evidence.use_bundle(root,receipt['bundle'], 'intake')
        frozen=json.loads(gate.checked_file(view,receipt['state_path']).read_text())
        checked=gate.check(view,frozen,registry_root=root,seal=False)
        pm.require(checked.get('increment_review'), 'first increment receipt must retain the increment review')
    return bool(explicit or first['id']==task['id'])


def planning_only(pm,db,task):
    """Trusted history, not a caller-controlled state, identifies an undispatched plan."""
    db = pm.integrity._ledger.as_session(db)
    if task.get('state') != 'planned' or task.get('input_receipt') or task.get('input_provenance'):
        return False
    if task.get('evidence') or task.get('review') or task.get('human_review'):
        return False
    tid=task['id']
    if any(row.get('task_id') == tid or tid in row.get('task_ids', [])
           for row in pm.integrity.records(db,'launch').values()):
        return False
    for row in db.fetch_all('tasks.task_changes', tid):
        for raw in row:
            previous=json.loads(raw) if raw else {}
            if previous and (previous.get('state') != 'planned' or previous.get('input_receipt') or
                             previous.get('input_provenance') or previous.get('evidence')):
                return False
    return True


def checker_boundary(pm,root,db,task,instances,creator):
    config=pm.team.read(pm,root,pm.team.CONFIG)[0] if pm.local(root,pm.team.CONFIG).is_file() else {}
    confirmed=pm.integrity.records(db,'instance_config')
    active=[row for row in instances.values() if row.get('active',True)]
    single=bool(confirmed and len(active)==1 and sum(row.get('count',0) for row in config.get('entries',[]))==1)
    pm.require(task['checker'] in instances and instances[task['checker']].get('active',True), 'registered active professional checker required')
    pm.require(single or task['checker'] not in {task['owner'],task.get('executor'),creator},
               'managed production requires a checker independent of creator, owner and executor')


def task_boundary(pm,root,db,task,tasks,creator=None,phase='entry'):
    instances=pm.integrity.records(db,'instance');cfg=pm.config(db)
    creator=creator or task.get('created_by')
    inspection=review_child(pm,task,tasks)
    parent=tasks.get(task.get('parent'),{})
    if parent and governed(pm,root,db,parent):
        pm.require(set(parent.get('admitted_inputs',[]))<=set(task.get('admitted_inputs',[])) and
                   set(parent.get('inputs',[]))<=set(task.get('inputs',[])), 'managed children must retain the parent admitted business inputs')
        pm.require(not parent.get('stage_transition') or task.get('stage_transition'), 'managed children retain upstream human confirmation')
        pm.require(inspection or not parent.get('practice_stage') or effective_practice_stage(task, tasks)==parent['practice_stage'],
                   'managed implementation children must preserve the dispatched parent stage')
    if task.get('kind')=='coordination':
        pm.require(task['owner'] in {cfg['pm_actor'],cfg.get('frontdesk_actor')} and not task.get('executor'),
                   'coordination has a PM/frontdesk owner and no production executor')
        pm.require(all(path.startswith('management/') for path in task.get('outputs',[])), 'coordination writes management records only')
        return
    if task.get('kind')=='stage' and task['owner']==cfg['pm_actor'] and not task.get('executor'):
        return
    if task.get('kind')=='rule_maintenance':
        rules=installed_rules(pm,root)
        pm.require(task.get('inputs') and set(task['inputs'])<=set(rules) and task.get('outputs') and
                   set(task['outputs'])<=set(rules), 'rule maintenance is limited to existing frozen installed rule files')
    if phase == 'planning' and planning_only(pm,db,task):
        pm.require(task.get('executor') is None or task['executor'] in instances,
                   'register the actual executor or use null for an unassigned plan')
        if task.get('executor') in instances and (task['checker'] in instances or task['checker']==creator):
            checker_boundary(pm,root,db,task,instances,creator)
        return
    pm.require(all(iid in instances and instances[iid].get('active',True) for iid in
                   {task['owner'],task.get('executor')} - {None,cfg['pm_actor']}), 'register the actual owner and executor before production dispatch')
    if phase == 'start':
        pm.require(task.get('executor') in instances and instances[task['executor']].get('active',True),
                   'registered active production executor required')
    pm.require(task['owner']!=cfg['pm_actor'] or task.get('executor') in instances,
               'PM production work needs a registered professional executor; use coordination for PM-only records')
    checker_boundary(pm,root,db,task,instances,creator)


def use_admission(root, db, record):
    evidence = load_gate().tone.evidence
    reference = record.get('stage_receipt') or record.get('bundle') or record.get('confirmation_receipt')
    evidence.use_record(root, 'input_admission', record['id'], record, reference)
    receipt = (record.get('confirmation') or {}).get('review_receipt')
    if receipt and evidence.consumption(root).impact:
        _, manifest = evidence.verify_bundle(root, receipt)
        evidence.use_answer(root, manifest['context'], receipt, db=db, purposes=('intake',))


def semantic_basis(pm,root,db,before,after,cmd,applying=None):
    changes=cmd.get('changes') or {}
    if not set(changes)&{'title','goal','next_action','inputs','outputs','criteria','source','direction'}:return
    ids=cmd.get('admission_basis',[]) or changes.get('admitted_inputs',[])
    records=pm.integrity.records(db,'input_admission');latest=ref_latest(records)
    if applying:
        change=pm.integrity.records(db,'change').get(applying,{})
        ids=list(dict.fromkeys([*ids,*[r['id'] for r in records.values() if r.get('path')==change.get('source') and r.get('sha256')==change.get('source_sha256')]]))
        needed=task_professions(pm,root,db,before)
        instances=pm.integrity.records(db,'instance')
        reviewed={instances[p].get('profession') for p,a in change.get('assessments',{}).items()
                  if p in instances and instances[p].get('active') and instances[p].get('master') and a.get('decision') in {'impacted','no_impact'}}
        pm.require(needed<=reviewed, 'change plan needs the affected professional masters assessment')
    pm.require(pm.strings(ids) and ids,'semantic production changes require an explicit currently admitted source basis')
    for key in ids:
        rec=records.get(key,{})
        pm.require(rec.get('state')=='admitted' and latest.get(rec.get('source_id'),{}).get('id')==key and
                   pm.integrity.file_hash(pm,root,rec['path'])==rec['sha256'], 'semantic source basis must be current and admitted')
        use_admission(root, db, rec)
    pm.require(set(ids)<=set(after.get('admitted_inputs',[])) and all(records[key]['path'] in after.get('inputs',[]) for key in ids),
               'bind the admitted change source and its path to the resulting task')


def qa_release_input(pm,root,db,task,up,files,gate,state,receipt):
    """Q-4 evidence may feed E-4.1; it never supplies a release decision."""
    entry=task.get('practice_stage') or {}
    if entry.get('role')!='release' or entry.get('current')!='E-4.1':return None
    if state.get('role')!='quality' or state.get('current')!='Q-4':return None
    ref=state.get('delivery_records',{}).get('acceptance_package')
    pm.require(isinstance(ref,dict) and files=={ref.get('path'):ref.get('sha256')},
               'QA handoff to E-4.1 is limited to the Q-4 acceptance package')
    instances=pm.integrity.records(db,'instance')
    delivery=gate.tone.practice.delivery
    package=delivery.checked_record(root,ref,'acceptance_package')
    for iid in {up.get('owner'),package.get('trial',{}).get('author')}:
        pm.team.experts.qa_handoff_entry(pm,root,instances.get(iid,{}))
    delivery.candidate(root,package.get('candidate'),'implementation')
    pm.require(receipt and up.get('practice_receipt')==receipt,'QA handoff needs the actual task completion receipt')
    delivery.qa_completion(root,dict(acceptance_package=ref,qa_completion={
        key:receipt[key] for key in ('bundle','state_path')}),package,root)
    return receipt['bundle']


def connected_direction(pm, root, db, task):
    """Return an explicit connection only for its permitted continuation stage."""
    state = task.get('practice_stage') or {}
    contract = state.get('tone_contract')
    if not contract:return None
    tone = load_gate().tone
    data = tone.read(root, contract['path'])
    receipt = data.get('confirmation', {}).get('review_receipt')
    records = pm.integrity.records(db, 'p1_connection')
    if not any(row.get('confirmation_receipt') == receipt for row in records.values()):return None
    source = tone.evidence.adopt_direction(root, db, receipt)
    if source['source_kind'] != 'p1_connection':return None
    if state.get('role') != 'design':return None
    pm.require(state.get('current') in source['scope'], 'content_changed: stage outside connection scope')
    pm.require(set(state.get('scope', [])) <= set(source['activity_scope']), 'content_changed: continuation outside confirmed scope')
    return source


def connection_files(pm, root, source, files):
    approved = dict(source['parts'])
    approved[source['tone_contract']] = pm.integrity.file_hash(pm, root, source['tone_contract'])
    pm.require(all(approved.get(name) == sha for name, sha in files.items()), 'content_changed: connection does not cover consumed handoff')


def upstream_confirmation(pm,root,db,task,up,files,phase):
    if up.get('kind')=='rule_maintenance':
        pm.require(set(files)<=set(installed_rules(pm,root)), 'rule maintenance can supply only installed rule paths')
        return None
    connection = pm.integrity.records(db, 'p1_connection').get(up.get('id'))
    if connection:
        pm.require((task.get('practice_stage') or {}).get('role') == 'design'
                   and 'code-engineering' not in task_professions(pm,root,db,task),
                   'complete and confirm the product flow before engineering; connection is not a complete baseline')
        source = connected_direction(pm, root, db, task)
        pm.require(source and source['id'] == connection['id'], 'receipt_unregistered: wrong connected source')
        connection_files(pm, root, source, files)
        return source['confirmation_receipt']
    source=task_professions(pm,root,db,up);target=task_professions(pm,root,db,task)
    if not source or source & target:return None
    if phase=='planning':return None
    if source == {'product'}:
        covered, resume = resume_covered(pm, root, db, task, files)
        files = {p: sha for p, sha in files.items() if p not in covered}
        if covered and not files:
            return resume
    directions=pm.integrity.records(db,'direction_sample')
    direction=next((record for record in directions.values()
                    if up.get('id') in [record['id'], *record.get('tasks', [])]), None)
    if direction and direction.get('closed') and 'code-engineering' not in target:
        tone=load_gate().tone
        data=tone.validate(root,tone.DEFAULT_PATH)
        pm.require(direction.get('reviewed_direction')==tone.direction_binding(tone.DEFAULT_PATH,data),
                   'direction milestone does not confirm this version')
        receipt=direction.get('confirmation_receipt')
        tone.evidence.adopt_direction(root,db,receipt)
        approved={value['path']:value['sha256'] for value in data['parts'].values()}
        approved[tone.DEFAULT_PATH]=pm.integrity.file_hash(pm,root,tone.DEFAULT_PATH)
        pm.require(all(approved.get(name)==sha for name,sha in files.items()), 'direction confirmation must cover the consumed handoff')
        return receipt
    gate=load_gate();receipt=up.get('practice_receipt') or (up.get('input_receipt') if not task.get('stage_transition') else None)
    state_ref=task.get('stage_transition') or up.get('stage_transition')
    if receipt:
        view,_=gate.tone.evidence.use_bundle(root,receipt['bundle'], 'intake')
        state=json.loads(gate.checked_file(view,receipt['state_path']).read_text())
    else:
        pm.require(pm.nonempty(state_ref),'cross-profession handoff needs the upstream human-review stage receipt')
        view=root;state=json.loads(gate.checked_file(root,state_ref).read_text())
    qa_bundle=qa_release_input(pm,root,db,task,up,files,gate,state,receipt)
    if qa_bundle:return qa_bundle
    pm.require(state.get('current') in gate.REVIEW.get(state.get('role'),set()) and not state.get('delegated_decision'),
               'cross-profession handoff requires effective upstream human confirmation')
    if 'product' in source and 'code-engineering' in target:
        pm.require(state.get('role')=='product' and state.get('next')=='complete','complete and confirm the product flow before engineering')
    checked=gate.check(view,state,registry_root=root,seal=False)
    approved={r['path']:r['sha256'] for r in state['artifacts']}
    pm.require(all(approved.get(name)==digest for name,digest in files.items()), 'upstream human confirmation must cover the consumed handoff versions')
    return checked.get('review_bundle') or (receipt or {}).get('bundle')


def source_kind_allowed(pm,root,task,path):
    return task.get('kind')!='coordination' and (task.get('kind')!='rule_maintenance' or path in installed_rules(pm,root))


def current_handover(pm,root,db,tasks,path,upstream):
    """Choose a completed source by dependency lineage, never by live bytes alone."""
    actual_names={pm.descendant_ref(root, path, p) for p in pm.local(root,path).rglob('*') if p.is_file()} if path.endswith('/') else {path}
    candidates={}
    for up in upstream:
        if (not up or not source_kind_allowed(pm,root,up,path) or up.get('intake_review_id')
                or not pm.effective_done(up,tasks) or not task_professions(pm,root,db,up)
                or not within_output(path,up.get('outputs',[]))):continue
        files={name:sha for name,sha in up.get('handed_output_sha256',{}).items()
               if name==path or path.endswith('/') and name.startswith(path)}
        # A composed directory may need partial handovers from several tasks.
        # Do not mistake an older complete listing for its current sole source.
        if files and actual_names<=set(files) and (not path.endswith('/') or
                all(pm.integrity.file_hash(pm,root,name)==sha for name,sha in files.items())):
            candidates[up['id']]=up
    superseded=set()
    for up in candidates.values():
        pending=[up.get('parent'),*up.get('dependencies',[])];seen=set()
        while pending:
            tid=pending.pop()
            if not tid or tid in seen:continue
            seen.add(tid);ancestor=tasks.get(tid,{})
            if tid in candidates:superseded.add(tid)
            pending.extend([ancestor.get('parent'),*ancestor.get('dependencies',[])])
    selected=[up for tid,up in candidates.items() if tid not in superseded]
    pm.require(len(selected)<=1,'PM: select one source for multiple unrelated upstream handovers: '+path+' ('+', '.join(sorted(up['id'] for up in selected))+')')
    return selected[0] if selected else None


def direction_scope_review(pm,root,db,task,state):
    saved=task.get('input_provenance')
    if not saved or not state.get('tone_contract'):return None
    tone=load_gate().tone
    if tone.evidence.ref(root,tone.DEFAULT_PATH)['sha256']==state['tone_contract'].get('sha256'):return None
    _,bundle=tone.evidence.use_bundle(root,saved['bundle'], 'intake')
    context=bundle['context'];old=context.get('direction')
    if not old:return None
    pm.require(context.get('task_id')==task['id'],'frozen direction belongs to another task')
    pm.require(old['stage']==state,'historical dispatched stage changed; recheck the task')
    current_ref=dict(tone.evidence.ref(root,tone.DEFAULT_PATH),version=tone.read(root,tone.DEFAULT_PATH)['version'])
    if old['stage']['tone_contract']==current_ref:return None
    view,_=tone.evidence.verify_registered_bundle(root,old['display_bundle'])
    tone.evidence.use_bundle(root, old['display_bundle'], 'display')
    before=tone.validate(view,old['draft'],confirmed=False,registry_root=root,_pending_human=True)
    binding = tone.evidence.verify_human_receipt(root,old['receipt'],
        direction_sha256=tone.direction_binding(tone.DEFAULT_PATH,before)['direction_sha256'],authority_db=db)
    tone.evidence.use_answer(root, binding, old['receipt'], db=db, purposes=('tone',))
    current=tone.confirmed_contract(root,current_ref,registry_root=root)
    selected=state.get('practice_scope') or state['scope']
    before_hash=tone.direction_scope_digest(view,before,selected)
    pm.require(before_hash==tone.direction_scope_digest(root,current,selected),
               'confirmed direction changed the reviewed activity scope or shared direction meaning')
    return dict(scope=selected,semantic_sha256=before_hash,previous_contract=old['stage']['tone_contract'],
                current_contract=current_ref,source_task=old['source_task'],source_revision=old['source_revision'],
                reason='Completed task scope and shared direction are unchanged; retain the previously approved work.')


def freeze_direction_context(pm,root,db,task,tasks):
    state=task.get('practice_stage') or tasks.get(task.get('parent'),{}).get('practice_stage')
    if not state or not state.get('tone_contract'):return None
    tone=load_gate().tone;data=tone.read(root,state['tone_contract']['path'])
    receipt=data['confirmation']['review_receipt']
    direction=tone.evidence.adopt_direction(root,db,receipt)
    tone.confirmed_contract(root,state['tone_contract'],registry_root=root)
    if direction['source_kind']=='p1_connection':
        pm.require(set(state.get('scope', [])) <= set(direction['activity_scope']),
                   'content_changed: dispatched direction outside confirmed scope')
        return dict(stage=state,receipt=receipt,display_bundle=receipt,
                    draft=direction['tone_contract'],source_task=direction['id'],
                    source_revision=tone.evidence.digest({k:v for k,v in direction.items() if k!='source_kind'}))
    attention=pm.integrity.records(db,'human_attention')[direction['confirmation_attention_id']]
    tone.evidence.verify_registered_bundle(root,attention['display_bundle'])
    tone.evidence.use_bundle(root, attention['display_bundle'], 'display')
    return dict(stage=state,receipt=receipt,display_bundle=attention['display_bundle'],
                draft=direction['outputs']['compose'],source_task=direction['id'],
                source_revision=tasks[direction['id']]['work_revision'])


def input_snapshot(pm,root,db,task,tasks=None,phase='entry',upstream=()):
    saved=task.get('input_provenance')
    if not saved:return None
    gate=load_gate();view,bundle=gate.tone.evidence.use_bundle(root,saved['bundle'], 'intake')
    context=bundle['context']
    pm.require(context.get('task_id')==task['id'], 'frozen dispatch inputs belong to another task')
    context=json.loads(json.dumps(context))
    retained={canonical_input(path) for path in task.get('inputs',[])}
    if task.get('kind')=='rule_maintenance' and 'outputs' in context:
        retained.update(canonical_input(path) for path in task.get('outputs',[]))
    context['sources']={path:source for path,source in context['sources'].items() if path in retained}
    for name, source in context['sources'].items():
        if source.get('kind') == 'retrospective' and not (phase == 'entry' and task['state'] == 'done'):
            pm.require(extract_source(pm, root, db, task, name, effective_practice_stage(task, tasks or {})) == source,
                       '启动冻结的复盘事实不符')
    context['inputs']=task.get('inputs',[])
    context['files']={name:sha for source in context['sources'].values() for name,sha in source['files'].items()}
    # An authorized reopen may consume a newly completed upstream revision. Never
    # refresh from live bytes alone, and never change a running task's input contract.
    if tasks and (phase == 'start' or task.get('state') not in {'running','done'} and phase in {'entry','planning'}):
        context=json.loads(json.dumps(context))
        reachable=set();pending=[task.get('parent'),*task.get('dependencies',[])]
        while pending:
            tid=pending.pop()
            if not tid or tid in reachable:continue
            reachable.add(tid);up=tasks.get(tid,{})
            pending.extend([up.get('parent'),*up.get('dependencies',[])])
        for path, source in list(context['sources'].items()):
            if source.get('kind') == 'p1_connection':
                current = connected_direction(pm, root, db, task)
                pm.require(current and current['id'] == source['connection_id'], 'receipt_unregistered: disconnected dispatch source')
                connection_files(pm, root, current, source['files'])
                continue
            if source.get('kind') == 'retrospective':
                continue
            if source.get('kind') == 'installed_rule':
                pm.require(task.get('kind') == 'rule_maintenance' and path in installed_rules(pm,root),
                           'installed-rule snapshot is only valid for declared rule maintenance')
                continue
            origins=source.get('origins', [source])
            selected=current_handover(pm,root,db,tasks,path,upstream)
            changed_source=selected and {origin.get('task_id') for origin in origins}!={selected['id']}
            if changed_source or any(origin.get('task_id') not in reachable for origin in origins):
                # A manager may replace an already-consumed upstream task with a
                # successor. Re-resolve that input through normal admission; a
                # retained path or a transitive predecessor must not pin the old source.
                own=dict(task.get('handed_output_sha256',{}),**task.get('submitted_output_sha256',{}))
                evolved=[name for name,sha in source['files'].items()
                         if within_output(name,task.get('outputs',[])) and name in own and own[name]!=sha]
                pm.require(not evolved,'evolved input changed upstream; merge the prior work before rebinding: '+', '.join(evolved))
                del context['sources'][path]
                continue
            refreshed=[]
            for origin in origins:
                up=tasks.get(origin.get('task_id'), {})
                if up and pm.effective_done(up,tasks) and up.get('work_revision',0)>origin.get('work_revision',0):
                    files={name:sha for name,sha in up.get('handed_output_sha256',{}).items()
                           if name==path or path.endswith('/') and name.startswith(path)}
                    pm.require(files and all(pm.integrity.file_hash(pm,root,name)==sha for name,sha in files.items()),
                               'reworked input differs from its latest trusted handover: '+path)
                    refreshed.append(dict(task_id=up['id'],work_revision=up['work_revision'],files=files))
                else:refreshed.append(origin)
            source['files']={name:sha for origin in refreshed for name,sha in origin['files'].items()}
            if 'origins' in source:source['origins']=refreshed
            else:source.update(refreshed[0])
        context['files']={name:sha for row in context['sources'].values() for name,sha in row['files'].items()}
    for source in context['sources'].values():
        if source.get('kind') == 'p1_connection':
            current = connected_direction(pm, root, db, task)
            pm.require(current and current['id'] == source['connection_id'], 'receipt_unregistered: disconnected dispatch source')
            connection_files(pm, root, current, source['files'])
    for path,digest in context['files'].items():
        if not within_output(path,task.get('outputs',[])):
            retained=task.get('_direction_scope_review')
            if (phase=='entry' and task.get('state')=='done' and retained and path==gate.tone.DEFAULT_PATH
                    and digest==retained['previous_contract']['sha256']):
                source=context['sources'].get(path,{})
                if set(source.get('files',{}))=={path} and retained['source_task'] in task.get('dependencies',[]):
                    task.setdefault('_scope_dependency_revisions',{})[retained['source_task']]=retained['source_revision']
                continue
            if (phase=='entry' and task.get('state')=='done' and path==gate.tone.DEFAULT_PATH
                    and task.get('practice_receipt') and pm.integrity.file_hash(pm,root,path)!=digest):
                receipt=task['practice_receipt'];old_root,_=gate.tone.evidence.use_stage(root,receipt['bundle'], 'tone')
                state=json.loads(gate.checked_file(old_root,receipt['state_path']).read_text())
                gate.tone.check_contract_scope(old_root,state['tone_contract'],root,scope=state['scope'],registry_root=root)
                source=context['sources'].get(path,{})
                if set(source.get('files',{}))=={path} and source.get('task_id') in task.get('dependencies',[]):
                    task.setdefault('_scope_dependency_revisions',{})[source['task_id']]=source['work_revision']
                continue
            pm.require(pm.integrity.file_hash(pm,root,path)==digest,'read-only dispatched input changed: '+path)
    return context


def freeze_input_sources(pm,root,db,task,tasks,sources):
    gate=load_gate();files={name:digest for row in sources.values() for name,digest in row['files'].items()}
    if not files:return
    previous=task.get('input_provenance');source_roots={}
    direction=freeze_direction_context(pm,root,db,task,tasks)
    if previous:
        old_view, old = gate.tone.evidence.use_bundle(root, previous['bundle'], 'intake')
        if old['context'].get('sources') == sources and old['context'].get('direction') == direction:
            return
        # Preserve already consumed input bytes when a task legitimately edits its
        # own output, while refreshing another input from a new upstream handover.
        for name,digest in files.items():
            if old['context']['files'].get(name)==digest:
                source_roots[name]=old_view
    refs=[dict(path=name,sha256=digest) for name,digest in files.items()]
    context=dict(format='matrix-input-start/1',task_id=task['id'],inputs=task.get('inputs',[]),files=files,sources=sources)
    if task.get('kind')=='rule_maintenance' and {canonical_input(p) for p in task.get('outputs',[])}<=sources.keys():
        context['outputs']=task.get('outputs',[])
    if direction:context['direction']=direction
    task['input_provenance']={'bundle':gate.tone.evidence.seal_bundle(root,refs,context,follow_refs=False,source_roots=source_roots)}


def completion_context(pm,root,db,task,tasks,completion):
    selected=[task]
    for row in tasks.values():
        if row['id']!=task['id'] and pm.team.within(row['id'],[task['id']],tasks) and pm.effective_done(row,tasks):selected.append(row)
    files={};producers={};review_files={};control_files=set();inspection_files=set();production_files=set()
    for row in selected:
        if row.get('practice_completion'):control_files.add(row['practice_completion'])
        handed=row.get('handed_output_sha256',{})
        if row['id']==task['id']:
            handed={name:pm.integrity.file_hash(pm,root,name) for name in row.get('evidence',[])
                    if name!=completion and pm.local(root,name).is_file() and within_output(name,row.get('outputs',[]))}
        (inspection_files if row.get('review_for') else production_files).update(handed)
        for name,digest in handed.items():
            if name!=completion:files[name]=digest;producers[name]=row.get('executor') or row['owner']
        review=row.get('review') or {}
        for name,digest in review.get('artifact_sha256',{}).items():
            files[name]=digest;producers[name]=review['checker'];review_files[name]=digest
    control_files.update(inspection_files-production_files)
    context=dict(task_id=task['id'],inputs=task.get('inputs', []),dispatched=task.get('practice_stage'),handed_files=files,producers=producers,review_files=review_files,control_files=sorted(control_files))
    state=json.loads(pm.local(root,completion).read_text())
    if state.get('current') in {'D-6','E-3.1','E-3.2'}:
        subjects={};subject_producers={}
        for item in state.get('artifacts',[]):
            candidates=[]
            for row in tasks.values():
                if 'code-engineering' not in task_professions(pm,root,db,row) or row.get('state') not in {'waiting_review','done'}:continue
                if not set(state['scope']) & set((row.get('practice_stage') or {}).get('scope',[])):continue
                handed=row.get('handed_output_sha256') if row['state']=='done' else row.get('submitted_output_sha256')
                if (handed or {}).get(item['path'])==item['sha256']:
                    candidates.append(row)
            if candidates:
                source=max(candidates,key=lambda row:row.get('updated_at',''))
                subjects[item['path']]=item['sha256']
                subject_producers[item['path']]=source.get('submitted_by') or source.get('executor') or source['owner']
        if subjects:
            unmatched=[item['path'] for item in state['artifacts'] if item['path'] not in subjects and files.get(item['path'])!=item['sha256']]
            pm.require(not unmatched,
                       'implementation artifacts must match a current trusted engineering handover or this task delivery: '+', '.join(unmatched))
            context.update(review_subjects=subjects,subject_producers=subject_producers,implementation=True)
    return context

def production_issues_impl(pm, root, db, task, tasks=None, phase='entry', *, creating=False):
    tasks = tasks or {}
    if phase != 'entry' or task.get('state') not in pm.TERMINAL:
        task_boundary(pm,root,db,task,tasks,phase=phase)
    if phase == 'entry' and task['state'] == 'planned':
        pm.projects.action_source(pm, db, task, tasks)
    direction_samples = pm.integrity.records(db, 'direction_sample')
    direction = {tid: record for record in direction_samples.values() for tid in [record['id'], *record.get('tasks', [])]}
    try:
        fallback=pm.direction.self_contribution(pm,root,db,task,direction_samples,phase=phase)
        if fallback:direction[task['id']]=fallback
        historical = phase == 'entry' and task['state'] in pm.TERMINAL
        if not historical or task['state'] == 'done' and task.get('practice_stage'):
            practice_check(pm, root, db, task, tasks, direction, 'complete' if historical else phase)
    except (ValueError, KeyError, OSError, TypeError, AttributeError) as error:
        return [pm.integrity.issue('practice_stage', task['id'], str(error), responsible=pm.config(db)['pm_actor'])]
    defer_missing = (phase == 'planning' and planning_only(pm,db,task) and
                     not (task.get('kind')=='stage' and task['owner']==pm.config(db)['pm_actor']
                          and not coordination_only(pm,db,task)))
    if phase == 'entry' and task.get('state') == 'done' and task.get('input_receipt'):
        try:
            if task.get('admitted_inputs') and pm.command_evidence.consumption(root).impact:
                records = pm.integrity.records(db, 'input_admission')
                for key in task['admitted_inputs']:
                    use_admission(root, db, records[key])
            receipt=task['input_receipt'];gate=load_gate()
            snapshot,_=gate.tone.evidence.use_bundle(root,receipt['bundle'], 'intake')
            frozen=json.loads(gate.checked_file(snapshot,receipt['state_path']).read_text(encoding='utf-8'))
            gate.check(snapshot,frozen,registry_root=root,seal=False)
            return []
        except (ValueError, KeyError, OSError, TypeError, AttributeError) as error:
            return [pm.integrity.issue('production_admission',task['id'],str(error),responsible=pm.config(db)['pm_actor'])]
    registered = pm.integrity.records(db, 'input_admission')
    latest = ref_latest(registered)
    ids = task.get('admitted_inputs', [])
    inputs = task.get('inputs', [])
    origin = task.get('origin') or {}
    parent = tasks.get(task.get('parent'), {})
    instances = pm.integrity.records(db, 'instance')
    professions = task_professions(pm,root,db,task)
    professional = bool(professions & pm.team.registries(pm, root).keys())
    paths = {canonical_input(path):path for path in inputs}
    input_sources={}
    requires = {path for path in paths if path in {row['path'] for row in latest.values()}}
    production=not coordination_only(pm,db,task) and task.get('kind')!='rule_maintenance'
    if production or professional and not coordination_only(pm,db,task):
        requires.update(paths)
    rule_outputs=set()
    if task.get('kind')=='rule_maintenance':
        requires.update(paths)
        rule_outputs={canonical_input(path) for path in task.get('outputs',[])}-paths.keys()
    upstream = [parent, *(tasks.get(tid, {}) for tid in task.get('dependencies', []))]
    pending = list(upstream); seen_upstream = set()
    while pending:
        source_task = pending.pop()
        if not source_task or source_task.get('id') in seen_upstream:continue
        seen_upstream.add(source_task.get('id'))
        extra = [tasks.get(key, {}) for key in source_task.get('dependencies', [])]
        upstream.extend(extra);pending.extend(extra)
    snapshot=input_snapshot(pm,root,db,task,tasks,phase,upstream) if task.get('input_provenance') else None
    if snapshot is not None and 'outputs' not in snapshot:
        rule_outputs.clear()  # Tasks already running before output freezing keep their original snapshot.
    connection = connected_direction(pm,root,db,task) if not defer_missing and production else None
    # Every professional business input needs provenance, regardless of its path or owner label.
    frozen_rules=installed_rules(pm,root)
    for path in requires | rule_outputs:
        if path.startswith(RETRO_INPUTS):
            if historical and snapshot and snapshot['sources'].get(path, {}).get('kind') == 'retrospective':
                input_sources[path] = snapshot['sources'][path]
            else:
                input_sources[path] = extract_source(pm, root, db, task, path, effective_practice_stage(task, tasks))
            requires.discard(path)
            continue
        trusted = False
        if snapshot and path in snapshot['sources']:
            trusted=True;input_sources[path]=snapshot['sources'][path]
        selected=current_handover(pm,root,db,tasks,path,upstream) if not trusted else None
        for up in ([selected] if selected else sorted(upstream,key=lambda row:row.get('updated_at',''),reverse=True)):
            if trusted:break
            declared = any(path == out or out.endswith('/') and path.startswith(out) for out in up.get('outputs', []))
            if not declared or not source_kind_allowed(pm,root,up,path) or up.get('intake_review_id') or not task_professions(pm,root,db,up):
                continue
            if phase == 'planning':
                trusted = True
            elif pm.effective_done(up, tasks):
                handed = up.get('handed_output_sha256', {})
                consumed={name:digest for name,digest in handed.items() if name==path or path.endswith('/') and name.startswith(path)}
                actual_files={pm.descendant_ref(root, path, file) for file in pm.local(root,path).rglob('*') if file.is_file()} if path.endswith('/') else {path}
                trusted=bool(consumed) and actual_files<=set(consumed) and all(pm.integrity.file_hash(pm,root,name)==digest for name,digest in consumed.items())
                if trusted:
                    same_direction=task['id'] in direction and up['id'] in direction and direction[task['id']]['id']==direction[up['id']]['id']
                    if not same_direction:upstream_confirmation(pm,root,db,task,up,consumed,phase)
                    input_sources[path]=dict(task_id=up['id'],work_revision=up.get('work_revision'),files=consumed)
            if trusted:
                break
        if not trusted and path.endswith('/') and phase!='planning':
            actual_names={pm.descendant_ref(root, path, p) for p in pm.local(root,path).rglob('*') if p.is_file()}
            combined={};origins=[]
            for up in upstream:
                if not up or up.get('kind') in {'coordination','rule_maintenance'} or up.get('intake_review_id') or not task_professions(pm,root,db,up) or not pm.effective_done(up,tasks) or not any(path==out or out.endswith('/') and path.startswith(out) for out in up.get('outputs',[])):continue
                consumed={name:digest for name,digest in up.get('handed_output_sha256',{}).items()
                          if name in actual_names and pm.integrity.file_hash(pm,root,name)==digest}
                if not consumed:continue
                same_direction=task['id'] in direction and up['id'] in direction and direction[task['id']]['id']==direction[up['id']]['id']
                if not same_direction:upstream_confirmation(pm,root,db,task,up,consumed,phase)
                combined.update(consumed);origins.append(dict(task_id=up['id'],work_revision=up.get('work_revision'),files=consumed))
            if actual_names and actual_names<=set(combined):
                trusted=True;input_sources[path]=dict(files=combined,origins=origins)
        if not trusted and connection:
            approved = dict(connection['parts'])
            approved[connection['tone_contract']] = pm.integrity.file_hash(pm,root,connection['tone_contract'])
            names = {pm.descendant_ref(root, path, p) for p in pm.local(root,path).rglob('*') if p.is_file()} if path.endswith('/') else {path}
            if names and names <= set(approved):
                consumed = {name:approved[name] for name in names}
                upstream_confirmation(pm,root,db,task,connection,consumed,phase)
                trusted = True
                input_sources[path] = dict(kind='p1_connection', connection_id=connection['id'], files=consumed)
        actual = pm.local(root, path)
        frozen_rule = frozen_rules.get(path)
        if frozen_rule is not None and actual.is_file() and pm.integrity.file_hash(pm,root,path) == frozen_rule:
            trusted = True
            if task.get('kind') == 'rule_maintenance':
                input_sources[path]=dict(kind='installed_rule',files={path:frozen_rule})
        if trusted:
            requires.discard(path)
            rule_outputs.discard(path)
    if not defer_missing and production and not task.get('intake_review_id') and task['id'] not in direction and task.get('kind') not in {'coordination','rule_maintenance'}:
        pm.require(ids or any(s.get('kind') == 'retrospective' for s in input_sources.values())
                   or connection and bool(input_sources) or any(source for source in upstream if source.get('kind') not in {'coordination','rule_maintenance'} and not source.get('intake_review_id') and task_professions(pm,root,db,source) and any(within_output(path,source.get('outputs',[])) for path in paths)),
                   'professional production needs an admitted business source or declared upstream handoff; installed rules alone are not business input')
    if rule_outputs and not defer_missing:
        message='规则维护输出要么是安装包原字节，要么依赖已检验的规则维护交回：'+', '.join(sorted(rule_outputs))
        return [pm.integrity.issue('production_admission',task['id'],message,responsible=pm.config(db)['pm_actor'])]
    if phase=='start' and input_sources:freeze_input_sources(pm,root,db,task,tasks,input_sources)
    requires.update(registered[i]['path'] for upstream_task in upstream for i in upstream_task.get('admitted_inputs', [])
                    if i in registered and registered[i]['path'] in paths)
    # Undispatched plans may list unresolved inputs, but every declared binding is checked below.
    if defer_missing:requires.clear()
    role = ' '.join(str(value) for value in professions if value)
    review_id = task.get('intake_review_id')
    if review_id:
        review = registered.get(review_id, {})
        outputs = task.get('outputs', [])
        try:
            if not (review.get('state') in {'reviewing','admitted'} and
                    latest[review.get('source_id', review['path'])]['id'] == review_id):
                return [pm.integrity.issue('intake_review', task['id'],
                        'PM: route the current input to its master for review. '
                        + ('Submit this input with intake_submit before this create in the same batch.'
                           if creating else 'Check the current input version and submit it with intake_submit.'),
                        responsible=pm.config(db)['pm_actor'], field='intake_review_id')]
            use_admission(root, db, review)
            reviewer_task = (task.get('owner') == review['master'] or parent.get('intake_review_id') == review_id and
                             parent.get('owner') == review['master'])
            pm.require(reviewer_task and inputs == [review['path']] and not ids and not task.get('stage_transition'),
                       'PM: the assigned master owns intake review work and its delegated review scope')
            pm.require(outputs and all(out.startswith('management/intake-reviews/') for out in outputs),
                       'intake review work may only submit review notes')
            pm.require(pm.integrity.file_hash(pm, root, review['path']) == review['sha256'], 'PM: review version changed')
        except (ValueError, KeyError, OSError, TypeError, AttributeError) as error:
            return [pm.integrity.issue('intake_review', task['id'], str(error), responsible=pm.config(db)['pm_actor'])]
        return []
    gate_ref = task.get('stage_transition')
    if not (ids or requires or gate_ref):
        return []
    try:
        pm.require(pm.strings(ids) and (ids or not requires) and len(ids)==len(set(ids)), 'PM: bind each current admitted input version')
        bound = {}
        for key in ids:
            r = registered.get(key)
            if not (r and r['state'] == 'admitted' and latest[r.get('source_id', r['path'])]['id'] == key):
                return [pm.integrity.issue('production_admission', task['id'],
                        'PM and professional master: input is not admitted or has been superseded: ' + key +
                        '. Review the current input and complete intake_admit, then create this task in a later batch with the upstream stage confirmation (stage_transition).',
                        responsible=pm.config(db)['pm_actor'], field='admitted_inputs')]
            pm.require(pm.integrity.file_hash(pm, root, r['path'])==r['sha256'], 'PM: register/review changed input '+r['path'])
            pm.require(r['path'] in paths, 'PM: include admitted path in task inputs: '+r['path'])
            use_admission(root, db, r)
            bound[r['path']] = r['sha256']
        pm.require(requires <= set(bound), 'PM: review and bind inputs: '+', '.join(sorted(requires-set(bound))))
        covered, _ = resume_covered(pm, root, db, task, bound, bindings=[registered[i] for i in ids])
        bound = {p: sha for p, sha in bound.items() if p not in covered}
        if task['id'] in direction or covered and not bound and not gate_ref:
            return []
        pm.require(pm.nonempty(gate_ref), 'PM: attach the upstream role stage transition and confirmation')
        gate = load_gate()
        state = json.loads(pm.local(root, gate_ref).read_text(encoding='utf-8'))
        pm.require(state.get('current') in gate.REVIEW.get(state.get('role'), set()), 'PM: attach an upstream human-review stage')
        pm.require(not state.get('delegated_decision'), 'PM: effective upstream human confirmation required')
        if 'code-engineering' in role and any(registered[i]['profession']=='product' for i in ids if registered[i]['path'] in bound):
            pm.require(state.get('role') == 'product' and state.get('next') == 'complete',
                       'product master: complete and confirm the product flow before engineering')
        # Admission queries validate current evidence without publishing a close.
        checked = gate.check(root, state, seal=phase == 'complete')
        if phase == 'complete':
            task['input_receipt']={'bundle':checked['review_bundle'],'state_path':checked['upstream_state']}
        artifacts = {a['path']:a['sha256'] for a in state['artifacts']}
        pm.require(all(artifacts.get(k)==v for k,v in bound.items()), 'PM: stage confirmation does not cover the admitted versions')
    except (ValueError, KeyError, OSError, TypeError, AttributeError) as error:
        return [pm.integrity.issue('production_admission', task['id'], str(error), responsible=pm.config(db)['pm_actor'])]
    return []


def production_issues(pm,root,db,task,tasks=None,phase='entry', *, creating=False):
    try:
        state = pm.command_evidence.task_maintenance(root)
        if state:
            blocked = set(state['impact']['affected_tasks'])
            ids = [task['id'], *task.get('dependencies', []), *task.get('completion_requires', [])]
            if affected := blocked.intersection(ids):
                raise ValueError(pm.command_evidence.restriction_reason(state, affected))
        tasks = pm.admission_graph(root, db, tasks)
        return production_issues_impl(pm,root,db,task,tasks,phase,creating=creating)
    except (ValueError,KeyError,OSError,TypeError,AttributeError) as error:
        return [pm.integrity.issue('production_admission',task['id'],str(error),responsible=pm.config(db)['pm_actor'])]


def submission(pm, root, task, paths, db=None):
    # Task handback is also a production boundary when no stage is attached.
    material=[name for name in paths if Path(name).parts and
              (Path(name).parts[0]=='external' or pm.local(root,name).is_file())]
    if material:load_gate().origin.check(root,material)
    if not (task.get('admitted_inputs') or task.get('intake_review_id') or task.get('practice_completion')):
        return
    outputs = task.get('outputs', [])
    gap=pm.integrity.records(db,'gap').get(task.get('gap'),{}) if db is not None else {}
    for path in paths:
        if gap.get('status')=='self' and path==pm.gap_label(gap):continue
        target = pm.local(root, path)
        pm.require(target.is_file() and any(path == out or (out.endswith('/') and path.startswith(out))
                                           for out in outputs), 'submission outside admitted task outputs: ' + path)


def git_evidence(pm, root, db, run, task, proof, records):
    grant = next(g for g in records['write_grant/1'] if g['id'] == proof['grant_id'])
    decision = pm.integrity.records(db, 'write_decision')[grant['decision']]
    for record in (run, grant, decision, records['task_acceptance/1']):
        pm.command_evidence.check_generation(root, record)
    tid = task['id']
    pm.integrity.check_stop(pm.api(), db, tid)
    generation = pm.integrity.freeze_generation(db, tid)
    version = run['versions_at_start'][tid]
    pm.require(grant['freeze_generation'] == generation and current_write_decision(
        decision, dict(task, work_revision=version['work_revision']), version, generation), '写入决定已变')
    pm.authorized(decision['person'], [tid], pm.task_map(db), pm.roster(root))
    if run['state'] in pm.platform.ACTIVE:
        live_write_grant(pm.api(), root, db, grant, run, [pm.local(root, proof['path'])])
    else:
        pm.require(load_gate().tone.practice.runtime.handed_run(db, task) == run['id'], '缺本次交回')
    return dict(task=tid, revision=version['work_revision'], run=run['id'], grant=grant['id'],
                decision=decision['id'], proof=pm.command_evidence.digest(proof))
