"""One contract for runtime checkpoints, limits and safe ownership transfer.

Controllers call observe before the next tool interaction. Only per-turn context
input is a context measurement; final aggregate usage is not. At the first due
condition, checkpoint at the nearest safe point (no unresolved external write).
Adapters without observable events must report enforcement='unobserved'.
"""
import hashlib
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
    database=authority/'management/runtime/tasks.sqlite3'
    if not database.is_file():
        require(not requested, 'runtime: registered run required')
        return receipt
    spec=importlib.util.spec_from_file_location('runtime_stage_pm',Path(__file__).with_name('pm_tasks.py'))
    pm=importlib.util.module_from_spec(spec);spec.loader.exec_module(pm)
    with pm.connect(authority,readonly=True) as db:
        records=pm.platform.launches(pm.api(),db)
        if requested:
            run=records.get(requested)
            require(run is not None and run.get('purpose')=='start', 'runtime: registered author run required')
            selected=[run]
        elif ctx.get('task_id'):
            stored=db.execute('SELECT data FROM tasks WHERE id=?',(ctx['task_id'],)).fetchone()
            task=json.loads(stored['data']) if stored else None
            require(task is not None, 'runtime: task registration required')
            candidates=[r for r in records.values() if r.get('task_id')==task['id'] and r.get('purpose')=='start'
                        and r.get('work_revision')==task['work_revision'] and r.get('state')!='not_started']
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
    require(kind in LIMITS, 'unknown runtime document kind')
    require(isinstance(payload,dict) and all(k in payload for k in REQUIRED), 'missing runtime checkpoint fields')
    name(payload['run_id'])
    require(isinstance(payload['versions'],dict) and payload['versions'], 'authority versions required')
    raw = encode(payload); digest = sha(raw.encode())
    directory = Path(root).resolve() / BASE / (kind+'-'+digest)
    require(directory.resolve().is_relative_to(Path(root).resolve()), 'unsafe checkpoint path')
    directory.parent.mkdir(parents=True, exist_ok=True)
    require(not any(p.is_symlink() for p in [directory.parent,*directory.parent.parents] if p != Path(root).resolve()), 'unsafe checkpoint directory')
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
        ref=dict(path=(directory/'manifest.json').relative_to(Path(root).resolve()).as_posix(),sha256=sha(manifest_raw))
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
    name(new_run); payload=read_bundle(root,ref);old=payload['run_id']
    require(new_run != old, 'fresh run required')
    expected=payload['versions']
    if admission_ref is not None:
        fresh=read_bundle(root,admission_ref)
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
    ref=write_bundle(root,'short_return',dict(run_id=run_id,versions=versions,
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
