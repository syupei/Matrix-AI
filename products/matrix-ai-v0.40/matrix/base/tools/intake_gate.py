#!/usr/bin/env python3
"""Derive intake routing from registered evidence; a caller cannot declare readiness."""
import argparse
import importlib.util
import json
import sqlite3
from pathlib import Path
import sys

_spec = importlib.util.spec_from_file_location('intake_evidence', Path(__file__).with_name('review_evidence.py'))
evidence = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(evidence)
SCHEMA = 'matrix-intake/1'
DEFINITION = {'features': (), 'record': 'intake_basis', 'version': 2,
              'schema': SCHEMA, 'validation': 'intake_gate.py',
              'binding': ['role', 'current', 'scope', 'inputs', 'outputs'],
              'submission': {'command': 'intake_gate.py --check then --record',
                             'before': 'entry and completion', 'receipt': SCHEMA,
                             'conditional_source': {'when': 'baseline cites P-1',
                                                    'resolver': 'review_evidence.resolve_p1_source',
                                                    'rule': 'PRODUCTION-ADMISSION.md#单对话p-1接入'}},
              'limitation': 'References and scope are checked; mapping semantics require professional review.'}

NOTICE_USE = '产品未设立、本轮首次告知时，最终回复正文逐行列出 lines，补全花括号；与其他待决问题并列时也逐行列出；只写进文件或只给链接不算告知。已告知、人未选的，按 REVIEW-PREPARE §1 只列一行；人已选的，不再用本底稿。单对话把 progress_row 记进 management/progress.md（缺专家时的记录位置，见 REVIEW-PREPARE §1）；文件没有时，按 progress_header 新建。PM 统筹时交 PM 登记缺口（kind 为 not_set_up）：第 2、4 行冒号后的内容可作 why、qualification，第 3 行所填的级别（F0–F5 之一）作 risk；不直接问人。接着已有工作的任务（STAGE-GATES 新需求接入），在 lines 之前先照实列与本次有关的既有人工确认与变更；没登记的不当作产品基线，也不因此失效；lines 仍照前文首次告知的规则列。'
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
    rel = Path(name)
    require(not rel.is_absolute() and '..' not in rel.parts and rel.parts,
            'project-relative input directory required')
    folder = root / rel
    require(folder.is_dir() and folder.resolve().is_relative_to(root)
            and not any(p.is_symlink() for p in [folder, *folder.parents] if p != root and root in p.parents),
            'unsafe input directory')
    files = {}
    for path in sorted(folder.rglob('*')):
        require(not path.is_symlink(), 'linked input directory content')
        if path.is_file():
            ref = evidence.ref(root, path.relative_to(root).as_posix())
            files[ref['path']] = ref['sha256']
    require(files, 'nonempty input directory required')
    return dict(path=name, sha256=evidence.digest(files))


def input_files(root, values):
    """Verify input bytes, expanding directory refs for baseline/source checks."""
    require(isinstance(values, list), 'reference list required')
    names = set(); result = []
    for row in values:
        require(isinstance(row, dict) and isinstance(row.get('path'), str) and row['path'] not in names,
                'unique file references required')
        name = row['path']; names.add(name)
        require(input_reference(root, name)['sha256'] == row.get('sha256'), 'stale input: ' + name)
        if name.endswith('/'):
            result.extend(dict(evidence.ref(root, path.relative_to(Path(root).resolve()).as_posix()), source=row.get('source'))
                          for path in sorted((Path(root)/name).rglob('*')) if path.is_file())
        else:
            result.append(row)
    return result


def baseline(root, reference):
    """A successful product receipt plus its registered complete answer, never an external PRD."""
    _,candidate=evidence.verify_bundle(root,reference)
    if candidate['context'].get('format')=='matrix-review-binding/1':
        with evidence.authority_connection(root) as db:
            source=evidence.resolve_p1_source(root,db,reference)
        approved=dict(source['parts'])
        state=dict(role='product',current='P-1',next='P-2',scope=source.get('activity_scope',source['scope']))
        return state,approved
    view, manifest = evidence.stage_receipt(root, reference)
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
    evidence.verify_response_registration(root, binding)
    require(all(binding['display'].get(key)==display[key] for key in ('path','sha256')) and binding['response']['path'] == response['source'], 'answer binds another display')
    evidence.verify_ref(reply_view, binding['response'])
    approved = refs(view, state['artifacts'])
    shown={(r['path'],r['sha256']) for r in binding.get('artifacts',[])}
    if state.get('current')=='P-1':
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


def evaluate(root, request, *, registry_root=None):
    root = Path(root).resolve()
    authority = Path(registry_root or root).resolve()
    require(isinstance(request, dict) and request.get('schema') == SCHEMA, 'request schema required')
    role, stage, scope = request.get('role'), request.get('current'), request.get('scope')
    require(isinstance(role, str) and isinstance(stage, str) and isinstance(scope, list) and scope
            and all(isinstance(s, str) and s.strip() for s in scope) and len(set(scope)) == len(scope),
            'role, stage and unique nonempty scope required')
    inputs, outputs = request.get('inputs', []), request.get('outputs', [])
    inputs = input_files(root, inputs)
    refs(root, outputs)
    missing = []
    for row in inputs:
        require(row.get('source') in {'external', 'project'}, 'input source must be external or project')
        if row['source'] == 'external' and not row['path'].startswith('external/'):
            missing.append('external input must be saved under external/: ' + row['path'])
    source = request.get('baseline')
    state, approved = (None, {})
    if source:
        try:
            state, approved = baseline(authority, source)
        except (ValueError, KeyError, TypeError, FileNotFoundError, sqlite3.Error) as error:
            missing.append('baseline: ' + str(error))
    route = 'product'
    if state:
        changes = request.get('changes', [])
        require(isinstance(changes, list), 'changes list required')
        ids = set()
        mapped = bool(changes) or not any(row.get('source')=='external' and approved.get(row['path'])!=row['sha256'] for row in inputs)
        if not mapped:missing.append('unmapped external input requires product review')
        for row in changes:
            require(isinstance(row, dict) and isinstance(row.get('id'), str) and row['id'].strip()
                    and row['id'] not in ids and type(row.get('semantic_change')) is bool, 'unique change id and semantic_change required')
            ids.add(row['id'])
            mapping = row.get('mapping')
            if row['semantic_change'] or not mapping:
                mapped = False
                continue
            require(isinstance(mapping, dict) and approved.get(mapping.get('path')) == mapping.get('sha256'),
                    'mapping must reference a confirmed baseline artifact')
            anchor = mapping.get('anchor')
            require(isinstance(anchor, str) and anchor.strip()
                    and anchor.encode() in evidence.file(authority, mapping['path']).read_bytes(), 'mapping anchor missing')
            require(isinstance(row.get('mapping_reviewed_by'), str) and row['mapping_reviewed_by'].strip(),
                    'professional mapping_reviewed_by required')
        if not set(scope) <= set(state['scope']):
            missing.append('scope outside confirmed product baseline')
        elif mapped:
            route = 'change' if changes else 'continue'
        if role not in {'product', 'design'} and state.get('next') != 'complete':
            missing.append('engineering requires the complete product baseline')
            route = 'product'
    elif not source:
        candidates = []
        if (role, stage) != ('product', 'P-1'):
            errors = (sqlite3.Error, OSError, ValueError, KeyError, TypeError, AttributeError)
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
                        if context.get('role') == 'product' or (
                                context.get('format') == 'matrix-review-binding/1'
                                and (authority/'management/runtime/tasks.sqlite3').is_file()):
                            manifests.append((context, row))
                    except errors:
                        continue
                if manifests:
                    # Product's final stage and covering scope take precedence over partial baselines.
                    product = Path(__file__).resolve().parents[2]/'professions/product/profession.json'
                    try:
                        final_stage = next((flow['stages'][-1] for flow in json.loads(product.read_text())['stage_flows']
                                            if flow['key'] == 'product'), None)
                    except errors:
                        final_stage = None
                    manifests.sort(key=lambda item: (
                        item[0].get('stage') == final_stage and set(scope) <= set(item[0].get('scope', [])),
                        item[0].get('stage', 'P-1'), item[1]['seq']), reverse=True)
                for _, row in manifests:
                    try:
                        candidate, _ = baseline(authority, row['ref'])
                    except errors:
                        continue
                    candidates.append((candidate, row['ref']))
                    if len(candidates) == 5:
                        break
                candidates.sort(key=lambda item: item[0].get('next') == 'complete'
                                and set(scope) <= set(item[0]['scope']), reverse=True)
        if candidates:
            missing.append('未引用已登记的产品基线：' + '；'.join(
                state['current'] + '、' + json.dumps(state['scope'], ensure_ascii=False) + '、'
                + json.dumps(reference, ensure_ascii=False, sort_keys=True) for state, reference in candidates)
                + '；在 baseline 引用后重跑 --check；新功能或语义变化照实列 changes')
        else:
            missing.append('no registered confirmed product baseline')
    # Missing a baseline is a reason to start product work, not a reason to block P-1 itself.
    allowed = role == 'product' and stage == 'P-1' or route in {'change', 'continue'}
    fatal = [m for m in missing if m not in {'no registered confirmed product baseline','unmapped external input requires product review'}]
    allowed = allowed and not fatal
    if route == 'product' and (role, stage) != ('product', 'P-1') and not (not source and candidates):
        missing.append('return to product P-1 before this stage')
    flows = [flow for path in (Path(__file__).resolve().parents[2]/'professions').glob('*/profession.json')
             for flow in json.loads(path.read_text()).get('stage_flows',[]) if flow['key']==role]
    require(len(flows)==1 and stage in flows[0]['stages'], 'registered professional stage required')
    stages=flows[0]['stages']
    result = {'schema': SCHEMA, 'request': request, 'route': route, 'allowed': bool(allowed), 'missing': missing,
            'stage_line': {'flow': role, 'total':len(stages), 'index':stages.index(stage)+1,
                           'name':stage, 'current': stage, 'scope': scope,
                           'basis': source or 'no confirmed baseline', 'status': 'ready' if allowed else 'blocked',
                           'next': stage if allowed else 'P-1'},
            'limitation': DEFINITION['limitation']}
    if not source and candidates:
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
            profession = json.loads((profession_root/'profession.json').read_text())
            name, handles = profession['name'], profession['handles']
            master_min, levels_doc = profession['levels']['master_min'], profession['levels']['doc']
            risk_doc = profession['anchors']['risk']
        except (OSError, ValueError, KeyError, TypeError) as error:
            require(False, 'owner profession basis unavailable: ' + str(error))
        require(all(isinstance(value, str) and value.strip()
                    for value in (name, master_min, levels_doc, risk_doc)), 'owner profession basis incomplete')
        require(isinstance(handles, list) and handles
                and all(isinstance(value, str) and value.strip() for value in handles), 'owner handles required')
        try:
            risk_text = (profession_root/risk_doc).read_text()
        except (OSError, ValueError) as error:
            require(False, 'owner risk basis unavailable: ' + str(error))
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


def record(root, request):
    with evidence.project_lock(root):
        result = evaluate(root, request)
        name = 'management/intake/' + evidence.digest(result) + '.json'
        return evidence.publish_immutable(root, name, json.dumps(result, ensure_ascii=False, sort_keys=True) + '\n')


def check(root, state, *, phase='entry', registry_root=None, historical=False, task_context=None):
    authority = Path(registry_root or root).resolve()
    reference = state.get('intake_basis')
    require(isinstance(reference, dict), 'record required; run intake_gate.py --check then --record')
    require(reference.get('path', '').startswith('management/intake/'), 'registered intake path required')
    result = json.loads(evidence.verify_ref(root, reference).read_text())
    require(reference['path'] == 'management/intake/' + evidence.digest(result) + '.json', 'record content address differs')
    request = result['request']
    for key in ('role', 'current', 'scope'):
        require(request.get(key) == state.get(key), 'record binds another ' + key)
    if not historical:
        current = evaluate(root, request, registry_root=authority)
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
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--check', action='store_true'); group.add_argument('--record', action='store_true')
    group.add_argument('--ref', metavar='PATH', help='print a file or trailing-slash directory input reference')
    args = parser.parse_args()
    if args.ref is not None:
        if args.request is not None:
            parser.error('--ref cannot be combined with --request')
        print(json.dumps(input_reference(args.project, args.ref), ensure_ascii=False, indent=2))
        return
    if args.request is None:
        parser.error('--request is required with --check or --record')
    request = json.loads(evidence.file(args.project, args.request).read_text())
    result = record(args.project, request) if args.record else evaluate(args.project, request)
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
