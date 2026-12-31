#!/usr/bin/env python3
"""Derive intake routing from registered evidence; a caller cannot declare readiness."""
import argparse
import importlib.util
import json
import unicodedata
from pathlib import Path, PureWindowsPath
import sys

_spec = importlib.util.spec_from_file_location('intake_evidence', Path(__file__).with_name('review_evidence.py'))
evidence = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(evidence)
_items_spec = importlib.util.spec_from_file_location('intake_items', Path(__file__).with_name('baseline_items.py'))
items = importlib.util.module_from_spec(_items_spec)
_items_spec.loader.exec_module(items)
_changes_spec = importlib.util.spec_from_file_location('intake_changes', Path(__file__).with_name('intake_changes.py'))
workspace = importlib.util.module_from_spec(_changes_spec)
_changes_spec.loader.exec_module(workspace)
SCHEMA = 'matrix-intake/1'
DEFINITION = {'features': (), 'record': 'intake_basis', 'version': 3,
              'schema': SCHEMA, 'validation': 'intake_gate.py',
              'binding': ['role', 'current', 'scope', 'inputs', 'outputs'],
              'submission': {'command': 'intake_gate.py --check then --record',
                             'before': 'entry and completion', 'receipt': SCHEMA,
                             'resume_source': {'resolver': 'baseline_items.source', 'rule': 'BASELINE-ITEMS.md'},
                             'conditional_source': {'when': 'baseline cites P-1',
                                                    'resolver': 'review_evidence.resolve_p1_source',
                                                    'rule': 'PRODUCTION-ADMISSION.md#单对话p-1接入'}},
              'limitation': 'References and scope are checked; mapping semantics require professional review.'}

NOTICE_USE = '产品未设立、不属 CORE §7 例外、本轮首次告知时，最终回复正文逐行列出 lines，补全花括号；与其他待决问题并列时也逐行列出；只写进文件或只给链接不算告知。已告知、人未选的，按 REVIEW-PREPARE §1 回应；人已选的、已出旧成果页的，不再用本底稿。单对话把 progress_row 记进 management/progress.md（缺专家时的记录位置，见 REVIEW-PREPARE §1）；文件没有时，按 progress_header 新建。PM 统筹时交 PM 登记缺口（kind 为 not_set_up）：第 2、4 行冒号后的内容可作 why、qualification，第 3 行所填的级别（F0–F5 之一）作 risk；不直接问人。接着已有工作的任务（STAGE-GATES 新需求接入），在 lines 之前先照实列与本次有关的既有人工确认与变更；没登记的不当作产品基线，也不因此失效；lines 仍照前文首次告知的规则列。'
PROGRESS_HEADER = '| 编号 | 任务 | 专业 | 状态 | 下一步 | 更新 |'
PROGRESS_ROW = '| {编号} | {挡住的工作} | 产品（未设立） | 等人选择：指定专家／由当前 Agent 完成／列为人工待办 | 选后按所选处理 | {日期} |'


def require(ok, message):
    evidence.require(ok, 'intake_basis: ' + message)


def refs(root, values):
    require(isinstance(values, list), 'reference list required')
    names = set()
    for value in values:
        require(isinstance(value, dict) and value.get('path') not in names, 'unique file references required')
        evidence.verify_ref(root, value)
        names.add(value['path'])
    return {row['path']: row['sha256'] for row in values}


def business_inputs(task):
    """Task business paths, excluding installed rules and workflow receipts."""
    stage = task.get('practice_stage') or {}
    receipts = {task.get('stage_transition'), stage.get('upstream')}
    receipts.update(value['path'] for value in (stage.get('upstream_bundle'),) if isinstance(value, dict) and value.get('path'))
    return [name for name in task.get('inputs', [])
            if not name.startswith(('matrix/', 'management/')) and name not in receipts]


def input_reference(root, name):
    """Directory refs hash the sorted project-relative file/digest map."""
    if not name.endswith('/'):
        return evidence.ref(root, name)
    root = Path(root).resolve()
    label, tree, rel = evidence.root_reference(root, name)
    folder = tree / rel
    require(rel.parts and folder.is_dir(), 'unsafe input directory')
    files = {}
    for path in sorted(folder.rglob('*')):
        require(not path.is_symlink(), 'linked input directory content')
        if path.is_file():
            ref = evidence.ref(root, evidence.relative_reference(label, tree, path))
            files[ref['path']] = ref['sha256']
    require(files, 'nonempty input directory required')
    return dict(path=name, sha256=evidence.digest(files))


def disk_name(root, name):
    """Recover stored spelling on case-insensitive volumes without folding distinct files."""
    require(isinstance(name, str) and not PureWindowsPath(name).drive,
            'project-relative input path required')
    label, tree, path = evidence.root_reference(root, name)
    require(path.parts, 'project-relative input path required')
    parent = tree
    for part in path.parts:
        target = parent / part
        require(not target.is_symlink(), 'linked input path')
        if target.exists():
            entries = {entry.name: entry for entry in parent.iterdir()}
            if part not in entries:
                matches = [entry for entry in entries.values()
                           if unicodedata.normalize('NFC', entry.name).casefold() ==
                              unicodedata.normalize('NFC', part).casefold() and entry.samefile(target)]
                require(len(matches) == 1, 'ambiguous input spelling: ' + name)
                target = matches[0]
        parent = target
    return evidence.relative_reference(label, tree, parent)


def input_files(root, values):
    """Verify input bytes, expanding directory refs for baseline/source checks."""
    require(isinstance(values, list), 'reference list required')
    names = set(); result = []
    for row in values:
        require(isinstance(row, dict) and isinstance(row.get('path'), str),
                'unique file references required')
        name = disk_name(root, row['path']) + ('/' if row['path'].endswith('/') else '')
        require(name not in names, 'unique file references required')
        names.add(name)
        require(input_reference(root, name)['sha256'] == row.get('sha256'), 'stale input: ' + name)
        if name.endswith('/'):
            label, tree, rel = evidence.root_reference(root, name)
            result.extend(dict(evidence.ref(root, evidence.relative_reference(label, tree, path)), source=row.get('source'))
                          for path in sorted((tree / rel).rglob('*')) if path.is_file())
        else:
            result.append(dict(row, path=name))
    return result


def baseline(root, reference):
    return _baseline(root, reference, adopt=True)


def _baseline(root, reference, *, adopt):
    """A successful product receipt plus its registered complete answer, never an external PRD."""
    _,candidate=evidence.verify_bundle(root,reference)
    if candidate['context'].get('format') == items.BASELINE:
        return (items.source if adopt else items.historical_source)(root, reference)
    if candidate['context'].get('format')=='matrix-review-binding/1':
        with evidence.authority_session(root) as db:
            source=(evidence.adopt_direction if adopt else evidence.resolve_p1_source)(root,db,reference)
        approved=dict(source['parts'])
        state=dict(role='product',current='P-1',next='P-2',scope=source.get('activity_scope',source['scope']))
        return state,approved
    view, manifest = (evidence.use_stage(root, reference, 'intake', 'display') if adopt
                      else evidence.stage_receipt(root, reference))
    evidence.registered_project_ref(root, reference, 'bundle')
    evidence.registered_project_ref(root, evidence.ref(root, 'management/stage-receipts/'+reference['sha256']+'.json'), 'stage_receipt')
    context = manifest['context']
    require(context.get('role') == 'product', 'product baseline required')
    state = json.loads(evidence.file(view, context['state_path']).read_text())
    require(state.get('role') == 'product' and state.get('current') == context['stage'], 'baseline stage differs')
    response = json.loads(evidence.file(view, state['response']).read_text())
    request = json.loads(evidence.file(view, state['request']).read_text())
    require(response.get('actor') in {'user', 'person'} and response.get('choice') == 'confirm'
            and response.get('request_id') == request.get('request_id')
            and set(response.get('scope', [])) == set(state['scope']) == set(request.get('scope', [])),
            'complete confirmed baseline scope required')
    message = evidence.response_message(view, response['source'], response.get('response_id'))
    require(message == response.get('quote') and evidence.digest(message) == response.get('message_sha256'),
            'complete answer changed')
    display = evidence.ref(view, request['display_evidence'])
    require(display['sha256'] == request.get('display_sha256') == response.get('display_sha256'), 'display changed')
    approval = context.get('confirmation_receipt') or response.get('review_receipt') or state.get('review_receipt')
    if not approval and state.get('tone_contract'):
        # P-1's displayed answer is registered by the direction contract tool.
        spec = importlib.util.spec_from_file_location('intake_tone', Path(__file__).with_name('tone_contract.py'))
        tone = importlib.util.module_from_spec(spec); spec.loader.exec_module(tone)
        approval = tone.read(view, state['tone_contract']['path']).get('confirmation', {}).get('review_receipt')
    require(approval, 'registered answer receipt required')
    reply_view, reply_manifest = evidence.verify_bundle(root, approval)
    evidence.registered_project_ref(root, approval, 'bundle')
    binding = evidence.check_review_binding(reply_manifest['context'], scope=state['scope'], quote=message)
    if adopt:
        evidence.use_answer(root, binding, approval, purposes=('intake',))
    require(binding.get('purpose') != 'resume', 'resume reply cannot confirm a stage')
    evidence.verify_response_registration(root, binding)
    require(all(binding['display'].get(key)==display[key] for key in ('path','sha256')) and binding['response']['path'] == response['source'], 'answer binds another display')
    evidence.verify_ref(reply_view, binding['response'])
    approved = refs(view, state['artifacts'])
    shown={(r['path'],r['sha256']) for r in binding.get('artifacts',[])}
    if state.get('current')=='P-1':
        if adopt:
            evidence.use_bundle(root, reference, 'tone')
        spec=importlib.util.spec_from_file_location('intake_p1_tone',Path(__file__).with_name('tone_contract.py'))
        tone=importlib.util.module_from_spec(spec);spec.loader.exec_module(tone)
        data=tone.read(view,state['tone_contract']['path'])
        require(data['confirmation']['review_receipt']==approval and
                tone.direction_binding(state['tone_contract']['path'],data)['direction_sha256']==binding.get('direction_sha256'),
                'P-1 answer differs from the confirmed direction')
        shown.add((state['tone_contract']['path'],state['tone_contract']['sha256']))
        for item in data['parts'].values():
            evidence.verify_ref(view,item)
            approved[item['path']]=item['sha256']
    require(set(approved.items()) <= shown,
            'answer does not cover baseline artifacts')
    for path,sha in approved.items():evidence.verify_ref(root,dict(path=path,sha256=sha))
    return state, approved


def complete(state, scope):
    if 'coverage' in state:
        return bool(scope) and all(state['coverage'].get(key, {}).get('complete') for key in scope)
    return state.get('next') == 'complete'


def usable(state, scope, role, stage):
    if 'coverage' in state:
        return set(scope) <= set(state['scope']) and (complete(state, scope) or (role, stage) == ('design', 'D-1'))
    return role in {'product', 'design'} or complete(state, scope)


def request_version(request):
    return evidence.digest({key: value for key, value in request.items() if key != 'decision_ref'})


def current_standing_authority(root, role, person):
    roster = root / 'management/people.json'
    if not roster.exists():
        return True
    people = json.loads(evidence.file(root, 'management/people.json').read_text())['people']
    matches = [row for row in people if row['id'] == person]
    if len(matches) != 1:
        return False
    directory = root / 'matrix/professions'
    if not directory.is_dir():
        directory = Path(__file__).resolve().parents[2] / 'professions'
    for path in directory.glob('*/profession.json'):
        registry = json.loads(path.read_text())
        if any(flow['key'] == role for flow in registry.get('stage_flows', [])):
            return bool({'project', registry['id']} & set(matches[0]['decides']))
    return False


def minor_request_version(request):
    return request_version({key: value for key, value in request.items() if key != 'minor_ref'})


def admitted_omission(root, request):
    ref = request.get('decision_ref')
    database = root / 'management/write-control/single.sqlite3'
    if not isinstance(ref, str) or not database.is_file() or workspace._ledger_store().open_store(root, 'tasks').present(strict=False):
        return None
    try:
        with workspace._ledger_store().open_store(root, 'single', path=database).session(readonly=True) as db:
            row = db.fetch_one('single.decision', ref)
            decision = json.loads(row[0]) if row else {}
            evidence.check_generation(root, decision)
            require(current_standing_authority(root, request['role'], decision['person']), '决定权限变化')
            if decision.get('generation'):
                source = decision['authorization']
                receipt = json.loads(db.fetch_one('single.receipt', source['run_id'])[0])
                evidence.check_generation(root, receipt)
                require(receipt['outcome'] == 'received' and all(receipt[k] == source[k] for k in
                        ('host', 'session', 'run_id', 'transcript_path'))
                        and decision['transcript_ref'] == dict(path=source['transcript_path'], message_id=decision['message_id'])
                        and ref == evidence.digest(decision['transcript_ref'])
                        and decision['display_id'] != decision['message_id']
                        and (decision['role'], decision['stage']) == (request['role'], request['current']), '决定来源不符')
    except (workspace._ledger_store().LedgerError, ValueError, KeyError, TypeError, OSError, AttributeError):
        return None
    if not (isinstance(decision, dict) and 'delegated_decision' not in decision
            and decision.get('id') == ref and decision.get('revoked') is False
            and decision.get('scope') == request['scope']
            and all(decision.get(key) for key in ('person', 'transcript_ref', 'display_sha256'))):
        return None
    kind = decision.get('decision')
    if kind in {'omit', 'skip'} and decision.get('version') == request_version(request):
        return decision
    if (kind == 'standing' and decision.get('role') == request['role'] and decision.get('stage') == request['current']
            and decision.get('omitted_item') in {'baseline.missing', 'baseline.reference'}):
        try:
            ref = request['minor_ref']
            require(ref['path'].startswith('management/intake/minor/'), 'not a registered small change')
            minor = json.loads(evidence.verify_ref(root, ref).read_text())
            require(minor['kind'] == 'minor' and ref['path'] == 'management/intake/minor/' + evidence.digest(minor) + '.json',
                    'not a registered small change')
            require(minor.get('request_version') == minor_request_version(request), 'small change belongs to another request')
            changes = request.get('changes', [])
            require(len(changes) == 1 and isinstance(changes[0], dict) and changes[0].get('id') == minor['change'],
                    '常设小修仅覆盖一项有差异记录的改动')
            evidence.verify_ref(root, minor['difference'])
        except (ValueError, OSError, TypeError, KeyError):
            return None
        return decision
    return None


def evaluate(root, request, *, registry_root=None):
    root = Path(root).resolve()
    authority = evidence.use_snapshot(root, registry_root, 'intake')
    evidence.consumption(authority)
    require(isinstance(request, dict) and request.get('schema') == SCHEMA, 'request schema required')
    role, stage, scope = request.get('role'), request.get('current'), request.get('scope')
    require(isinstance(role, str) and isinstance(stage, str) and isinstance(scope, list) and scope
            and all(isinstance(s, str) and s.strip() for s in scope) and len(set(scope)) == len(scope),
            'role, stage and unique nonempty scope required')
    inputs, outputs = request.get('inputs', []), request.get('outputs', [])
    inputs = input_files(root, inputs)
    refs(root, outputs)
    missing = {}
    for row in inputs:
        require(row.get('source') in {'external', 'project'}, 'input source must be external or project')
        if row['source'] == 'external' and not row['path'].startswith('external/'):
            missing['input.external_location:' + row['path']] = 'external input must be saved under external/: ' + row['path']
        if row['path'].startswith('external/') and row['source'] != 'external':
            missing['input.external_source:' + row['path']] = 'input under external/ must be marked external: ' + row['path']
    source = request.get('baseline')
    state, approved = (None, {})
    if source:
        try:
            state, approved = baseline(authority, source)
        except (ValueError, KeyError, TypeError, FileNotFoundError, workspace._ledger_store().LedgerError) as error:
            missing['baseline.invalid'] = 'baseline: ' + str(error)
    route = 'product'
    if state:
        if 'coverage' in state:
            approved = {disk_name(authority, p): sha for key in scope
                        for p, sha in state['coverage'].get(key, {}).get('artifacts', {}).items()}
            shown = {disk_name(authority, p) for p in state['shown']}
            for row in inputs:
                if (row['path'] in shown or row['source'] == 'project' and row['path'].startswith('product/')) and approved.get(row['path']) != row['sha256']:
                    missing['baseline.uncovered:' + row['path']] = 'uncovered project input: ' + row['path']
        changes = request.get('changes', [])
        require(isinstance(changes, list), 'changes list required')
        ids = set()
        mapped = bool(changes) or not any(row.get('source')=='external' and approved.get(row['path'])!=row['sha256'] for row in inputs)
        if not mapped:
            missing['change.unmapped_external'] = 'unmapped external input requires product review'
        for row in changes:
            require(isinstance(row, dict) and isinstance(row.get('id'), str) and row['id'].strip()
                    and row['id'] not in ids and type(row.get('semantic_change')) is bool, 'unique change id and semantic_change required')
            ids.add(row['id'])
            mapping = row.get('mapping')
            if row['semantic_change'] or not mapping:
                mapped = False
                continue
            require(isinstance(mapping, dict) and isinstance(mapping.get('path'), str) and
                    approved.get(disk_name(authority, mapping['path']) if 'coverage' in state else mapping['path']) == mapping.get('sha256'),
                    'mapping must reference a confirmed baseline artifact')
            anchor = mapping.get('anchor')
            require(isinstance(anchor, str) and anchor.strip()
                    and anchor.encode() in evidence.file(authority, mapping['path']).read_bytes(), 'mapping anchor missing')
            require(isinstance(row.get('mapping_reviewed_by'), str) and row['mapping_reviewed_by'].strip(),
                    'professional mapping_reviewed_by required')
        if not set(scope) <= set(state['scope']):
            missing['baseline.scope'] = 'scope outside confirmed product baseline'
        elif mapped:
            route = 'change' if changes else 'continue'
        if not usable(state, scope, role, stage):
            if (role, stage) != ('product', 'P-1'):
                missing['baseline.incomplete'] = ('this stage requires the complete product baseline' if 'coverage' in state
                                                  else 'engineering requires the complete product baseline')
            route = 'product'
    elif not source:
        candidates = []
        if (role, stage) != ('product', 'P-1'):
            errors = workspace._ledger_store()._compat_errors + (OSError, ValueError, KeyError, TypeError, AttributeError)
            with evidence.command_context():
                try:
                    chain = evidence.project_chain(authority)
                except errors:
                    chain = []
                manifests = []
                for row in chain:
                    if row['kind'] != 'bundle':
                        continue
                    try:
                        manifest = json.loads(evidence.verify_ref(authority, row['ref']).read_text())
                        context = manifest['context']
                        require(isinstance(context, dict) and isinstance(context.get('stage', 'P-1'), str)
                                and isinstance(context.get('scope', []), list)
                                and all(isinstance(value, str) for value in context.get('scope', [])),
                                'candidate stage and scope required')
                        if context.get('role') == 'product' or context.get('format') == items.BASELINE or (
                                context.get('format') == 'matrix-review-binding/1'
                                and workspace._ledger_store().open_store(authority, 'tasks').present()):
                            manifests.append((context, row))
                    except errors:
                        continue
                if manifests:
                    # Product's final stage and covering scope take precedence over partial baselines.
                    product = Path(__file__).resolve().parents[2]/'professions/product/profession.json'
                    try:
                        final_stage = next((flow['stages'][-1] for flow in json.loads(product.read_text(encoding='utf-8'))['stage_flows']
                                            if flow['key'] == 'product'), None)
                    except errors:
                        final_stage = None
                    manifests.sort(key=lambda item: (
                        item[0].get('stage') == final_stage and set(scope) <= set(item[0].get('scope', [])),
                        item[0].get('stage', 'P-1'), item[1]['seq']), reverse=True)
                # 这里只列出可供核对的历史候选，不能据此放行。实际引用时另走 baseline。
                try:
                    restricted = bool(manifests and evidence.consumption(authority).impact)
                except errors:
                    restricted = True
                for _, row in manifests:
                    try:
                        candidate, _ = (_baseline(authority, row['ref'], adopt=False) if restricted
                                        else baseline(authority, row['ref']))
                    except errors:
                        continue
                    candidates.append((candidate, row['ref']))
                    if len(candidates) == 5:
                        break
                candidates.sort(key=lambda item: complete(item[0], scope)
                                and set(scope) <= set(item[0]['scope']), reverse=True)
        if candidates:
            missing['baseline.reference'] = ('未引用已登记的产品基线：' + '；'.join(
                (state.get('current') or '旧成果登记') + '、' + json.dumps(state['scope'], ensure_ascii=False) + '、'
                + json.dumps(reference, ensure_ascii=False, sort_keys=True) for state, reference in candidates)
                + '；在 baseline 引用后重跑 --check；新功能或语义变化照实列 changes')
        else:
            missing['baseline.missing'] = 'no registered confirmed product baseline'
    # Invalid evidence and failed change mappings remain blocking.
    if 'delegated_decision' in request:
        missing['decision.untrusted'] = '缺可信决定：请由前台核验本次明确省略或委托'
    decision = {} if 'decision.untrusted' in missing else admitted_omission(authority, request) or {}
    omission = decision.get('omitted_item')
    omitted = omission if isinstance(omission, str) and omission in missing and omission != 'baseline.invalid' else None
    if omitted:
        del missing[omitted]
    initial_product = (role, stage) == ('product', 'P-1')
    standing_minor = decision.get('decision') == 'standing'
    changes_need_review = any(
        not isinstance(row, dict) or row.get('semantic_change') is not False
        or not row.get('mapping') and not standing_minor for row in (request.get('changes') or []))
    if route == 'product' and not changes_need_review and omitted in {'baseline.missing', 'baseline.reference', 'baseline.incomplete',
                                          'baseline.scope', 'change.unmapped_external'}:
        if not state or (mapped or omitted == 'change.unmapped_external'):
            route = 'change' if request.get('changes') else 'continue'
    allowed = (initial_product or route in {'change', 'continue'}) and not (
        missing.keys() - {'baseline.missing', 'change.unmapped_external'} if initial_product else missing)
    if route == 'product' and not initial_product and not (not source and candidates):
        missing['route.product'] = 'return to product P-1 before this stage'
    flows = [flow for path in (Path(__file__).resolve().parents[2]/'professions').glob('*/profession.json')
             for flow in json.loads(path.read_text(encoding='utf-8')).get('stage_flows',[]) if flow['key']==role]
    require(len(flows)==1 and stage in flows[0]['stages'], 'registered professional stage required')
    stages=flows[0]['stages']
    result = {'schema': SCHEMA, 'request': request, 'route': route, 'allowed': bool(allowed),
              'missing': list(missing.values()), 'missing_items': missing,
            'stage_line': {'flow': role, 'total':len(stages), 'index':stages.index(stage)+1,
                           'name':stage, 'current': stage, 'scope': scope,
                           'basis': source or 'no confirmed baseline', 'status': 'ready' if allowed else 'blocked',
                           'next': stage if allowed else 'P-1'},
            'limitation': DEFINITION['limitation']}
    if omitted:
        result.update(omitted_item=omitted, decision_kind=decision['decision'])
    if route == 'product' and not source and candidates:
        result['stage_line'].update(basis='未引用已登记的产品基线', next=stage)
    if route == 'product' and role != 'product':
        result['owner_redirect'] = {
            'owner': 'product', 'stage': 'P-1',
            'if_absent': 'matrix/base/REVIEW-PREPARE.md#1-主动征求意见的节点'}
        if not source and candidates:
            return result
        redirect = result['owner_redirect']
        owner = redirect['owner']
        profession_root = Path(__file__).resolve().parents[2]/'professions'/owner
        try:
            profession = json.loads((profession_root/'profession.json').read_text(encoding='utf-8'))
            name, handles = profession['name'], profession['handles']
            master_min, levels_doc = profession['levels']['master_min'], profession['levels']['doc']
            risk_doc = profession['anchors']['risk']
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise ValueError('intake_basis: owner profession basis unavailable: ' + str(error)) from error
        require(all(isinstance(value, str) and value.strip()
                    for value in (name, master_min, levels_doc, risk_doc)), 'owner profession basis incomplete')
        require((profession_root / levels_doc).is_file(),
                f'请补齐职级说明 {levels_doc}，或改正 levels.doc')
        require(isinstance(handles, list) and handles
                and all(isinstance(value, str) and value.strip() for value in handles), 'owner handles required')
        try:
            risk_text = (profession_root/risk_doc).read_text(encoding='utf-8')
        except (OSError, ValueError) as error:
            raise ValueError('intake_basis: owner risk basis unavailable: ' + str(error)) from error
        start = risk_text.find('**风险对照**')
        end = risk_text.find('**缺陷对照**', start + len('**风险对照**'))
        require(start >= 0 and end > start, 'owner risk section required')
        risk_lines = risk_text[start:end].splitlines()
        risks = []
        for level in ('F0', 'F1'):
            prefix = '- ' + level + '：'
            matches = [line[len(prefix):] for line in risk_lines if line.startswith(prefix)]
            require(len(matches) == 1 and matches[0].strip(), 'owner risk ' + level + ' requires exactly one line')
            risks.append(matches[0])
        public_root = 'matrix/professions/' + owner + '/'
        redirect.update(notice={
            'use': NOTICE_USE,
            'lines': [
                '缺的专业：产品（本项目未设立）',
                '为什么需要产品：{要产品先定的规则或结果、挡住哪些工作；不引条文}',
                '风险级别与后果：{F0–F5 中的一级}；{定错或缺失会造成什么}（产品风险对照：F0 ' + risks[0]
                + 'F1 ' + risks[1] + 'F2–F5 见 ' + public_root + risk_doc + '）',
                '应具备的资质：能负责' + '；'.join(handles) + '（' + name + ' master，职级 ' + master_min
                + ' 及以上，职级说明见 ' + public_root + levels_doc + '）',
                '请选择：1. 指定专家；2. 由当前 Agent 完成（你明确要求并了解风险后）；3. 列为人工待办（做法见 REVIEW-PREPARE §1）',
                '建议：{选哪一个、为什么}']},
            progress_header=PROGRESS_HEADER, progress_row=PROGRESS_ROW)
    return result


def publish_result(root, result):
    evidence.maintenance(root)
    name = 'management/intake/' + evidence.digest(result) + '.json'
    return evidence.publish_immutable(root, name, json.dumps(result, ensure_ascii=False, sort_keys=True) + '\n')



def record_minor(root, request):
    evidence.maintenance(root)
    require(isinstance(request, dict) and isinstance(request.get('change'), str)
            and request['change'].strip(), '小修说明必填')
    reason = request.get('unchanged_behavior')
    require(isinstance(reason, str) and reason.strip(), '填写产品行为不变的理由')
    difference = request.get('difference')
    require(isinstance(difference, dict), '小修须绑定实际差异文件')
    evidence.verify_ref(root, difference)
    entry = dict(kind='minor', change=request['change'], difference=difference,
                 unchanged_behavior=reason, state='待纳入人审或交付')
    if 'request' in request:
        target = request['request']
        require(isinstance(target, dict) and target.get('schema') == SCHEMA and any(
            change.get('id') == entry['change'] for change in target.get('changes', [])
            if isinstance(change, dict)), '小修须绑定本次请求及其中的改动项')
        entry['request_version'] = minor_request_version(target)
    name = 'management/intake/minor/' + evidence.digest(entry) + '.json'
    return evidence.publish_immutable(root, name, json.dumps(entry, ensure_ascii=False, sort_keys=True) + '\n')

def record(root, request):
    evidence.maintenance(root)
    if request.get('role') in workspace.ENGINEERING:
        workspace.capture_write_baseline(root, evidence)
    with evidence.project_lock(root):
        return publish_result(root, evaluate(root, request))


def check(root, state, *, phase='entry', registry_root=None, historical=False, task_context=None):
    authority = evidence.use_snapshot(root, registry_root, 'intake')
    use = evidence.consumption(authority)
    reference = state.get('intake_basis')
    require(isinstance(reference, dict), 'record required; run intake_gate.py --check then --record')
    require(reference.get('path', '').startswith('management/intake/'), 'registered intake path required')
    result = json.loads(evidence.verify_ref(root, reference).read_text())
    require(reference['path'] == 'management/intake/' + evidence.digest(result) + '.json', 'record content address differs')
    request = result['request']
    for key in ('role', 'current', 'scope'):
        require(request.get(key) == state.get(key), 'record binds another ' + key)
    if historical and request.get('baseline') and use.impact:
        baseline(authority, request['baseline'])
    if not historical:
        current = evaluate(root, request, registry_root=authority)
        if 'missing_items' not in result and 'decision_ref' not in request:
            current.pop('missing_items', None)
        require(current == result, 'record is stale or self-reported; ' + '; '.join(current.get('missing', [])))
    require(result.get('allowed') is True, '; '.join(result.get('missing', [])))
    if phase == 'complete':
        require(refs(root, request['outputs']) == {r['path']: r['sha256'] for r in state['artifacts']},
                'completion permit must bind the current output version')
    if phase == 'entry' and task_context and task_context.get('inputs') is not None:
        declared = [r['path'] for r in request['inputs']]
        require(all(any(name == path or path.endswith('/') and name.startswith(path) for path in declared)
                    for name in task_context['inputs']), 'record omits dispatched inputs')
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', required=True, type=Path)
    parser.add_argument('--request')
    parser.add_argument('--kind', choices=('minor', 'standing'))
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--check', action='store_true'); group.add_argument('--record', action='store_true')
    group.add_argument('--delivery-display', metavar='DISPLAY', help='prepare the front desk delivery display record')
    group.add_argument('--write-audit', action='store_true', help='list business changes and disposition')
    group.add_argument('--dispose-write', nargs=3, metavar=('OBSERVATION', 'ACTION', 'REASON'))
    group.add_argument('--audit', metavar='REFUSAL', help='audit a recorded refusal by its project-relative path')
    group.add_argument('--ref', metavar='PATH', help='print a file or trailing-slash directory input reference')
    args = parser.parse_args()
    if args.kind and not args.record:
        parser.error('--kind requires --record')
    if args.delivery_display:
        root = args.project.resolve()
        data = json.loads(evidence.file(root, args.request).read_text()) if args.request else {}
        print(json.dumps(workspace.prepare_delivery(root, evidence, args.delivery_display, data.get('artifacts', []),
                                                    inputs=data.get('inputs', [])),
                         ensure_ascii=False))
        return
    if args.write_audit or args.dispose_write:
        root = args.project.resolve()
        if args.dispose_write:
            result = workspace.record_disposition(root, evidence, *args.dispose_write)
        else:
            refs = None
            if args.request:
                request = json.loads(evidence.file(root, args.request).read_text())
                refs = workspace.request_paths([*request.get('inputs', []), *request.get('artifacts', []),
                                                *request.get('outputs', [])])
            result = workspace.write_audit(root, evidence, refs)
        print(json.dumps(result, ensure_ascii=False))
        return
    if args.audit is not None:
        if args.request is not None:
            parser.error('--audit cannot be combined with --request')
        try:
            root = args.project.resolve()
            refused = dict(workspace.records(root, evidence))[args.audit]
            report = workspace.audit(root, sys.modules[__name__], refused['request']['scope'], args.audit)
        except (OSError, ValueError, KeyError, TypeError) as error:
            report = {'未核全': [str(error)]}
        print(json.dumps(report, ensure_ascii=False, indent=2))
        raise SystemExit(2 if report['未核全'] else 0)
    if args.ref is not None:
        if args.request is not None:
            parser.error('--ref cannot be combined with --request')
        rel = Path(args.ref)
        if not args.ref.endswith('/') and rel.parts and not rel.is_absolute() and '..' not in rel.parts:
            root = args.project.resolve()
            folder = root / rel
            if folder.is_dir() and folder.resolve().is_relative_to(root) and not any(
                    p.is_symlink() for p in [folder, *folder.parents] if root in p.parents):
                raise SystemExit('这是目录，请在路径末尾加 / 后重试')
        print(json.dumps(input_reference(args.project, args.ref), ensure_ascii=False, indent=2))
        return
    if args.request is None:
        parser.error('--request is required with --check or --record')
    request = json.loads(evidence.file(args.project, args.request).read_text())
    root = args.project.resolve()
    if args.kind == 'minor':
        print(json.dumps(record_minor(root, request), ensure_ascii=False))
        return
    if args.record:
        evidence.maintenance(root)
        if request.get('role') in workspace.ENGINEERING:
            workspace.capture_write_baseline(root, evidence)
        with evidence.project_lock(root):
            result = evaluate(root, request)
            if args.kind == 'standing' and (not result['allowed'] or result.get('decision_kind') != 'standing'):
                raise SystemExit('当前小修缺有效、适用且点名该准入缺项的常设委托')
            if request['role'] in workspace.ENGINEERING:
                if result['allowed']:
                    by_scope = {}
                    report = workspace.audit(root, sys.modules[__name__], request['scope'], by_scope=by_scope)
                    if report is not None:
                        workspace.prepare_admission(root, sys.modules[__name__], result, report, by_scope)
                        if report['未核全']:
                            print('未核全：' + '；'.join(report['未核全']), file=sys.stderr)
                else:
                    workspace.remember(root, evidence, result)
            result = publish_result(root, result)
    else:
        result = evaluate(root, request)
    if args.check and request['role'] in workspace.ENGINEERING:
        if result['allowed'] and request['role'] != 'release':
            # Intake does not bind the direction contract. Stage entry verifies it.
            print('接入通过不代表方向已确认。缺本范围已确认的方向合同时，先补 P-1，见 DIRECTION-SAMPLE.md。', file=sys.stderr)
        report = workspace.audit(args.project.resolve(), sys.modules[__name__], request['scope'])
        if report is not None:
            result = dict(result, workspace_audit=report)
    if args.record:
        recorded = json.loads(evidence.verify_ref(args.project, result).read_text())
        redirect = recorded.get('owner_redirect')
        if redirect and 'notice' in redirect:
            print('\n'.join([redirect['notice']['use'], *redirect['notice']['lines'], '',
                             redirect['progress_header'], redirect['progress_row']]), file=sys.stderr)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if args.check and not result['allowed']:
        raise SystemExit(2)


if __name__ == '__main__':
    main()
