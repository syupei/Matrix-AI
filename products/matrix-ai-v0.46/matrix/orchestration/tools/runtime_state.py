"""One contract for runtime checkpoints, limits and safe ownership transfer.

Controllers call observe before the next tool interaction. Only per-turn context
input is a context measurement; final aggregate usage is not. At the first due
condition, checkpoint at the nearest safe point (no unresolved external write).
Adapters without observable events must report enforcement='unobserved'.
"""
import hashlib
from functools import lru_cache
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import tempfile

CONTRACT = 'runtime_accountability/1'
THRESHOLDS = dict(context_input_tokens=80000, tool_interactions_fallback=20, stage_boundary=True)
LIMITS = dict(state_card=4000, handoff=4000, short_return=1200)
REQUIRED = ('run_id', 'versions', 'authorization', 'pending', 'next', 'evidence')
BASE = 'management/runtime/checkpoints'


# Exported verbatim by the professional contract; no duplicate stage standard.
DEFINITION = dict(version=1, record=CONTRACT, submission=dict(
    version=1, phases=['entry','complete'], thresholds=THRESHOLDS, limits=LIMITS,
    checks=['actual_mode','registered_identity_and_run','child_reconciliation','checkpoint_if_continued'],
    entry='Pending launch is permitted; it is not a completed run receipt.',
    fallback='same_instance; identity label; native subagents unobserved',
    limitation='Shared writable files do not authenticate a host or exclude private subprocesses.'))


WRITE_CONTROL = {
    'task_acceptance/1': ('accepts_production_task', 'readback_before_write', 'authenticated_executor'),
    'write_grant/1': ('writes_business', 'verified_grant_before_write', 'trusted_controller'),
    'stop_certificate/1': ('affected_in_flight_writer', 'verified_termination_and_file_observation', 'host_controller'),
}


def control_requirements(writes_business):
    return {key: dict(version=1, record=key, submission=dict(trigger=trigger, check=check, authority=authority))
            for key, (trigger, check, authority) in WRITE_CONTROL.items()
            if trigger != 'writes_business' or writes_business}


@lru_cache(maxsize=1)
def load_pm():
    spec = importlib.util.spec_from_file_location('runtime_stage_pm', Path(__file__).with_name('pm_tasks.py'))
    pm = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pm)
    return pm


def handed_run(db, task):
    """Output handover can advance the task revision without changing the read inputs."""
    db = _ledger_store().as_session(db)
    for raw, after in db.fetch_all('tasks.task_history', task['id']):
        cmd = json.loads(raw)
        if cmd.get('op') == 'transition' and cmd.get('state') == 'waiting_review':
            submitted = json.loads(after)
            if submitted['work_revision'] == task['work_revision'] and cmd.get('op_via') == 'hand_over':
                return cmd.get('launch_id')
            break
    return None


def draft_artifact(pm, root, artifact):
    guard = pm.admission.load_write_guard()
    label, folder, relative = guard.ledger_evidence().root_reference(root, artifact['path'])
    path = folder / relative
    return label == 'project' and guard.draft_file(root, path)


def business_artifacts(pm, root, view, artifacts, inputs, outputs):
    guard = pm.admission.load_write_guard()
    evidence = guard.ledger_evidence()
    for artifact in artifacts:
        if draft_artifact(pm, root, artifact):
            continue
        label, folder, relative = evidence.root_reference(root, artifact['path'])
        path = folder / relative if label != 'project' else view / relative
        name = evidence.relative_reference(label, folder, path)
        if guard.scope(view, path, {}) == 'protected' or guard.scope(root, path, {}) == 'protected':
            continue
        if pm.admission.within_output(name, outputs) or not pm.admission.within_output(name, inputs):
            require(not guard.in_draft_root(root, folder / relative),
                    '成果目录里只收文稿和证据，请把它移到代码目录，拿写权后写：' + name)
            yield name, artifact['sha256']


def covers_write(pm, received, grant, proof, name, sha):
    return (pm.admission.within_output(name, grant['paths'])
            and (proof.get('run_id'), proof.get('grant_id'), proof.get('sha256')) ==
                (received['run_id'], grant['id'], sha)
            and 0 < received.get('received_at_ns', 0) <= grant.get('at_ns', 0) <= proof.get('written_at_ns', 0))


def team_write_control(pm, root, db, run_id, stage, writes_business, artifacts, view):
    db = _ledger_store().as_session(db)
    run = pm.integrity.records(db, 'launch').get(run_id, {})
    tasks = {row[0]: json.loads(row[1]) for row in db.fetch_all('tasks.tasks')}
    task = tasks.get(run.get('task_id'))
    require(task and run.get('purpose') == 'start', '缺生产任务的可信运行绑定')
    tid = task['id']
    dispatched = pm.admission.effective_practice_stage(task, tasks)
    require(not dispatched or dispatched['current'] == stage, '执行任务绑定了其他专业阶段')
    stops = []
    for change in pm.integrity.stop_records(db):
        for rid, stop in change.get('pending_stops', {}).items():
            if stop['task_id'] != tid:
                continue
            stop_ref = pm.integrity.stop_reference(change)
            require(pm.integrity.stop_proved(change, stop), '停止待核：缺少可信停工凭证')
            require(rid != run_id, '执行已冻结，旧运行不能交回')
            stops.append(dict(stop, change_id=change['id'], stop_ref=stop_ref, run_id=rid))
    require(not run.get('cancel_requested'), '执行已停止，旧运行不能交回')
    version = run.get('versions_at_start', {}).get(tid, {})
    received = pm.integrity.records(db, 'task_received').get(run_id, {})
    binding = pm.platform.binding(pm.api(), root, db, task, tasks)
    instance = run['instance']
    work_revision = run['work_revision']
    require(task['work_revision'] == work_revision or handed_run(db, task) == run_id,
            '接单回执对应的执行版本已过期')
    require(task['executor'] == instance == received.get('instance') and run.get('host_handle')
            and (received.get('run_id'), received.get('task_id'), received.get('host_handle')) ==
                (run_id, tid, run['host_handle'])
            and received.get('outcome') == 'received' and received.get('inputs') == task['inputs']
            and work_revision == version.get('work_revision') == received.get('work_revision')
            and received.get('input_sha256') == version.get('binding') == binding, '缺本任务、本版及在任执行者的真实接单回执')
    if not (run.get('runtime_owner') or {}).get('principal'):
        guard = pm.admission.load_write_guard()
        native = pm.integrity.records(db, 'native_run_binding').get(run_id)
        require(native and all(native.get(key) for key in ('host', 'session', 'transcript'))
                and guard.match_native_event(native, received), '缺实际接单的宿主会话绑定')
    records = {'task_acceptance/1': received}
    if writes_business:
        grants = []
        if db.has_table('write_grants'):
            grants = [json.loads(row[0]) for row in db.fetch_all('tasks.grants_ordered')]
        grants = [grant for grant in grants if grant.get('revoked') is False
                  and grant.get('freeze_generation') == received.get('freeze_generation')
                  and (grant['run_id'], grant['task_id'], grant['instance'], grant['work_revision'], grant['binding']) ==
                      (run_id, tid, instance, work_revision, binding)]
        proofs = pm.integrity.records(db, 'authorized_output')
        paths = list(business_artifacts(pm, root, view, artifacts, task['inputs'], task['outputs']))
        drafts = artifacts and all(draft_artifact(pm, root, artifact) for artifact in artifacts)
        require((grants or drafts) and all(any(covers_write(pm, received, grant, proofs.get(name, {}), name, sha)
                                   for grant in grants) for name, sha in paths),
                '缺覆盖本运行、本版及成果范围的写权或写后版本凭证')
        records['write_grant/1'] = grants
    if stops:
        records['stop_certificate/1'] = stops
    return records


@lru_cache(maxsize=1)
def _ledger_store():
    path = Path(__file__).with_name('ledger_store.py')
    spec = importlib.util.spec_from_file_location('runtime_state_ledger_store', path)
    store = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(store)
    return store


def check_write_control(root, state, writing_stages, runtime, *, registry_root=None, task_context=None,
                        historical=False, snapshot=None, single_assignment=None, write_artifacts=None):
    """Read a runtime obligation independently of the practice profile."""
    if historical:
        return snapshot if snapshot is not None else {}
    authority = Path(registry_root or root).resolve()
    runs = runtime['runs']
    writes_business = state['current'] in writing_stages
    artifacts = state.get('artifacts', [])
    if runs:
        pm = load_pm()
        with pm.session(authority, readonly=True) as db:
            db.begin(immediate=False)
            return team_write_control(pm, authority, db, runs[0]['id'], state['current'], writes_business,
                                      artifacts if write_artifacts is None else write_artifacts,
                                      Path(root).resolve() if write_artifacts is None else authority)
    database = authority / 'management/write-control/single.sqlite3'
    if not database.is_file() or _ledger_store().open_store(authority, 'tasks').present():
        return {}
    assignment = single_assignment
    stage = state.get('role'), state.get('current'), frozenset(state.get('scope') or ())
    with _ledger_store().open_store(authority, 'single', path=database).session(readonly=True) as db:
        db.begin(immediate=False)
        receipts = [json.loads(raw) for (raw,) in db.fetch_all('single.receipts_newest')]

        generation = load_pm().command_evidence.maintenance(authority).get('generation')
        receipts = [r for r in receipts if r.get('generation') == generation]

        def scope_matches(receipt):
            saved = receipt.get('practice_stage') or {}
            return (saved.get('role'), saved.get('current'), frozenset(saved.get('scope', ()))) == stage

        if not assignment:
            require(not any(not r.get('closed_at') for r in receipts), '须由承接的宿主会话办理阶段交回')
            require(not any(map(scope_matches, receipts)), '本次承接已交回或关闭')
            return {}
        received = next((r for r in receipts if r['run_id'] == assignment['run_id']), {})
        require(received and scope_matches(received) and received.get('outcome') == 'received'
                and all(received.get(k) == assignment[k] for k in ('host', 'session', 'transcript_path'))
                and received is next(r for r in receipts if r['task_id'] == received['task_id']),
                '缺该宿主会话、本任务及本版的真实接单回执')
        require(not received.get('handoff') and not received.get('closed_at'), '本次承接正在交回或已关闭')
        stops = [stop for (raw,) in db.fetch_all('single.stops')
                 if (stop := json.loads(raw))['task_id'] == received['task_id']]
        for stop in stops:
            require(not stop['occupied'] and stop.get('host_children') and stop.get('ended_at') and stop.get('observation'),
                    '停止待核：缺少可信停工凭证')
            require(stop['run_id'] != received['run_id'], '执行已冻结，旧运行不能交回')
        records = {'task_acceptance/1': received}
        if writes_business:
            pm = load_pm()
            drafts = artifacts and all(draft_artifact(pm, authority, artifact) for artifact in artifacts)
            require(drafts or db.has_table('write_grants'),
                    '单对话缺可信业务写权')
            grants = [g for (raw,) in (db.fetch_all('single.grants') if db.has_table('write_grants') else [])
                      if (g := json.loads(raw)).get('revoked') is False
                      and all(g.get(key) == received[key] for key in ('run_id', 'work_revision', 'host', 'session'))
                      and g.get('generation') == generation and g.get('paths') == received.get('paths')]
            paths = list(business_artifacts(pm, authority, Path(root).resolve(), artifacts, received['inputs'],
                                            received.get('paths', [])))
            require((grants or drafts) and all(any(covers_write(pm, received, g, g.get('outputs', {}).get(name, {}), name, sha)
                                       for g in grants) for name, sha in paths),
                    '单对话缺覆盖本版成果的可信业务写权或写后版本凭证')
            records['write_grant/1'] = grants
        if stops:
            records['stop_certificate/1'] = stops
        return records


def resume_single_stage(root, assignment):
    guard = load_pm().admission.load_write_guard()
    database = root / guard.SINGLE
    if not database.is_file():
        return None
    with guard.single_store(root).session(readonly=True) as db:
        db.begin(immediate=False)
        row = db.fetch_one('single.receipt', assignment['run_id'])
        receipt = json.loads(row[0]) if row else {}
        guard.ledger_evidence().check_generation(root, receipt)
        if receipt.get('handoff') == assignment['handoff'] and all(
                receipt.get(k) == assignment[k] for k in ('host', 'session', 'transcript_path')):
            require(receipt.get('closed_at') or guard.single_current_receipt(
                db, assignment['run_id'], assignment['host'], assignment['session'], allow_handoff=True),
                '正在交回的承接已冻结或换版')
            return receipt.get('handoff_result')
    return None


def close_single_stage(root, result, assignment, *, prepare=False):
    write_control = result['write_control']
    receipt = write_control.get('task_acceptance/1', {})
    if receipt.get('instance') == 'same_instance':
        guard = load_pm().admission.load_write_guard()
        saved = guard.close_single_receipt(root, receipt['run_id'], assignment['host'], assignment['session'],
                                           handoff=assignment['handoff'], prepare=prepare,
                                           expected=receipt, grants=write_control.get('write_grant/1', []),
                                           result=result)
        return saved['handoff_result']
    return result


def stage_check(root, state, *, phase='complete', registry_root=None, task_context=None, snapshot=None):
    """Derive a machine receipt from the authority, never from worker claims.

    An unhosted conversation is explicitly same_instance. In managed work the
    task/run binding selects the launch; an isolated expert view supplies its
    controller-bound author run. Entry may precede launch. Historical snapshots
    retain the actual mode at close and never acquire later authentication.
    """
    root=Path(root).resolve();authority=Path(registry_root or root).resolve()
    require(phase in ('entry','complete'), 'invalid runtime phase')
    if snapshot is not None:
        require(snapshot.get('schema')==CONTRACT, 'invalid sealed runtime receipt')
        for ref in snapshot.get('checkpoints',[]): read_bundle(authority,ref)
        return snapshot
    ctx=task_context or {}
    requested=ctx.get('runtime_run')
    receipt=dict(schema=CONTRACT, phase=phase, mode='same_instance', checker_mode='same_instance',
                 identity='label', native_subagents='unobserved', runs=[], registered_children=[], host_children=None, checkpoints=[],
                 limitation=DEFINITION['submission']['limitation'])
    if state.get('runtime_checkpoint'):
        read_bundle(authority,state['runtime_checkpoint'])
        receipt['checkpoints']=[state['runtime_checkpoint']]
    database = _ledger_store().open_store(authority, 'tasks')
    if not database.present():
        require(not requested, 'runtime: registered run required')
        return receipt
    pm = load_pm()
    with pm.session(authority,readonly=True) as db:
        records=pm.platform.launches(pm.api(),db)
        if requested:
            run=records.get(requested)
            require(run is not None and run.get('purpose')=='start', 'runtime: registered author run required')
            selected=[run]
        elif ctx.get('task_id'):
            stored=db.fetch_one('tasks.task', ctx['task_id'])
            task=json.loads(stored['data']) if stored else None
            require(task is not None, 'runtime: task registration required')
            handed = handed_run(db, task) if phase == 'complete' else None
            candidates=[r for r in records.values() if r.get('task_id')==task['id'] and r.get('purpose')=='start'
                        and (r.get('work_revision')==task['work_revision'] or r['id']==handed) and pm.platform.began(r)]
            selected=[max(candidates,key=lambda r:(r['started_at'],r['id']))] if candidates else []
        else:
            # Isolated views and direct stage checks cannot erase a recorded author.
            candidates=[]
            for run in records.values():
                if run.get('purpose')!='start' or run.get('state')=='not_started':continue
                files=(run.get('handover') or {}).get('files',{})
                if any(files.get((root/a['path']).relative_to(authority).as_posix())==a['sha256'] for a in state.get('artifacts',[]) if (root/a['path']).is_relative_to(authority)):
                    candidates.append(run)
            selected=[max(candidates,key=lambda r:(r['started_at'],r['id']))] if candidates else []
        if not selected:
            # Team coordination with no host launch remains an unhosted execution,
            # not an independent run. Dispatch does not invent a future launch.
            receipt['launch']='pending' if phase=='entry' else 'unhosted'
            return receipt
        receipt.update(mode='managed',checker_mode='registered_run',checkpoints=[])
        # Unknown host observation cannot hide registered descendants from review.
        family=[];seen=set()
        def include(run):
            require(run['id'] not in seen, 'runtime: cycle in registered run chain')
            seen.add(run['id']);family.append(run)
            for child in records.values():
                if child.get('parent_run')==run['id'] and child.get('state')!='not_started':include(child)
        for run in selected:include(run)
        observations=[]
        for run in family:
            if phase=='entry' and run.get('state')=='starting':
                observations.append(False)
                receipt['launch']='pending'
                receipt['runs'].append({k:run.get(k) for k in ('id','instance','task_id','work_revision')})
                continue
            require(run.get('state') not in ('not_started','starting') and run.get('running_at') and run.get('pid'),
                    'runtime: actual started run required')
            actual=pm.platform.reconcile(pm.api(),db,run)
            observations.append(actual['native_subagents']=='observed')
            receipt['runs'].append({k:run.get(k) for k in ('id','instance','task_id','work_revision','host_handle','parent_run','model_source','effective_model')})
            receipt['registered_children'].extend(sorted(r['id'] for r in records.values() if r.get('parent_run')==run['id'] and r.get('state')!='not_started'))
            if actual['native_subagents']=='observed':
                if receipt['host_children'] is None:receipt['host_children']=[]
                receipt['host_children'].extend(dict(row,parent_run=run['id']) for row in run.get('child_runs',[]))
            progress=telemetry(authority/'management/runtime/telemetry'/(run['id']+'.jsonl'))
            supplied=state.get('runtime_checkpoint')
            checkpoints=[supplied] if supplied else []
            if progress.get('handoff_required') and not checkpoints:
                for path in sorted((authority/BASE).glob('handoff-*/manifest.json')):
                    ref=dict(path=path.relative_to(authority).as_posix(),sha256=sha(path.read_bytes()))
                    payload=read_bundle(authority,ref)
                    if payload['run_id']==run['id']:checkpoints.append(ref)
                require(checkpoints, 'runtime: due handoff checkpoint required')
            for ref in checkpoints:
                payload=read_bundle(authority,ref)
                if progress.get('handoff_required'):
                    manifest=json.loads(evidence().file(authority,ref['path']).read_text())
                    require(manifest['kind']=='handoff' and payload.get('progress',{}).get('safe') is True
                            and set(progress['reasons']) <= set(payload.get('progress',{}).get('reasons',[])),
                            'runtime: safe due handoff evidence required')
                require(payload['run_id']==run['id'], 'runtime: checkpoint belongs to another run')
                receipt['checkpoints'].append(ref)
            journals=[]
            for path in sorted((authority/BASE).glob('transfer-*.json')):
                journal=json.loads(evidence().file(authority,path.relative_to(authority).as_posix()).read_text())
                if journal.get('new_run')==run['id']:journals.append(journal)
            predecessor=run.get('continued_from')
            if predecessor:
                require(any(j.get('old_run')==predecessor for j in journals), 'runtime: continuation lease required')
            for journal in journals:
                require(journal.get('state')=='acquired', 'runtime: continuation lease required')
                read_bundle(authority,journal['checkpoint'])
                receipt['checkpoints'].append(journal['checkpoint'])
        receipt['native_subagents']='observed' if observations and all(observations) else 'unobserved'
        if receipt['native_subagents']=='unobserved':receipt['host_children']=None
    return receipt


def evidence():
    path = Path(__file__).resolve().parents[2] / 'base/tools/review_evidence.py'
    spec = importlib.util.spec_from_file_location('runtime_evidence', path)
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    return mod


def require(ok, message):
    if not ok: raise ValueError(message)


def encode(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def sha(data):
    return hashlib.sha256(data).hexdigest()


def name(value):
    require(isinstance(value,str) and re.fullmatch(r'[A-Za-z0-9_-]{1,160}',value), 'safe runtime id required')
    return value


def due(context_input_tokens=None, tool_interactions=0, stage_boundary=False):
    require(context_input_tokens is None or type(context_input_tokens) is int and context_input_tokens >= 0, 'invalid context input')
    require(type(tool_interactions) is int and tool_interactions >= 0, 'invalid tool count')
    reasons = []
    if context_input_tokens is not None and context_input_tokens >= THRESHOLDS['context_input_tokens']:
        reasons.append('context_input_tokens')
    if context_input_tokens is None and tool_interactions >= THRESHOLDS['tool_interactions_fallback']:
        reasons.append('tool_interactions_fallback')
    if stage_boundary and THRESHOLDS['stage_boundary']: reasons.append('stage_boundary')
    return reasons


def observe(previous=None, *, context_input_tokens=None, tool_interactions=0, stage_boundary=False, safe=False, observable=True):
    """Normalized controller telemetry. Counters are cumulative within this run.
    Due is sticky until transfer; an unsafe write is reconciled before stopping.
    """
    old = previous or {}
    reasons = due(context_input_tokens, tool_interactions, stage_boundary)
    reasons = list(dict.fromkeys(old.get('reasons', []) + reasons))
    return dict(context_input_tokens=context_input_tokens, tool_interactions=tool_interactions,
                stage_boundary=stage_boundary, reasons=reasons, safe=bool(safe),
                handoff_required=bool(reasons), enforcement='observed' if observable else 'unobserved')


def write_bundle(root, kind, payload):
    """All page envelopes obey the character budget; required data is never cut.
    The compact manifest and payload hash bind every numbered page, including order.
    """
    ev = evidence()
    with ev.writing(root):
        require(isinstance(payload, dict), '缺运行交接记录')
        ev.check_generation(root, payload)
        return _write_bundle(root, kind, payload)


def _write_bundle(root, kind, payload):
    require(kind in LIMITS, 'unknown runtime document kind')
    require(isinstance(payload,dict) and all(k in payload for k in REQUIRED), 'missing runtime checkpoint fields')
    name(payload['run_id'])
    require(isinstance(payload['versions'],dict) and payload['versions'], 'authority versions required')
    raw = encode(payload); digest = sha(raw.encode())
    root = Path(root).resolve()
    directory = root / BASE / (kind+'-'+digest)
    require(directory.resolve().is_relative_to(root), 'unsafe checkpoint path')
    directory.parent.mkdir(parents=True, exist_ok=True)
    require(not any(p.is_symlink() for p in [directory.parent,*directory.parent.parents] if p != root), 'unsafe checkpoint directory')
    limit = LIMITS[kind]
    chunks=[]; offset=0
    while offset < len(raw):
        # JSON escaping can expand a chunk. Find the largest envelope that fits.
        low, high = 1, min(limit,len(raw)-offset)
        while low <= high:
            mid=(low+high)//2
            page=encode(dict(schema=CONTRACT,part=len(chunks)+1,text=raw[offset:offset+mid]))
            if len(page) <= limit: low=mid+1
            else: high=mid-1
        require(high > 0, 'page envelope exceeds limit')
        chunks.append(encode(dict(schema=CONTRACT,part=len(chunks)+1,text=raw[offset:offset+high])))
        offset += high
    manifest=dict(schema=CONTRACT,kind=kind,run_id=payload['run_id'],payload_sha256=digest,page_count=len(chunks))
    manifest_raw=encode(manifest).encode()
    temp=Path(tempfile.mkdtemp(prefix='.checkpoint-',dir=directory.parent))
    try:
        for n,chunk in enumerate(chunks,1): (temp/('%06d.json'%n)).write_text(chunk,encoding='utf-8')
        (temp/'manifest.json').write_bytes(manifest_raw)
        for stored in temp.iterdir():
            with open(stored,'rb') as stream: os.fsync(stream.fileno())
        try: temp.rename(directory)
        except OSError:
            require(directory.is_dir(), 'checkpoint publication failed')
        ref=dict(path=(directory/'manifest.json').relative_to(root).as_posix(),sha256=sha(manifest_raw))
        require(read_bundle(root,ref) == payload, 'checkpoint readback mismatch')
        descriptor=os.open(directory.parent,os.O_RDONLY)
        try: os.fsync(descriptor)
        finally: os.close(descriptor)
        return ref
    finally:
        if temp.exists(): shutil.rmtree(temp)


def read_bundle(root, ref):
    ev=evidence(); manifest_path=ev.file(root,ref['path'])
    require(sha(manifest_path.read_bytes())==ref['sha256'], 'checkpoint manifest changed')
    manifest=json.loads(manifest_path.read_text())
    require(manifest.get('schema')==CONTRACT and manifest.get('kind') in LIMITS, 'invalid runtime manifest')
    require(type(manifest.get('page_count')) is int and 0 < manifest['page_count'] <= 100000, 'invalid page count')
    parts=[]
    for n in range(1,manifest['page_count']+1):
        path=ev.file(root,(manifest_path.parent/('%06d.json'%n)).relative_to(Path(root).resolve()).as_posix())
        raw=path.read_text(); require(len(raw)<=LIMITS[manifest['kind']], 'runtime page exceeds limit')
        page=json.loads(raw);require(page.get('schema')==CONTRACT and page.get('part')==n, 'runtime page order changed')
        parts.append(page['text'])
    raw=''.join(parts)
    require(sha(raw.encode())==manifest['payload_sha256'], 'checkpoint pages changed')
    payload=json.loads(raw)
    require(all(k in payload for k in REQUIRED) and payload['run_id']==manifest['run_id'], 'invalid checkpoint payload')
    return payload


def transfer(root, ref, new_run, *, stop, alive, revoke, versions, admission_ref=None):
    """Idempotent controller-only transfer, under one lock. stop/revoke must be
    idempotent too. No lease for new_run until readback, death, revocation and a
    fresh authority read succeed. A different successor cannot steal a lease.
    """
    load_pm().command_evidence.maintenance(root)
    name(new_run); payload=read_bundle(root,ref);old=payload['run_id']
    evidence().check_generation(root, payload)
    require(new_run != old, 'fresh run required')
    expected=payload['versions']
    if admission_ref is not None:
        fresh=read_bundle(root,admission_ref)
        evidence().check_generation(root, fresh)
        require(fresh['run_id']==new_run and ref in fresh['evidence'], 'fresh admission must cite old checkpoint')
        expected=fresh['versions']
    directory=Path(root).resolve()/BASE;directory.mkdir(parents=True,exist_ok=True)
    path=directory/('transfer-'+name(old)+'.json')
    ev=evidence()
    with open(directory/('transfer-'+old+'.lock'),'a') as guard, ev.publication_lock(guard):
        journal=json.loads(path.read_text()) if path.exists() else dict(schema=CONTRACT,old_run=old,checkpoint=ref,state='prepared')
        require(journal['checkpoint']==ref, 'different checkpoint already owns transfer')
        require(journal.get('new_run',new_run)==new_run, 'successor already owns transfer')
        if journal.get('admission_ref') is not None:
            require(journal['admission_ref']==admission_ref, 'admission checkpoint changed')
        if journal['state']=='acquired':
            require(versions()==expected, 'authority versions changed')
            return journal
        def save(state):
            ev.check_generation(root, payload)
            journal['state']=state
            # Atomic replace allows recovery from every completed phase.
            tmp=path.with_suffix('.tmp')
            with open(tmp,'w') as stream:
                stream.write(encode(journal));stream.flush();os.fsync(stream.fileno())
            tmp.replace(path)
        save(journal['state'])
        if journal['state']=='prepared':
            stop(old)
            require(not alive(old), 'old run still alive; transfer waiting')
            save('stopped')
        require(not alive(old), 'old run still alive; no new lease')
        if journal['state']=='stopped': revoke(old);save('revoked')
        require(versions()==expected, 'authority versions changed')
        journal.update(new_run=new_run,admission_ref=admission_ref,admitted_versions=expected);save('acquired')
        return journal


def telemetry(path, previous=None):
    """Read only normalized events emitted by a trusted adapter, never aggregate
    input usage or worker-authored assertions. No adapter events means unknown.
    An adapter writes one JSON line after each completed tool/write boundary.
    """
    current=previous or observe(observable=False)
    if not Path(path).is_file(): return current
    for line in Path(path).read_text(encoding='utf-8',errors='replace').splitlines():
        try: event=json.loads(line)
        except ValueError: continue
        if not isinstance(event,dict) or event.get('type') != CONTRACT: continue
        current=observe(current,**{k:event[k] for k in ('context_input_tokens','tool_interactions','stage_boundary','safe') if k in event})
    return current


def short_message(root, run_id, text, versions):
    """Keep transport text bounded; the full return remains in verified pages."""
    require(isinstance(text,str), 'return message must be text')
    if len(text)<=LIMITS['short_return']: return text
    generation = evidence().maintenance(root).get('generation')
    if generation:
        pm = load_pm()
        with pm.session(root, readonly=True) as db:
            pm.command_evidence.check_generation(root, pm.integrity.records(db, 'launch').get(run_id, {}))
    ref=write_bundle(root,'short_return',dict(run_id=run_id,versions=versions,generation=generation,
        authorization='unchanged; see authoritative run binding',pending=[],next=[],evidence=[],text=text))
    return '完整交回见分页：'+encode(ref)


def before_tool(root, payload, progress):
    """Trusted adapter hook before dispatch, including reads. A due run cannot
    start another tool/write; unsafe in-flight effects must first be reconciled.
    Missing events remain unobserved, never an assertion of a hard boundary.
    """
    if not progress.get('handoff_required'):
        return dict(allow_tool=True, enforcement=progress.get('enforcement','unobserved'))
    ref=write_bundle(root,'handoff',dict(payload,progress=progress))
    return dict(allow_tool=False,checkpoint=ref,stop_ready=bool(progress.get('safe')))


def main():
    """Print/write/verify documents only. Lifecycle callbacks are controller-only."""
    import argparse
    parser=argparse.ArgumentParser(description='Generate or verify bounded runtime documents; never start a run.')
    parser.add_argument('--project',type=Path,required=True)
    parser.add_argument('--kind',choices=sorted(LIMITS),default='handoff')
    parser.add_argument('--input',type=Path,help='JSON with run_id, versions, authorization, pending, next, evidence')
    parser.add_argument('--verify',type=Path,help='JSON reference returned by a previous document generation')
    args=parser.parse_args()
    require(bool(args.input) != bool(args.verify),'exactly one of --input/--verify required')
    if args.verify:
        result=read_bundle(args.project,json.loads(args.verify.read_text()))
    else:
        result=write_bundle(args.project,args.kind,json.loads(args.input.read_text()))
    print(json.dumps(result,ensure_ascii=False,indent=2))


if __name__=='__main__':
    main()
