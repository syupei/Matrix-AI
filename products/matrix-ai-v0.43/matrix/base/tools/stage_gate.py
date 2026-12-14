#!/usr/bin/env python3
"""Read-only stage transition validation against actual artifacts and review records."""
import argparse
import hashlib
import json
import re
import importlib.util
from datetime import datetime, timezone
from types import SimpleNamespace
from pathlib import Path

_tone_spec = importlib.util.spec_from_file_location('stage_tone_contract', Path(__file__).with_name('tone_contract.py'))
tone = importlib.util.module_from_spec(_tone_spec)
_tone_spec.loader.exec_module(tone)
_origin_spec=importlib.util.spec_from_file_location('stage_handover_origin',Path(__file__).with_name('handover_origin.py'))
origin=importlib.util.module_from_spec(_origin_spec);_origin_spec.loader.exec_module(origin)

PROFESSIONS=Path(__file__).resolve().parents[2]/'professions'

def load_flows(directory=PROFESSIONS):
    """Stage flows are declared in the profession registries; the gate holds no per-profession lists."""
    stages,review,authority,upstream,rank={},{},{},{},{}
    for f in sorted(Path(directory).glob('*/profession.json')):
        for flow in json.loads(f.read_text(encoding='utf-8')).get('stage_flows',[]):
            key=flow['key']
            if key in stages:raise ValueError('duplicate stage flow: '+key)
            stages[key]=list(flow['stages'])+['complete']
            review[key]=set(flow.get('review',[]))
            if flow.get('authority'):authority[key]=set(flow['authority'])
            if 'authority_rank' in flow:rank[key]=flow['authority_rank']
            inherited = None
            for stage in flow['stages']:
                if stage in flow.get('upstream', {}):inherited = tuple(flow['upstream'][stage])
                if stage in flow.get('upstream', {}) or flow.get('inherit_upstream') and inherited:
                    upstream[(key,stage)] = inherited
    # Upstream first: a confirmation may come from a decider of this flow or of any flow above it.
    chain=['project']+sorted(rank,key=rank.get)
    return stages,review,chain,authority,upstream

STAGES,REVIEW,CHAIN,AUTHORITY,UPSTREAM=load_flows()
ROSTER='management/people.json'

def profession_registry(root,role):
    directory = root / 'matrix/professions'
    if not directory.is_dir():
        directory = PROFESSIONS
    for path in sorted(directory.glob('*/profession.json')):
        registry = json.loads(path.read_text(encoding='utf-8'))
        if any(flow['key'] == role for flow in registry.get('stage_flows', [])):
            return registry
    raise ValueError('unknown professional flow: ' + role)


def framework(root, role, stage):
    """Read the same framework declaration used for imported expert admission."""
    registry=profession_registry(root,role)
    return registry['id'], tone.practice.stage_requirements(registry).get(stage, {})

def upstream_check(root, role, current, state, registry_root=None):
    need = UPSTREAM.get((role, current))
    if need:
        if not state.get('upstream'):
            raise ValueError('upstream review record required: %s %s' % need)
        if not state.get('upstream_bundle'):
            raise ValueError('upstream_bundle of the successful review is required')
        upstream_root, manifest = tone.evidence.stage_receipt(registry_root or root, state['upstream_bundle'])
        if manifest['context'].get('state_path') != state['upstream']:
            raise ValueError('upstream snapshot does not bind the required review state')
        up = json.loads(checked_file(upstream_root, state['upstream']).read_text())
        if state.get('tone_contract') and up.get('tone_contract'):
            tone.check_contract_scope(upstream_root, up['tone_contract'], root, state['tone_contract'], state.get('practice_scope') or state['scope'], registry_root=registry_root or root)
        if (up.get('role'), up.get('current')) != need:
            raise ValueError('upstream record is not the required review: %s %s' % need)
        try:
            check(upstream_root, up, conversation=False, registry_root=registry_root or root, seal=False)
        except (ValueError, KeyError, TypeError) as error:
            raise ValueError('upstream review not confirmed or changed: ' + str(error)) from error
    return need

def check_entry(root, state, task_context=None, runtime_task_id=None):
    root = Path(root).resolve()
    role, stage = state['role'], state['current']
    if stage not in STAGES.get(role, [])[:-1]:
        raise ValueError('dispatch must name a registered professional stage')
    profession, requirements = framework(root, role, stage)
    if 'intake_basis' in requirements.get('entry',[]):
        tone.practice.intake.check(root,state,task_context=task_context)
    upstream_check(root, role, stage, state)
    triggered = tone.check_stage(root, state, [], requirements, phase='entry', registry_root=root, task_context=task_context)
    running=tone.practice.runtime.stage_check(root,state,phase='entry',task_context=dict(task_context or {},**({'task_id':runtime_task_id} if runtime_task_id else {})))
    return {'profession': profession, 'triggered': triggered, 'runtime_accountability':running}

def framework_outputs(root, state, result, registry_root=None):
    """Files that demonstrate newly checked obligations produced by this stage."""
    _, requirements = framework(registry_root or root, state['role'], state['current'])
    completed = [row for row in result.get('framework', {}).get('triggered', [])
                 if row['requirement'] in requirements.get('complete', ()) or result.get('increment_review') and row['requirement'] in {'implementation_walkthrough','increment_fit'}]
    paths = {item['path'] for item in state['artifacts']}
    if any(row['requirement'] == 'direction_fit' for row in completed):
        direction = tone.read(root, tone.DEFAULT_PATH)
        paths.update(direction['parts'][key]['path'] for key in ('scene', 'preview', 'samples', 'practice_profile'))
        paths.update(direction['parts'][key]['path'] for key in ('screenshot', 'manual_review') if key in direction['parts'])
        paths.add(state['tone_fit_review'])
    for row in completed:
        key, scope = row['requirement'], row['scope']
        if key in {'tone_contract', 'direction_profile', 'direction_fit', 'intake_basis'}:
            continue
        ref = tone.evidence_ref(state, key, scope)
        paths.add(ref['path'])
        record = json.loads(tone.verify_ref(root, ref).read_text(encoding='utf-8'))
        paths.update(item['path'] for item in record['artifacts'])
        paths.update(record[key]['path'] for key in ('screenshot', 'manual_review') if key in record)
        paths.update(item['path'] for item in record.get('anchors', ()))
        if key=='asset_anchors':paths.update(record['comparison'][name]['path'] for name in ('review_page','scene_sample'))
    deliveries=result.get('delivery',{}).get('completed',[])
    paths.update(row['record']['path'] for row in deliveries)
    common=[dict(requirement='handover_origin',scope=scope) for scope in state['scope']] if result.get('handover_origin') else []
    runtime=[dict(requirement=tone.practice.runtime.CONTRACT,scope=scope) for scope in state['scope']] if result.get('runtime_accountability') else []
    control = [dict(requirement=key, scope=scope) for key in result.get('write_control', {})
               for scope in state['scope']]
    return completed+deliveries+common+runtime+control, paths

def digest(path):return hashlib.sha256(path.read_bytes()).hexdigest()
def checked_file(root,ref):
    return tone.evidence.file(root,ref)

def artifact_digest(root,artifacts):
    if not artifacts:raise ValueError('artifacts required')
    pairs=[]
    for a in artifacts:
        actual=digest(checked_file(root,a['path']))
        if a.get('sha256')!=actual:raise ValueError('artifact changed: '+a['path'])
        reviewed = tone.direction_binding(tone.DEFAULT_PATH,tone.read(root,tone.DEFAULT_PATH))['direction_sha256'] if a['path'] == tone.DEFAULT_PATH else actual
        pairs.append([a['path'],reviewed])
    if len({p[0] for p in pairs})!=len(pairs):raise ValueError('duplicate artifact')
    return hashlib.sha256(json.dumps(sorted(pairs),ensure_ascii=False,separators=(',',':')).encode()).hexdigest()

def deciding_person(root,role,reply):
    """In projects with two or more listed people, the reply names a person who may decide for this flow."""
    path=Path(root).resolve()/ROSTER
    if not path.is_file():return None
    people={p.get('id'):p for p in json.loads(checked_file(root, ROSTER).read_text(encoding='utf-8')).get('people',[]) if isinstance(p,dict)}
    if not people:raise ValueError('explicit people registry is empty')
    pid=reply.get('person_id')
    if pid not in people:raise ValueError('team project: reply must name a listed person (person_id)')
    allowed=AUTHORITY.get(role) or set(CHAIN[:CHAIN.index(role)+1])
    if not allowed&set(people[pid].get('decides',[])):raise ValueError('person has no decision authority for this flow or its upstream')
    return pid

def display_fields(record):
    return {k:record[k] for k in ('display_check','display_check_detail') if k in record}


def check_display(root, request, text, message):
    # 降档只记录展示未经工具核对，确认仍有效，流程照常推进。
    status, detail = 'unavailable', '未提供展示消息位置。'
    if 'display_ref' in request:
        try:
            path = Path(__file__).resolve().parents[2] / 'orchestration/tools/host_entry.py'
            spec = importlib.util.spec_from_file_location('stage_host_entry', path)
            entry = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(entry)
            status, detail = entry.display_from_transcript(root, request['display_ref'], text, message)
        except Exception:
            detail = '无法加载或调用会话核对工具。'
    if status == 'mismatch':
        raise ValueError('displayed review evidence differs from the session record')
    if status == 'transcript':return dict(display_check=status)
    return dict(display_check='self_reported', display_check_detail=detail)

def _check(root,state,conversation=True,registry_root=None,seal=True,task_context=None,historical=False,checked_at=None,external_inputs=None,runtime_snapshot=None,runtime_run=None,write_snapshot=None,single_assignment=None,write_artifacts=None,display_snapshot=None):
    root=Path(root).resolve();role=state['role'];stages=STAGES[role]
    current=state['current'];following=state['next']
    if current not in stages[:-1] or stages[stages.index(current)+1]!=following:raise ValueError('invalid or skipped stage transition')
    scope=state['scope']
    if not isinstance(scope,list) or not scope or not all(isinstance(s,str) and s.strip() for s in scope) or len(set(scope))!=len(scope):raise ValueError('explicit unique scope required')
    if state.get('blockers')!=[]:raise ValueError('unresolved or unspecified blockers')
    if task_context:
        dispatched=task_context.get('dispatched',{})
        for key in ('role','current','scope','practice_scope','tone_contract','upstream','upstream_bundle'):
            if key in dispatched and state.get(key)!=dispatched[key]:raise ValueError('completion differs from dispatched '+key)
        _, declared=framework(registry_root or root,role,current)
        for key in declared.get('entry',[]):
            if state.get('practice_evidence',{}).get(key)!=dispatched.get('practice_evidence',{}).get(key):raise ValueError('completion replaced dispatched historical evidence: '+key)
    if conversation:
        # Requests made in conversation must reach files before moving on (FEEDBACK-PROTOCOL §6).
        ref=state.get('conversation_check')
        if not isinstance(ref,str) or not ref.strip():raise ValueError('conversation check record required')
        record=''.join(checked_file(root,ref).read_text(encoding='utf-8').split())
        if not any(current+arrow+following in record for arrow in ('→','->')):raise ValueError('conversation check record has no entry for '+current+' → '+following)
    content_hash=artifact_digest(root,state['artifacts'])
    origin_result=origin.check(root,[row['path'] for row in state['artifacts']],external_inputs)
    if role=='design' and current=='D-4':
        request=json.loads(checked_file(root,state['request']).read_text()) if state.get('request') else {}
        tone.check_asset_submission(root,state,request.get('display_evidence'),registry_root=registry_root or root,historical=historical)
    # Review/evidence files are projections of existing sources, not a new authority.
    delegated={};person=None;display_ref=None
    if current in REVIEW[role] and state.get('delegated_decision'):
        spec=importlib.util.spec_from_file_location('delegation_gate',Path(__file__).with_name('delegation_gate.py'))
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        delegated=module.check(SimpleNamespace(**globals()),root,state,content_hash,checked_at=checked_at)
    elif current in REVIEW[role]:
        req=json.loads(checked_file(root,state['request']).read_text())
        reply=json.loads(checked_file(root,state['response']).read_text())
        if not req.get('request_id') or req.get('stage')!=current or req.get('role')!=role:raise ValueError('request does not match stage')
        if req.get('artifact_sha256')!=content_hash or set(req.get('scope',[]))!=set(scope):raise ValueError('request content or scope is stale')
        shown=checked_file(root,req['display_evidence'])
        if 'display_ref' in req:
            shown_bytes = shown.read_bytes()
            try:
                shown_text = shown_bytes.decode('utf-8')
            except UnicodeDecodeError:
                shown_text = None
            if shown_text is not None and not shown_text.strip():raise ValueError('missing displayed review evidence')
            if req.get('display_sha256') != hashlib.sha256(shown_bytes).hexdigest():raise ValueError('displayed review evidence changed or was not frozen')
        else:
            if not shown.read_text().strip():raise ValueError('missing displayed review evidence')
            if req.get('display_sha256') != digest(shown):raise ValueError('displayed review evidence changed or was not frozen')
            shown_text = ''
        display_ref=dict(path=req['display_evidence'],sha256=req['display_sha256'])
        if reply.get('actor') not in {'user','person'} or reply.get('choice')!='confirm':raise ValueError('explicit human confirmation required')
        person=deciding_person(root,role,reply)
        if reply.get('request_id')!=req['request_id'] or reply.get('artifact_sha256')!=content_hash or set(reply.get('scope',[]))!=set(scope):raise ValueError('reply is stale or partially scoped')
        evidence=checked_file(root,reply['source'])
        if not evidence.read_text().strip():raise ValueError('response source is empty')
        message = tone.evidence.response_message(root, reply['source'], reply.get('response_id'))
        if reply.get('quote') != message:raise ValueError('reply quote must equal the complete response message')
        if reply.get('display_sha256') != req['display_sha256']:raise ValueError('reply is bound to another display')
        if reply.get('message_sha256') != tone.evidence.digest(message):raise ValueError('reply message changed')
        if tone.evidence._ledger_store().open_store(Path(registry_root or root), 'tasks').present() and current!='P-1':
            receipt=reply.get('review_receipt') or state.get('review_receipt')
            if not receipt:raise ValueError('bind the answered human_attention with stage_confirmation; put review_receipt in response JSON, leaving the handed stage state unchanged')
            binding=tone.evidence.verify_human_receipt(registry_root or root,receipt,artifacts=state['artifacts'])
            if binding['display']['sha256']!=req['display_sha256'] or binding['quote']!=message:raise ValueError('stage confirmation differs from its actual PM attention')
            if task_context and binding.get('task_id') and binding['task_id']!=task_context['task_id']:raise ValueError('stage confirmation was displayed for a different task')
        if historical:
            display_result = display_snapshot or dict(display_check='self_reported', display_check_detail='旧快照未记录展示核对结果。')
        elif shown_text is None:
            display_result = dict(display_check='self_reported', display_check_detail='展示文件无法按 UTF-8 解码。')
        else:
            display_result = check_display(registry_root or root, req, shown_text, message)
    need=upstream_check(root, role, current, state, registry_root)
    profession, requirements = framework(registry_root or root, role, current)
    intake_result=None
    if 'intake_basis' in requirements.get('entry',[]):
        intake_result=tone.practice.intake.check(root,state,phase='complete',registry_root=registry_root,
                                                historical=historical,task_context=task_context)
        prior=(task_context or {}).get('dispatched',{}).get('intake_basis')
        if prior and prior!=state['intake_basis']:
            entry=json.loads(tone.evidence.verify_ref(registry_root or root,prior).read_text())['request']
            completed=intake_result['request']
            if {k:v for k,v in entry.items() if k!='outputs'}!={k:v for k,v in completed.items() if k!='outputs'}:
                raise ValueError('intake_basis: completion replaced dispatched input basis')
    delivery=tone.practice.delivery.check(root,state,profession_registry(registry_root or root,role),
        authority=registry_root or root,task_context=task_context,historical=historical)
    documents=tone.practice.delivery.business_records(root,state,delivery,authority=registry_root,historical=historical)
    visual_artifacts=[row for row in state['artifacts'] if documents.get(row['path'])!=row['sha256']]
    visual_state=dict(state,artifacts=visual_artifacts)
    triggered = tone.check_stage(root, visual_state, visual_artifacts, requirements, registry_root=registry_root or root, seal=seal, task_context=task_context, historical=historical)
    increment_review=bool(task_context and task_context.get('increment_review'))
    if increment_review:
        additional=tone.check_increment(root,state,state['artifacts'],registry_root=registry_root or root,seal=seal,task_context=task_context,historical=historical)
        triggered += [row for row in additional if row not in triggered]
    result={'allowed':True,'role':role,'from':current,'to':following,'scope':scope,'artifact_sha256':content_hash,'limitation':'Validates records and files, not human identity or professional quality.'}
    result['runtime_accountability']=tone.practice.runtime.stage_check(root,state,registry_root=registry_root,task_context=dict(task_context or {},**({'runtime_run':runtime_run} if runtime_run else {})),snapshot=runtime_snapshot)
    registry = profession_registry(registry_root or root, role)
    result['write_control'] = tone.practice.runtime.check_write_control(
        root, state, tone.practice.stage_writes(registry), result['runtime_accountability'],
        registry_root=registry_root, task_context=task_context, historical=historical, snapshot=write_snapshot, single_assignment=single_assignment, write_artifacts=write_artifacts)
    result['handover_origin']=origin_result
    if intake_result:result['intake_basis']=state['intake_basis']
    if increment_review:result['increment_review']=True
    if triggered:
        result['framework'] = {'profession': profession, 'triggered': triggered, 'tone_contract': state['tone_contract']}
    if delivery:
        if not historical and not state.get('delivery_display'):
            raise ValueError('缺本版交付展示：先由前台登记点名与处置结果')
        result['delivery']={'profession':profession,'completed':delivery}
    if state.get('delivery_display'):
        result['delivery_display'] = tone.practice.intake.workspace.delivery_reference(
            root, tone.evidence, state['delivery_display'], display=display_ref, artifacts=state['artifacts'],
            inputs=[*(intake_result or {}).get('request', {}).get('inputs', ()), *(task_context or {}).get('inputs', ())],
            authority=registry_root, historical=historical)
    result.update(delegated)
    if current in REVIEW[role] and person:result['confirmed_by']=person
    if need:result['upstream']=state['upstream']
    if task_context:
        controls={state.get(key) for key in ('request','response','conversation_check','tone_fit_review','practice_completion') if state.get(key)}
        if state.get('intake_basis'):controls.add(state['intake_basis']['path'])
        if delegated:
            # These files were checked above as the delegated review, not as
            # additional business deliverables requiring their own approval.
            decision=json.loads(checked_file(root,state['delegated_decision']).read_text())
            review=json.loads(checked_file(root,decision['review']).read_text())
            controls.update(name for name in (state['delegated_decision'],decision['source'],decision['review'],review['evidence'])
                            if Path(name).parts[0] == 'management')
        for value in tone.evidence.references(state.get('practice_evidence',{})):
            controls.add(value['path'])
            record=json.loads(tone.verify_ref(root,value).read_text())
            for key in ('screenshot','manual_review','run_evidence','timing_evidence','playtest_evidence'):
                if isinstance(record.get(key),dict):controls.add(record[key]['path'])
            if isinstance(record.get('capture_binding'),dict) and record['capture_binding'].get('receipt'):controls.add(record['capture_binding']['receipt']['path'])
        controls.update(task_context.get('review_files',{}))
        controls.update(task_context.get('control_files',[]))
        if isinstance(state.get('implementation_handoff'),dict):controls.add(state['implementation_handoff']['path'])
        actual={value['path']:value['sha256'] for value in state['artifacts']}
        handed=task_context.get('handed_files',{})
        required={name:sha for name,sha in handed.items() if name not in controls}
        if role=='design' and current=='D-6' and task_context.get('implementation'):
            required.update(task_context.get('review_subjects',{}))
        missing=[name for name,sha in required.items() if actual.get(name)!=sha]
        if not required or missing:raise ValueError('stage artifacts do not cover the actual task and child handover: '+(', '.join(missing) or 'no business artifacts'))
    if display_ref is not None:
        result.update(display_result)
    return result


def check(root,state,conversation=True,registry_root=None,seal=True,task_context=None,runtime_run=None,*,single_assignment=None,write_artifacts=None):
    root=Path(root).resolve();authority=Path(registry_root or root).resolve()
    if seal and root!=authority:raise ValueError('cross-root stage sealing is not supported; use seal=False for an isolated evidence view')
    runtime = tone.practice.runtime
    if seal and single_assignment and (previous := runtime.resume_single_stage(authority, single_assignment)):
        tone.evidence.register_stage_receipt(authority, previous['review_bundle'])
        return runtime.close_single_stage(authority, previous, single_assignment)
    historical=False
    runtime_snapshot=None
    write_snapshot=None
    display_snapshot=None
    external_inputs=None
    checked_at=datetime.now(timezone.utc).isoformat() if state.get('delegated_decision') else None
    candidate=root.parent/'manifest.json'
    if root!=authority and candidate.is_file():
        manifest=json.loads(candidate.read_text())
        context=manifest.get('context',{})
        if all(context.get(key) for key in ('role','stage','state_path')):
            reference=tone.evidence.ref(authority,candidate.relative_to(authority).as_posix())
            _,manifest=tone.evidence.stage_receipt(authority,reference)
            task_context=manifest['context'].get('task_context')
            checked_at=manifest['context'].get('checked_at')
            if not checked_at and state.get('delegated_decision'):
                raise ValueError('historical delegated stage lacks its trusted close time')
            historical=True
            external_inputs=context.get('external_inputs',{})
            runtime_snapshot=context.get('runtime_accountability')
            write_snapshot=context.get('write_control')
            display_snapshot=display_fields(context)
    with tone.evidence.track_reads() as reads:
        result=_check(root,state,conversation,authority,seal,task_context,historical,checked_at,external_inputs,runtime_snapshot,runtime_run,write_snapshot,single_assignment,write_artifacts,display_snapshot)
        if not seal:return result
        token=tone.evidence.digest(state)
        state_path='management/stage-reviews/'+token+'/state.json'
        body=json.dumps(state,ensure_ascii=False,sort_keys=True,indent=2)+'\n'
        published=tone.evidence.publish_immutable(root,state_path,body)
        refs={state_path:published['sha256']}
        # Mutable project inputs must be sealed. Content-addressed authority is already
        # immutable and verified at its original root; recursively copying its views
        # would embed every earlier snapshot again without adding any evidence.
        for path,sha in reads.items():
            if path.is_relative_to(root):
                name = path.relative_to(root).as_posix()
                immutable=bool(re.match(r'^management/evidence/[0-9a-f]{64}/',name) or
                               re.match(r'^management/stage-receipts/[0-9a-f]{64}\.json$',name))
                if not immutable:refs[name]=sha
        context={'role':state['role'],'stage':state['current'],'scope':state['scope'],
                 'tone_contract':state.get('tone_contract'),'state_path':state_path,'task_context':task_context,
                 'checked_at':checked_at}
        context['runtime_accountability']=result['runtime_accountability']
        context['write_control']=result['write_control']
        context.update(display_fields(result))
        context['external_inputs']=result['handover_origin']['external_inputs']
        if state['current'] in REVIEW[state['role']] and not state.get('delegated_decision') and state['current']!='P-1':
            reply=json.loads(checked_file(root,state['response']).read_text())
            req=json.loads(checked_file(root,state['request']).read_text())
            approval=reply.get('review_receipt') or state.get('review_receipt')
            if not approval:
                approval=tone.evidence.review_receipt(root,dict(format='matrix-review-binding/1',
                    request_id=req['request_id'],scope=state['scope'],display=tone.evidence.ref(root,req['display_evidence']),
                    response=dict(tone.evidence.ref(root,reply['source']),message_sha256=reply['message_sha256'],
                                  **({'response_id':reply['response_id']} if reply.get('response_id') else {})),
                    person=reply.get('person_id') or 'user',quote=reply['quote'],outcome='approved',artifacts=state['artifacts']))
            context['confirmation_receipt']=approval
        bundle=tone.evidence.seal_bundle(root,[dict(path=name,sha256=sha) for name,sha in refs.items()],context,follow_refs=False)
        view,_=tone.evidence.verify_bundle(root,bundle)
        saved=json.loads(tone.evidence.file(view,state_path).read_text())
        # Replay first. No successful receipt is published for a snapshot that cannot
        # independently read the exact evidence the live check consumed.
        _check(view,saved,conversation,authority,False,task_context,True,checked_at,context['external_inputs'],context['runtime_accountability'],
               write_snapshot=context['write_control'],display_snapshot=display_fields(context))
        result.update(review_bundle=bundle,upstream_state=state_path,practice_evidence=state.get('practice_evidence',{}))
        result = runtime.close_single_stage(authority, result, single_assignment, prepare=True)
        tone.evidence.register_stage_receipt(authority, result['review_bundle'])
        return runtime.close_single_stage(authority, result, single_assignment)


def digests(root,paths):
    """Helper for preparing gate input: per-file sha256 and the combined artifact digest."""
    root=Path(root).resolve()
    artifacts=[{'path':ref,'sha256':digest(checked_file(root,ref))} for ref in paths]
    return {'artifacts':artifacts,'artifact_sha256':artifact_digest(root,artifacts)}

def main():
    p=argparse.ArgumentParser(description='Check a stage transition, or print artifact digests with --digest.')
    p.add_argument('--project',type=Path,required=True)
    g=p.add_mutually_exclusive_group(required=True)
    g.add_argument('--new-identity',action='store_true',help='explicitly fork project identity and archive the old ledger')
    g.add_argument('--state',type=Path,help='gate input JSON')
    g.add_argument('--digest',nargs='+',metavar='PATH',help='project-relative artifact paths')
    a=p.parse_args()
    try:result=tone.evidence.new_project_identity(a.project) if a.new_identity else digests(a.project,a.digest) if a.digest else check(a.project,json.loads(a.state.read_text()))
    except (ValueError,KeyError,TypeError,OSError,AttributeError) as e:print(json.dumps({'allowed':False,'error':str(e)},ensure_ascii=False));return 1
    print(json.dumps(result,ensure_ascii=False,indent=2));return 0
if __name__=='__main__':raise SystemExit(main())
