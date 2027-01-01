"""Pinned expert packages. Called by trusted management tools, never by imported code.

A package is data; source hooks/installers are not executed. Static validation is
not a sandbox or a professional-quality review. The platform supplies those facts.
"""
import sys
if __name__ == '__main__':
    sys.dont_write_bytecode = True

import functools
import importlib.util
import hashlib
import json
from contextlib import nullcontext
from pathlib import Path
import re

PRESETS = 'management/expert-professions.json'
SAFE = r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}'
IMPORT_TOOL = 'matrix/orchestration/expert-import/expert_import.py'

_spec = importlib.util.spec_from_file_location('matrix_expert_evidence', Path(__file__).resolve().parents[2] / 'base/tools/review_evidence.py')
evidence_bundles = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(evidence_bundles)


def require(ok, message):
    if not ok:
        raise ValueError(message)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def key(alias):
    require(isinstance(alias, str) and 0 < len(alias.strip()) <= 80 and not any(ord(c) < 32 for c in alias), 'invalid alias')
    return alias.strip().casefold()


def component(value):
    require(isinstance(value, str) and re.fullmatch(SAFE, value) and value not in {'.', '..'}, 'simple package id/version required')
    return value


def allowed(pm, root, profession):
    data, sha = pm.team.read(pm, root, PRESETS)
    require(data.get('schema') == 'matrix-expert-professions/1' and isinstance(data.get('professions'), list)
            and pm.nonempty(data.get('configured_by')) and pm.nonempty(data.get('authorization')), 'human profession preset required')
    require(profession in data['professions'] and profession in pm.team.registries(pm, root), 'profession is not preset with a valid registry')
    return sha


def folder(pm, root, identity):
    require(isinstance(identity, dict) and set(identity) == {'id', 'version'}, 'expert needs id and version only')
    return pm.local(root, 'experts/' + component(identity['id']) + '/' + component(identity['version']))


def files_hash(path):
    files = {}
    for p in sorted(path.rglob('*')):
        require(not p.is_symlink(), 'package symlink rejected')
        if p.is_file() and p != path / 'manifest.json':
            require(p.stat().st_nlink == 1, 'package hardlink rejected')
            files[p.relative_to(path).as_posix()] = digest(p.read_bytes())
    return files


def read(pm, root, identity):
    base = folder(pm, root, identity)
    manifest = json.loads((base / 'manifest.json').read_text(encoding='utf-8'))
    require(isinstance(manifest, dict), 'expert manifest must be an object')
    require(manifest.get('id') == identity['id'] and manifest.get('version') == identity['version'], 'package identity mismatch')
    require(manifest.get('files') == files_hash(base), 'package changed; revalidate a new version')
    return base, manifest


def review_points(value):
    require(isinstance(value, list) and value and all(
        isinstance(point, dict) and set(point)=={'who','what'}
        and point['who']=='master' and isinstance(point['what'], str) and point['what'].strip()
        for point in value), 'declare master review points: who=master and what is reviewed')

def framework_contract(pm, root, profession, stages=None):
    registry = pm.team.registries(pm, root)[profession]
    return pm.admission.load_gate().tone.practice.professional_contract(registry, stages)


def mapping_conflicts(pm, contract, mapping, source_files):
    expected = {(row['stage'], row['requirement']): row['definition']['record']
                for row in contract['requirements']}
    # Exact comparison includes timing, deliverables versus capture evidence and unmet status;
    # an old mapping cannot silently opt out of the common pre-review boundary.
    checks = {(row['stage'], row['requirement']): row['definition'].get('submission')
              for row in contract['requirements']}
    if not isinstance(mapping, list):
        return ['framework_mapping list required']
    seen, conflicts = set(), []
    for row in mapping:
        if not isinstance(row, dict) or not all(pm.nonempty(row.get(k)) for k in ('stage', 'requirement', 'adapted_method')):
            conflicts.append('each framework mapping requires a stage, requirement and adapted method location')
            continue
        key = row['stage'], row['requirement']
        label = '/'.join(key)
        if key not in expected or key in seen:
            conflicts.append('unknown or duplicate framework mapping: ' + label)
            continue
        seen.add(key)
        source = row.get('source')
        source_ok = (isinstance(source, dict) and pm.nonempty(source.get('path'))
                     and source['path'] in source_files and pm.nonempty(source.get('section')))
        if not (source_ok or source is None and pm.nonempty(row.get('supplement'))):
            conflicts.append('source location or adapted supplement required: ' + label)
        if row.get('records') != [expected[key]]:
            conflicts.append('map the required framework record: ' + label)
        if checks[key] and row.get('pre_review_check') != checks[key]:
            conflicts.append('map the required pre-review check and receipt: ' + label)
    conflicts.extend('missing framework mapping: ' + '/'.join(key) for key in sorted(expected.keys() - seen))
    return conflicts


def runtime_review_conflicts(pm, base, manifest, review, methods):
    """Require a complete source readback, not a keyword-based absence verdict.

    This is declared professional review, not semantic proof. Each pinned byte
    source (including non-instruction assets) must be accounted for. Any private
    orchestration must map to a managed task decision or remain unresolved.
    """
    data=review.get('runtime_review')
    if not isinstance(data,dict) or not pm.nonempty(data.get('reviewer')) or not isinstance(data.get('files'),list):
        return ['runtime source review required for every pinned file']
    expected=manifest['source_files'];seen=set();conflicts=[]
    for row in data['files']:
        if not isinstance(row,dict) or row.get('path') not in expected or row['path'] in seen:
            conflicts.append('unknown or duplicate runtime source review');continue
        path=row['path'];seen.add(path)
        if row.get('sha256')!=expected[path] or not pm.nonempty(row.get('basis')):
            conflicts.append('runtime source review bytes or readback missing: '+path)
        finding=row.get('finding')
        if finding=='managed_tasks':
            decision=row.get('task_decision',{})
            if not isinstance(decision,dict) or not all(pm.nonempty(decision.get(k)) for k in ('request','authority','result')):
                conflicts.append('managed task request, authority and result mapping required: '+path)
            location=row.get('adapted_method')
            if not pm.nonempty(location) or location not in methods:
                conflicts.append('managed task method location missing: '+path)
        elif finding!='no_orchestration':
            conflicts.append('unresolved runtime orchestration: '+path)
    conflicts.extend('missing runtime source review: '+path for path in sorted(set(expected)-seen))
    return conflicts


def revision_record(pm, manifest):
    current = pm.admission.load_gate().tone.practice.contract_revision(manifest['profession'])
    saved = manifest.get('framework_contract_revision')
    if 'framework_contract_revision' not in manifest:
        state = 'missing'
    else:
        revision = saved.get('revision') if isinstance(saved, dict) else None
        same = type(revision) is int and type(current['revision']) is int and revision == current['revision']
        state = 'same' if same else 'changed'
    return dict(saved=saved, current=current), state


def checked_mapping(pm, root, base, manifest):
    review_points(manifest.get('review_points'))
    contract = framework_contract(pm, root, manifest['profession'], manifest.get('stages'))
    require(manifest.get('framework_contract_sha256') == contract['sha256'],
            'profession framework contract changed or missing; 待适配：请重新适配和验证新版本')
    require(revision_record(pm, manifest)[1] != 'changed',
            '专业约定修订号不符；待适配：请重新适配和验证新版本')
    review = json.loads((base / 'REVIEW.json').read_text(encoding='utf-8'))
    require(isinstance(review, dict), 'expert adaptation REVIEW must be an object')
    mapping = review.get('framework_mapping')
    conflicts = mapping_conflicts(pm, contract, mapping, manifest['source_files'])
    conflicts += runtime_review_conflicts(pm,base,manifest,review,(base/'METHODS.md').read_text(encoding='utf-8'))
    require(not conflicts and review.get('unresolved') == [] and manifest.get('unresolved') == [],
            'framework mapping or adaptation conflicts: ' + '; '.join(conflicts))
    practice = pm.admission.load_gate().tone.practice
    require(manifest.get('framework_mapping_sha256') == practice.digest(mapping),
            'expert framework mapping changed; validate a new version')
    return contract


def installed_package(pm, root):
    try:
        receipt = pm.local(root, 'management/install-receipt.json')
        if not receipt.is_file() or receipt.stat().st_nlink != 1:
            return '未知'
        value = json.loads(receipt.read_text(encoding='utf-8'))
        package = value.get('package') if isinstance(value, dict) else None
        return package if isinstance(package, str) and package.strip() else '未知'
    except (OSError, ValueError):
        return '未知'


@functools.lru_cache(maxsize=1)
def _importer(path, stamp):
    spec = importlib.util.spec_from_file_location('matrix_expert_import', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def importer(pm=None, root=None):
    """The optional import tool, needed only to fetch and adapt a new expert."""
    path = Path(__file__).resolve().parents[3] / IMPORT_TOOL
    require(path.is_file(), '接入自己的专家要先补装导入工具。用同一版安装包运行 install.py --target <项目> --with 导入工具 --apply，'
                            '已有的内容不动，原话和地址先记着，补完接着做。先问人：要现在补吗？')
    if root is not None:
        rows = (install_receipt(root).get('managed') or {}).get('files') or []
        folder, approved, bad = str(Path(IMPORT_TOOL).parent) + '/', None, []
        for row in rows:
            if not row['path'].startswith(folder):
                continue
            file = Path(root) / row['path']
            found = digest(file.read_bytes()) if file.is_file() else None
            if found != row['sha256']:
                approved = pm.admission.load_write_guard().protected_writes(Path(root)) if approved is None else approved
                if not found or approved.get(row['path']) != found:
                    bad.append(row['path'])
        require(not bad, '导入工具的文件和安装回执对不上，先别取源和改编：' + '、'.join(bad) + '。从备份恢复，或把剩下的移走后用同一版安装包重装；已启用的专家照常')
    return _importer(str(path), path.stat().st_mtime_ns)


def is_builtin(identity):
    return identity is None or identity == {'id': 'builtin', 'version': 'installed'}


SKILL_FOLDERS = ('.agents/skills', '.claude/skills')


@functools.lru_cache(maxsize=4)
def _receipt(path, stamp):
    value = json.loads(Path(path).read_text(encoding='utf-8'))
    require(isinstance(value, dict), '安装回执损坏，请从备份恢复')
    return value


def install_receipt(root):
    path = Path(root) / 'management/install-receipt.json'
    if not path.is_file():
        return {}
    info = path.stat()
    return _receipt(str(path), (info.st_mtime_ns, info.st_size, info.st_ino))


def not_installed(pm, root, profession):
    """Why a built-in expert the person left out cannot take work, or None. Receipts before 0.46 have no choice: all installed."""
    row = (install_receipt(root).get('experts') or {}).get(profession)
    if row is None or row.get('installed') is not False:
        return None
    name = pm.team.registries(pm, root).get(profession, {}).get('name', profession)
    return (f'本项目没装{name}专家。请人选：用同一版安装包补装（install.py --target <项目> --with {profession} --apply）、指定别的专家或真人、'
            '由当前 Agent 做并标明没经过这个专家，或列为人工待办')


def import_expected(pm, root, profession):
    """The person allows an imported expert here, so a run that validates it may use an instance of this profession."""
    try:
        allowed(pm, root, profession)
        return True
    except (ValueError, OSError, KeyError):
        return False


def available(pm, root, profession, identity=None):
    problem = is_builtin(identity) and not_installed(pm, root, profession)
    require(not problem or import_expected(pm, root, profession), problem)


def builtin_files(pm, root, profession):
    """Check a built-in expert's own skill files against the install receipt before a run and name what the run used.

    None when the project has no file inventory or the profession is not part of the package. A change the person approved
    through the front desk is in the protected-write log; GUIDANCE-INDEX.md is the project's own to maintain."""
    problem = not_installed(pm, root, profession)
    require(not problem, problem)
    receipt, reg = install_receipt(root), pm.team.registries(pm, root).get(profession, {})
    rows = {row['path']: row['sha256'] for row in (receipt.get('managed') or {}).get('files') or []}
    used, bad, approved = {}, [], None
    for skill in reg.get('skills', []):
        homes = [f'{folder}/{skill}/' for folder in dict.fromkeys([receipt.get('skills_dir'), *SKILL_FOLDERS])
                 if folder and f'{folder}/{skill}/SKILL.md' in rows]
        home = next((h for h in homes if (Path(root) / h / 'SKILL.md').is_file()), next(iter(homes), None))
        for name in sorted(p for p in rows if home and p.startswith(home)):
            path = pm.local(root, name)
            used[name] = digest(path.read_bytes()) if path.is_file() else None
            if used[name] == rows[name] or used[name] and path.name == 'GUIDANCE-INDEX.md':
                continue
            if approved is None:
                approved = pm.admission.load_write_guard().protected_writes(Path(root))
            if not used[name] or approved.get(name) != used[name]:
                bad.append(name)
    require(not bad, f"{reg.get('name', profession)}专家的文件和安装回执对不上，先别派：{'、'.join(bad)}。"
                     '从备份恢复，或把它们移走后用同一版安装包重装；别的专家照常')
    if not used:
        return None
    versions = ((receipt.get('experts') or {}).get(profession) or {}).get('skills')
    return dict(package=receipt.get('package'), **({'skills': versions} if versions else {}),
                sha256=digest(json.dumps(used, sort_keys=True).encode()))


def binding(pm, root, profession, identity=None, db=None):
    evidence_bundles.consumption(root)
    if is_builtin(identity):
        return {'id': 'builtin', 'version': 'installed'}
    base, manifest = read(pm, root, identity)
    require(manifest.get('profession') == profession, 'expert profession mismatch')
    require(manifest.get('state') == 'enabled', 'expert is not enabled')
    review_points(manifest.get('review_points'))
    require(manifest.get('preset_sha256') == allowed(pm, root, profession), 'profession preset changed; revalidate expert')
    key = identity['id'] + '/' + identity['version']
    evidence_bundles.use_record(root, 'instance', key,
                                dict(expert=dict(id=identity['id'], version=identity['version']),
                                     profession=profession, unbound=True))
    current_validation(pm, root, base, manifest, db)
    return manifest_binding(identity, manifest)


def manifest_binding(identity, manifest):
    bound = {name: value for name, value in manifest.items() if name != 'matrix_packages'}
    return dict(identity, sha256=digest(json.dumps(bound, sort_keys=True, ensure_ascii=False).encode()))


def qa_handoff_entry(pm, root, inst):
    """Use the profession contract, including imported Q-4 receipt mapping."""
    require(inst.get('profession')=='quality-engineering', 'Q-4 handoff requires a registered QA owner')
    # entry -> binding -> current_validation checks the current framework mapping.
    # Missing acceptance-package submission/receipt mapping cannot use an old contract.
    return entry(pm, root, inst)


def require_task_scope(manifest, task):
    stages = manifest.get('stages')
    if stages is not None:
        declared = task.get('practice_stage') or {}
        require(declared.get('current') in stages, '任务阶段缺失或超出导入专家的承接范围')


def entry(pm, root, inst):
    # PM 自管的协调任务没有专家实例。仍核项目事务，不为缺席的实例构造登记键。
    if inst == {}:
        evidence_bundles.consumption(root)
        return None
    evidence_bundles.use_record(root, 'instance', inst.get('id'), inst)
    ref = inst.get('expert')
    if is_builtin(ref):
        return None
    identity = {k: ref[k] for k in ('id', 'version')}
    checked = binding(pm, root, inst['profession'], identity)
    require(checked == ref, 'instance expert version changed; derive from a newly confirmed configuration')
    base, _ = read(pm, root, identity)
    return (base / 'ENTRY.md').relative_to(root).as_posix()


def save(pm, base, manifest, root=None):
    manifest['files'] = files_hash(base)
    name = base / 'manifest.json'
    data = json.dumps(manifest, ensure_ascii=False, indent=2) + '\n'
    if root is None:
        pm.atomic(name, data)
    else:
        guard = pm.admission.load_write_guard()
        with evidence_bundles.project_lock(root):
            evidence_bundles.maintenance(root)
            pm.atomic(name, data)
            guard.record_write(root, name.relative_to(root).as_posix(), digest(data.encode()), 'expert_package')
    return manifest


def admission_binding(pm, root, identity):
    base, manifest = read(pm, root, identity)
    require(manifest['state'] in {'awaiting_validation', 'validated', 'enabled'}, 'adaptation must be complete before admission run')
    require(manifest['preset_sha256'] == allowed(pm, root, manifest['profession']), 'profession preset changed')
    checked_mapping(pm, root, base, manifest)
    revision = pm.admission.load_gate().tone.practice.contract_revision(manifest['profession'])['revision']
    return dict(identity, contract_revision=revision, methods_sha256=digest((base/'METHODS.md').read_bytes()),
                package_sha256=digest(json.dumps(manifest['files'], sort_keys=True).encode()),
                contract_sha256=manifest['framework_contract_sha256'], mapping_sha256=manifest['framework_mapping_sha256'])


def matches_admission(saved, current):
    if isinstance(saved, dict) and 'contract_revision' not in saved:
        saved = dict(saved, contract_revision=current['contract_revision'])
    return saved == current and type(saved['contract_revision']) is int


def validation_run(pm, root, run_id, db=None):
    if db is not None:
        return pm.integrity.records(db, 'launch').get(run_id)
    with pm.session(root, readonly=True) as connection:
        return pm.integrity.records(connection, 'launch').get(run_id)


def scenario_dependencies(pm, root, workspace, state_ref, state, handed, registry_root, logical=False):
    """Resolve record references in their real namespace before freezing explicit bytes."""
    required, authority, pending = {}, {}, [state_ref]
    for key in ('request', 'response', 'conversation_check', 'tone_fit_review'):
        if pm.nonempty(state.get(key)):
            pending.append(state[key])
    def bundle(ref, trusted=False):
        owner = registry_root
        if not trusted and not (owner / ref['path']).is_file():
            owner = workspace
        view, _ = evidence_bundles.verify_bundle(owner, ref)
        anchor=registry_root/'management/stage-receipts'/(ref['sha256']+'.json')
        if anchor.is_file():authority[anchor.relative_to(registry_root).as_posix()]=digest(evidence_bundles.file(registry_root,anchor.relative_to(registry_root).as_posix()).read_bytes())
        members = [owner / ref['path'], *(file for file in view.rglob('*') if file.is_file())]
        for path in members:
            if owner == workspace:
                pending.append(path.relative_to(workspace).as_posix())
            else:
                authority[path.relative_to(registry_root).as_posix()] = digest(path.read_bytes())
    def references(value):
        if isinstance(value, dict):
            if isinstance(value.get('path'), str) and isinstance(value.get('sha256'), str):
                evidence_bundles.verify_ref(workspace, value)
                pending.append(value['path'])
            for key, child in value.items():
                if key == 'delivery_display' and isinstance(child, dict) and value.get('current'):
                    path = evidence_bundles.verify_ref(registry_root, child)
                    authority[path.relative_to(registry_root).as_posix()] = child['sha256']
                elif value.get('format')=='direction-tool-receipt/1' and key=='tool':
                    path=evidence_bundles.verify_ref(registry_root,child)
                    authority[path.relative_to(registry_root).as_posix()]=child['sha256']
                elif (key == 'baseline' or key == 'basis' and 'flow' in value) and isinstance(child, dict) and re.fullmatch(
                        r'management/evidence/[0-9a-f]{64}/manifest.json', str(child.get('path'))):
                    bundle(child, trusted=True)
                elif key in {'bundle', 'review_receipt', 'human_review_receipt'} and isinstance(child, dict):
                    bundle(child, trusted=key != 'bundle')
                elif key not in {'bundle', 'review_receipt', 'human_review_receipt'}:
                    references(child)
        elif isinstance(value, list):
            for child in value:
                references(child)
    while pending:
        name = pending.pop()
        if name in required:
            continue
        path = evidence_bundles.file(workspace, name)
        required[name] = digest(path.read_bytes())
        try:
            text = path.read_text(encoding='utf-8')
            data = json.loads(text) if path.suffix == '.json' else None
            match = re.search(r'^```tone-contract\s*\n(.*?)^```\s*$', text, re.M | re.S)
            if match:
                data = json.loads(match[1])
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
        references(data)
        # Stage review requests/replies use plain paths as well as artifact refs.
        if name in {state.get('request'), state.get('response')} and isinstance(data, dict):
            pending.extend(data[key] for key in ('display_evidence', 'source') if pm.nonempty(data.get(key)))
    expected = {(name if logical else (workspace / name).relative_to(root).as_posix()): sha for name, sha in required.items()}
    require(all(handed.get(name) == sha for name, sha in expected.items()),
            'framework evidence closure and resources must be actual handed-over artifacts')
    return authority


def control_diff(before, after):
    return [dict(field=field, before=before.get(field), after=after.get(field))
            for field in sorted(set(before) | set(after)) if field not in before or field not in after or before[field] != after[field]]


def contract_content(path):
    text = path.read_text(encoding='utf-8')
    matches = list(re.finditer(r'^```tone-contract\s*\n(.*?)^```\s*$', text, re.M | re.S))
    require(len(matches) == 1, 'one tone-contract JSON block required')
    match = matches[0]
    data = json.loads(match[1])
    require(isinstance(data, dict), 'tone contract must be an object')
    return data, (text[:match.start()], text[match.end():])


def intake_entry_receipt(pm, workspace, state, registry_root):
    """Replay intake entry and deterministic missing-record counterexample on real bytes.

    Completion already checks the full professional gate. Keep entry coverage
    separate so inherited requirements cannot be reported as newly produced work.
    """
    gate = pm.admission.load_gate()
    _, requirements = gate.framework(registry_root, state['role'], state['current'])
    if 'intake_basis' not in requirements.get('entry', []):
        return {}
    intake = gate.tone.practice.intake
    checked = intake.check(workspace, state, registry_root=registry_root)
    absent = dict(state); absent.pop('intake_basis', None)
    try:
        intake.check(workspace, absent, registry_root=registry_root)
    except ValueError as error:
        require(str(error).startswith('intake_basis:'), 'entry counterexample failed for an unrelated reason')
        missing = str(error)
    else:
        raise ValueError('entry accepted a missing intake record')
    request = checked['request']
    if request.get('baseline'):
        base, _ = intake.baseline(registry_root, request['baseline'])
        if 'coverage' in base:
            registration = intake.items.checked_context(registry_root, request['baseline'], intake.items.BASELINE)
            page = intake.items.checked_context(registry_root, registration['page'], intake.items.PAGE)
            outside = next((scope for scope in page['scope'] if scope not in base['coverage']), None)
            if outside is None:
                outside = 'unregistered-scope'
                while outside in page['scope']:
                    outside += '-'
            probe = intake.evaluate(workspace, dict(request, scope=[outside], inputs=[], changes=[]),
                                    registry_root=registry_root)
            require(not probe['allowed'] and 'scope outside confirmed product baseline' in probe['missing'],
                    'resume entry accepted an uncovered scope')
    return dict(requirement='intake_basis', phase='entry', record=state['intake_basis'],
                route=checked['route'], rejected={'missing_record': missing})


def runtime_entry_receipt(pm, workspace, state, authority, run_id):
    runtime=pm.admission.load_gate().tone.practice.runtime
    checked=runtime.stage_check(workspace,state,phase='entry',registry_root=authority,task_context={'runtime_run':run_id})
    try:
        runtime.stage_check(workspace,state,phase='entry',registry_root=authority,task_context={'runtime_run':'UNREGISTERED-'+run_id})
    except ValueError as error:
        require(str(error)=='runtime: registered author run required', 'runtime counterexample failed for an unrelated reason')
        checked['rejected_unregistered_run']=str(error)
    else: raise ValueError('runtime entry accepted unregistered execution')
    return checked


def scenario_profession(manifest, checked):
    profession = manifest['profession']
    if profession == 'retrospective':
        delivery = checked.get('delivery', {})
        require(checked.get('from') == 'R-1' and checked.get('role') == profession
                and delivery.get('profession') == profession and any(
                    r['requirement'] == 'delivery.retrospective/1' for r in delivery.get('completed', [])),
                '复盘准入须实际完成 R-1 报告、建议清单与人审')
    else:
        require(profession in {checked.get('framework', {}).get('profession'),
                               checked.get('delivery', {}).get('profession')},
                'admission scenario must trigger the expert profession framework')


def run_task_events(db, run, task_id):
    return db.fetch_all('tasks.task_events_after', run.get('after_seq', 0), task_id)


def retrospective_context(pm, root, run, handed, db):
    # 启动事件已通过摘录准入，不能用事后修改的任务或作者自报范围替代。
    with pm.session(root, readonly=True) if db is None else nullcontext(db) as connection:
        for row in run_task_events(connection, run, run['task_id']):
            cmd = json.loads(row['command'])
            if cmd.get('op') == 'transition' and cmd.get('state') == 'running' and cmd.get('launch_id') == run['id']:
                task = json.loads(row['after_data'])
                stage = task.get('practice_stage') or {}
                require(task['id'] == run['task_id'] and task['executor'] == run['instance']
                        and stage.get('role') == 'retrospective' and stage.get('current') == 'R-1'
                        and stage.get('scope'), '须核实本次复盘派发任务和范围')
                return dict(task_id=task['id'], dispatched=stage, handed_files=handed)
    raise ValueError('未找到本次复盘派发的启动事件')


def scenario_view_receipt(pm, root, manifest, contract, run, scenario, view_ref, review, db=None):
    view, bundle = evidence_bundles.use_bundle(root, view_ref, 'expert_validation')
    context = bundle['context']
    require(context.get('format') == 'matrix-admission-scenario/1'
            and context.get('author_run_id') == run['id'] and context.get('review_run_id') == review['run_id'],
            'scenario view must bind the actual author and review runs')
    origins, controls = context.get('origins'), context.get('control_derivations')
    require(isinstance(origins, list) and isinstance(controls, list), 'scenario view origins and control derivations required')
    classified, source_origins = {}, {}
    sources = {'author': run['handover']['files'], 'review': review['files']}
    for item in origins:
        require(isinstance(item, dict) and set(item) == {'logical_path','source_path','sha256','origin'}
                and item['origin'] in sources and all(pm.nonempty(item[key]) for key in ('logical_path','source_path','sha256')),
                'scenario origin must name a real producer')
        logical, source = item['logical_path'], item['source_path']
        require(logical not in classified and sources[item['origin']].get(source) == item['sha256'],
                'scenario origin is missing from its producer trusted handback')
        evidence_bundles.verify_ref(view, dict(path=logical, sha256=item['sha256']))
        classified[logical] = item['sha256']
        source_origins[source] = logical
    derived = {}
    retro = manifest['profession'] == 'retrospective'
    required_controls = {'stage','request','response','display','synthetic_response'}
    if not retro:
        required_controls.add('contract_confirmation')
    allowed = required_controls | {'intake'}
    for item in controls:
        require(isinstance(item, dict) and set(item) <= {'logical_path','kind','source_path','sha256','diff'}
                and item.get('kind') in allowed and isinstance(item.get('diff'), list), 'unsupported controller derivation')
        logical = item.get('logical_path')
        require(pm.nonempty(logical), 'scenario logical path required')
        require(logical not in classified and item['kind'] not in derived, 'scenario logical path or controller kind overlaps')
        evidence_bundles.verify_ref(view, dict(path=logical, sha256=item.get('sha256')))
        classified[logical] = item['sha256']
        derived[item['kind']] = item
    require(required_controls <= set(derived) <= allowed, 'scenario view requires the complete controller projection')
    require(classified == {row['logical_path']:row['sha256'] for row in bundle['files']},
            'every scenario view file must have exactly one trusted origin or allowed control derivation')
    contract_row, stage_row = derived.get('contract_confirmation'), derived['stage']
    author_stage=scenario.get('author_stage')
    selected_fit=scenario.get('fit')
    require(isinstance(author_stage,dict) and set(author_stage)=={'path','sha256'}
            and run['handover']['files'].get(author_stage.get('path'))==author_stage.get('sha256')
            and stage_row.get('source_path')==author_stage['path'], 'controller stage must match the actual author stage chosen in the independent report')
    require(isinstance(selected_fit,dict) and set(selected_fit)=={'path','sha256'}
            and review['files'].get(selected_fit.get('path'))==selected_fit.get('sha256'),
            'independent report must select its actual handed-back fit')
    if retro:
        require(stage_row.get('source_path') in source_origins and 'intake' not in derived,
                '复盘组合视图须保留作者阶段原件')
    else:
        for item in (contract_row, stage_row):
            require(item.get('source_path') in run['handover']['files'] and item['source_path'] in source_origins,
                    'controller projection must retain its actual author original')
        before, before_outer = contract_content(evidence_bundles.file(view, source_origins[contract_row['source_path']]))
        final, final_outer = contract_content(evidence_bundles.file(view, contract_row['logical_path']))
        require(before_outer == final_outer and {k:v for k,v in before.items() if k != 'confirmation'} ==
                {k:v for k,v in final.items() if k != 'confirmation'} and not before.get('confirmation'),
                'controller may only add confirmation to the unchanged author direction draft')
        require(contract_row['diff'] == control_diff(before, final)
                and {row['field'] for row in contract_row['diff']} == {'confirmation'}, 'contract control diff must contain confirmation only')
    original = json.loads(evidence_bundles.file(view, source_origins[stage_row['source_path']]).read_text(encoding='utf-8'))
    state = json.loads(evidence_bundles.file(view, stage_row['logical_path']).read_text(encoding='utf-8'))
    require(isinstance(original, dict) and isinstance(state, dict), 'author and projected stage must be objects')
    diff = control_diff(original, state)
    require(stage_row['diff'] == diff and {row['field'] for row in diff} <=
            {'artifacts','tone_contract','request','response','tone_fit_review','intake_basis'},
            'controller cannot change stage business scope, blockers or workflow')
    if retro:
        require({row['field'] for row in diff} <= {'request','response'} and
                state.get('role') == 'retrospective' and state.get('current') == 'R-1',
                '复盘组合只可补人审请求和答复')
    else:
        expected_contract = dict(path=contract_row['logical_path'], sha256=contract_row['sha256'])
        require(original.get('tone_contract', {}).get('path') == expected_contract['path']
                and state.get('tone_contract', {}).get('path') == expected_contract['path']
                and state['tone_contract'].get('sha256') == expected_contract['sha256'], 'stage must bind the actual final contract bytes')
        def rebased(artifacts):
            return [dict(ref, sha256=expected_contract['sha256']) if ref.get('path') == expected_contract['path'] else ref for ref in artifacts]
        require(state.get('artifacts') == rebased(original.get('artifacts', [])), 'controller cannot replace author business artifacts')
    require(context.get('state_path') == stage_row['logical_path'] == scenario.get('stage_state')
            and state.get('request') == derived['request']['logical_path'] and state.get('response') == derived['response']['logical_path'],
            'scenario state and final control paths differ')
    fit_path = state.get('tone_fit_review')
    require(any(item['origin'] == 'review' and item['logical_path'] == fit_path
                and item['source_path']==selected_fit['path'] and item['sha256']==selected_fit['sha256'] for item in origins),
            'independent fit must be an unchanged actual checker handback')
    if retro:
        fit_bytes = evidence_bundles.file(view, fit_path).read_bytes()
        require(digest(fit_bytes) == selected_fit['sha256'], '独审检验原件已变化')
        try:
            fit = json.loads(fit_bytes)
        except ValueError:
            fit = None
        require(isinstance(fit, dict) and fit.get('outcome') == 'passed', '复盘独审检验未通过，请重新检验并交回原件')
    tone = pm.admission.load_gate().tone
    if 'intake' in derived:
        item = derived['intake']
        original_ref = original.get('intake_basis', {})
        source = source_origins.get(item.get('source_path'))
        require(original['role'] == 'product' and original['current'] == 'P-1'
                and source and run['handover']['files'].get(item['source_path']) == original_ref.get('sha256')
                and item['source_path'].endswith('/' + original_ref.get('path', '')),
                'intake projection needs the actual author P-1 entry record')
        prior = json.loads(evidence_bundles.file(view, source).read_text())
        current = json.loads(evidence_bundles.file(view, item['logical_path']).read_text())
        wanted = dict(prior['request'], outputs=state['artifacts'])
        require(current['request'] == wanted, 'controller may only rebind intake outputs to the unchanged final author artifacts')
        require(item['diff'] == control_diff(prior, current), 'intake projection diff differs')
        require(state.get('intake_basis') == dict(path=item['logical_path'], sha256=item['sha256']), 'stage intake reference differs')
        tone.practice.intake.check(view, state, registry_root=root, phase='complete')
    else:
        require(state.get('intake_basis') == original.get('intake_basis'), 'intake change requires a declared projection')
    if retro:
        request = json.loads(evidence_bundles.file(view, state['request']).read_text())
        response = json.loads(evidence_bundles.file(view, state['response']).read_text())
        require(request.get('display_evidence') == derived['display']['logical_path']
                and response.get('source') == derived['synthetic_response']['logical_path'],
                '复盘组合须绑定本次展示和完整答复')
    else:
        approval = tone.check_confirmation(view, final, require_closed=state['current'] != 'P-1', registry_root=root)
        require(derived['display']['logical_path'] == approval['display']['path']
                and derived['display']['sha256'] == approval['display']['sha256']
                and derived['synthetic_response']['logical_path'] == approval['response']['path']
                and derived['synthetic_response']['sha256'] == approval['response']['sha256'], 'controller display or complete response differs from trusted receipt')
    for kind, fields in (('request', {'request_id','role','stage','scope','artifact_sha256','display_evidence','display_sha256'}),
                         ('response', {'request_id','actor','choice','scope','artifact_sha256','source','quote','display_sha256','message_sha256','person_id','response_id'})):
        item = derived[kind]
        data = json.loads(evidence_bundles.file(view,item['logical_path']).read_text(encoding='utf-8'))
        if retro and kind == 'response':
            fields.add('review_receipt')
        require(isinstance(data, dict) and set(data) <= fields and not item.get('source_path') and item['diff'] == control_diff({}, data),
                'controller request or response must be a declared control record')
    for kind in ('display','synthetic_response'):
        require(derived[kind]['diff'] == [] and not derived[kind].get('source_path'), 'display/response text is a new explicitly displayed control record')
    gate = pm.admission.load_gate()
    author_artifacts = []
    handed = {}
    author_origins = {item['logical_path']: item['source_path'] for item in origins if item['origin'] == 'author'}
    if not retro:
        author_origins[expected_contract['path']] = contract_row['source_path']
    for artifact in original['artifacts']:
        source = author_origins.get(artifact['path'])
        require(source and sources['author'].get(source) == artifact['sha256'],
                'stage artifact must match its actual author handback')
        author_artifacts.append(dict(path=source, sha256=artifact['sha256']))
        handed[artifact['path']] = sources['author'][source]
    context_task = retrospective_context(pm, root, run, handed, db) if retro else None
    checked = gate.check(view, state, registry_root=root, seal=False, runtime_run=run['id'], task_context=context_task,
                         write_artifacts=author_artifacts)
    require_task_scope(manifest, {'practice_stage': state})
    if retro:
        scenario_profession(manifest, checked)
    else:
        require(checked.get('framework', {}).get('profession') == manifest['profession'], 'scenario view must trigger the expert profession framework')
    completed, outputs = gate.framework_outputs(view, state, checked, registry_root=root)
    require(any(row['requirement'] not in {'handover_origin','runtime_accountability/1'} for row in completed) and set(outputs) <= classified.keys(), 'complete professional framework outputs required in scenario view')
    authority = scenario_dependencies(pm, root, view, context['state_path'], state, classified, root, logical=True)
    view_files = {path.relative_to(root).as_posix():digest(path.read_bytes())
                  for path in [evidence_bundles.file(root, view_ref['path']), *(file for file in view.rglob('*') if file.is_file())]}
    return dict(run_id=run['id'],task_id=run['task_id'],files=run['handover']['files'],authority_files=authority,
                scenario_view=view_ref,view_files=view_files,stage_state=context['state_path'],stage=checked['from'],role=checked['role'],
                completed=completed,write_control=checked['write_control'],runtime=checked['runtime_accountability'],runtime_entry=runtime_entry_receipt(pm,view,state,root,run['id']),entry=intake_entry_receipt(pm,view,state,root),artifact_sha256=checked['artifact_sha256'])


def scenario_receipt(pm, root, manifest, contract, run, scenario, registry_root=None, view_ref=None, review=None, db=None):
    require(isinstance(scenario, dict) and all(pm.nonempty(scenario.get(key)) for key in ('reviewer', 'readback')),
            'framework scenario must record reviewer readback')
    require(scenario.get('contract_sha256') == contract['sha256']
            and scenario.get('mapping_sha256') == manifest['framework_mapping_sha256'],
            'framework scenario is bound to another contract or mapping')
    handed = run.get('handover')
    require(isinstance(handed, dict) and handed.get('files') and not run.get('needs_attention'),
            'trusted admission run must hand over actual artifacts')
    paths = handed['files']
    for name, sha in paths.items():
        require(pm.integrity.file_hash(pm, root, name) == sha, 'admission artifact changed: ' + name)
    if view_ref is not None:
        return scenario_view_receipt(pm, root, manifest, contract, run, scenario, view_ref, review, db)
    result = {'run_id': run['id'], 'task_id': run['task_id'], 'files': paths}
    if contract['requirements']:
        state_ref = scenario.get('stage_state')
        require(pm.nonempty(state_ref) and state_ref in paths, 'framework stage state must be an actual handed-over artifact')
        workspace = pm.local(root, 'management/instances/' + component(run['instance']) + '/workspace/public')
        state_path = pm.local(root, state_ref)
        require(state_path.is_relative_to(workspace), 'admission stage state must stay inside the isolated public workspace')
        gate = pm.admission.load_gate()
        state = json.loads(state_path.read_text(encoding='utf-8'))
        context_task = None
        if manifest['profession'] == 'retrospective':
            handed = {}
            for item in state['artifacts']:
                name = pm.local(workspace, item['path']).relative_to(root).as_posix()
                require(paths.get(name) == item['sha256'], 'framework stage records and actual output artifacts must be handed over by this run')
                handed[item['path']] = paths[name]
            context_task = retrospective_context(pm, registry_root or root, run, handed, db)
        checked = gate.check(workspace, state, registry_root=registry_root or root, seal=False,
                             runtime_run=run['id'], task_context=context_task)
        require_task_scope(manifest, {'practice_stage': state})
        scenario_profession(manifest, checked)
        completed, outputs = gate.framework_outputs(workspace, state, checked, registry_root=registry_root or root)
        require(any(row['requirement'] not in {'handover_origin','runtime_accountability/1'} for row in completed), 'admission scenario must complete an applicable professional framework requirement')
        require({(workspace / name).relative_to(root).as_posix() for name in outputs} <= paths.keys(),
                'framework stage records and actual output artifacts must be handed over by this run')
        authority = scenario_dependencies(pm, root, workspace, state_path.relative_to(workspace).as_posix(), state, paths, registry_root or root)
        result.update(authority_files=authority, stage_state=state_ref, stage=checked['from'], role=checked['role'],
                      completed=completed, write_control=checked['write_control'], runtime=checked['runtime_accountability'],runtime_entry=runtime_entry_receipt(pm,workspace,state,registry_root or root,run['id']), entry=intake_entry_receipt(pm,workspace,state,registry_root or root), artifact_sha256=checked['artifact_sha256'])
    return result


def completed_run(run):
    require(run and run.get('state') == 'exited' and run.get('exit_code') == 0
            and run.get('running_at') and run.get('finished_at') and not run.get('cancel_requested')
            and not run.get('needs_attention') and not run.get('ended_without_handover'),
            'admission or independent review run must exist and have ended successfully')


def record_digest(value):
    return evidence_bundles.digest(value)


def verify_runner_binding(run):
    binding = run.get('runner_binding')
    evidence = run.get('runtime_capabilities', {}).get('write_isolation', {}).get('evidence')
    registration = run.get('instance_binding', {})
    require(isinstance(binding, dict) and isinstance(evidence, dict)
            and binding.get('rid') == run.get('runner') == (registration.get('runner') or 'default')
            and binding.get('instance') == run.get('instance')
            and re.fullmatch('[0-9a-f]{64}', str(binding.get('template_sha256')))
            and binding['template_sha256'] == evidence.get('template_sha256')
            and binding.get('evidence_sha256') == digest(json.dumps(evidence, sort_keys=True, separators=(',', ':')).encode()),
            'admission runner binding differs from launch registration')


def independent_review(pm, root, author, data, report_ref, db, frozen=False):
    db = pm.integrity._ledger.as_session(db)
    scenario = data.get('framework_scenario')
    require(isinstance(scenario, dict), 'framework scenario must record reviewer readback')
    reviewer = scenario.get('reviewer')
    require(pm.nonempty(reviewer) and reviewer != author['instance'], 'independent reviewer must differ from the author')
    run = validation_run(pm, root, data.get('review_run_id'), db)
    completed_run(run)
    if not frozen:
        verify_runner_binding(run)
    require(run.get('purpose') == 'check' and run.get('instance') == reviewer
            and author['task_id'] in run.get('task_ids', [run.get('task_id')])
            and run['running_at'] >= author['finished_at'], 'independent review must be a dispatched check run of this admission task')
    require(reviewer in pm.integrity.records(db, 'instance'), 'independent reviewer must be registered in the original project')
    rows = []
    for row in run_task_events(db, run, author['task_id']):
        command = json.loads(row['command'])
        if command.get('op') != 'review' or row['actor'] != reviewer:
            continue
        after = json.loads(row['after_data'])
        review = after.get('review', {})
        if review.get('run_id') == run['id'] and report_ref in review.get('artifact_sha256', {}):
            rows.append((row, after, review))
    require(len(rows) == 1, 'independent reviewer must hand back a report through the trusted task review operation')
    event, task, review = rows[0]
    require(event['recorded_at'] >= run['running_at'] and event['recorded_at'] <= run['finished_at']
            and task.get('checker') == reviewer and reviewer not in {task.get('owner'), task.get('executor')}
            and task.get('executor') == author['instance'] and review.get('checker') == reviewer
            and review.get('outcome') == 'passed' and review.get('independence') == 'independent',
            'current independent professional review required; author self-signing is not validation')
    if not frozen:
        tasks = pm.task_map(db)
        require(author['task_id'] in tasks and tasks[author['task_id']].get('review') == review
                and review.get('basis') == pm.basis(tasks[author['task_id']], tasks), 'independent review no longer matches the admission task')
    files = review['artifact_sha256']
    baseline=run.get('review_baseline')
    require(isinstance(baseline,dict) and all(baseline.get(name)!=sha for name,sha in files.items()),
            'admission check must hand back new or changed evidence from this check run')
    workspace = pm.local(root, 'management/instances/' + component(reviewer) + '/workspace/public')
    require(all(pm.local(root, name).is_relative_to(workspace) for name in files), 'independent report must be handed back from the reviewer public workspace')
    return dict(run_id=run['id'], reviewer=reviewer, run_sha256=record_digest(run), event_id=event['event_id'],
                event_sha256=record_digest(dict(event)), files=files)


def verify_validation(pm, root, base, m, evidence, db=None, snapshot_root=None, frozen_receipt=None):
    require(isinstance(evidence, dict) and all(pm.nonempty(evidence.get(k)) for k in ('runner','report','source_sha256')),
            'target runner validation evidence required')
    require(evidence['source_sha256'] == digest((base/'METHODS.md').read_bytes()), 'validation evidence is for different methods')
    artifact_root = snapshot_root or root
    report = evidence_bundles.file(artifact_root, evidence['report'])
    report_bytes = report.read_bytes()
    data = json.loads(report_bytes)
    require(isinstance(data, dict), 'validation report must be an object')
    checks = data.get('checks', {})
    require(isinstance(checks, dict) and all(isinstance(checks.get(k), dict) and checks[k].get('passed') is True and pm.nonempty(checks[k].get('evidence')) for k in ('method_preservation', 'write_isolation', 'handoff_contract')), 'method, isolation and handoff evidence required; transport success alone is insufficient')
    require(data.get('passed') is True and data.get('methods_sha256') == evidence['source_sha256'] and data.get('runner') == evidence['runner'], 'runner validation failed or mismatched')
    require(pm.nonempty(data.get('run_id')) and pm.nonempty(data.get('model')), 'validation report requires run_id and model')
    scope = pm.session(root, readonly=True) if db is None else nullcontext(pm.integrity._ledger.as_session(db))
    with scope as connection:
        run = validation_run(pm, root, data['run_id'], connection)
        completed_run(run)
        if snapshot_root is None:
            verify_runner_binding(run)
            require(run['runner'] == run.get('admission_runner'), 'author runner binding mismatch')
        require(run.get('purpose') == 'start' and run.get('handed') is True, 'admission run must hand over actual artifacts')
        current = admission_binding(pm, root, {k:m[k] for k in ('id','version')})
        require(matches_admission(run.get('admission_expert'), current), 'admission run is bound to another expert version or content')
        require(run.get('model') == data['model'] and run.get('admission_runner') == data['runner'], 'admission runner or model mismatch')
        review = independent_review(pm, root, run, data, evidence['report'], connection, frozen=snapshot_root is not None)
        require(review['files'][evidence['report']] == digest(report_bytes), 'independent report changed after reviewer handback')
        for name, sha in review['files'].items():
            require(pm.integrity.file_hash(pm, artifact_root, name) == sha, 'independent review artifact changed: ' + name)
        contract = checked_mapping(pm, root, base, m)
        if snapshot_root is None:
            receipt = scenario_receipt(pm, artifact_root, m, contract, run, data.get('framework_scenario'), registry_root=root, view_ref=evidence.get('scenario_view'), review=review, db=connection)
        else:
            require(isinstance(run.get('handover'), dict), 'trusted admission run must hand over actual artifacts')
            receipt = frozen_receipt
            require(isinstance(receipt, dict) and receipt.get('run_id') == run['id']
                    and receipt.get('files') == run['handover']['files'], 'frozen framework receipt differs from the trusted handover')
            for name, sha in dict(receipt['files'], **receipt.get('authority_files', {}), **receipt.get('view_files', {})).items():
                require(pm.integrity.file_hash(pm, artifact_root, name) == sha, 'frozen framework artifact changed: ' + name)
        if contract['requirements'] and (snapshot_root is None or 'write_control' in receipt):
            control = receipt.get('write_control', {})
            relevant = {row['requirement'] for row in contract['requirements'] if row['stage'] == receipt['stage']}
            if 'task_acceptance/1' in relevant:
                require(control.get('task_acceptance/1', {}).get('run_id') == run['id'],
                        '独审必须回读本运行的真实接单回执')
            require(set(control) <= relevant, '独审运行证据超出本阶段契约')
            if 'write_grant/1' in relevant:
                require(control.get('write_grant/1'), '独审缺本阶段的可信业务写权')
        if any(row['requirement'].startswith('delivery.') for row in contract['requirements']):
            require(any(row['requirement'].startswith('delivery.') for row in receipt.get('completed', [])),
                    'admission scenario must exercise an applicable professional delivery record')
        expected = {(row['stage'], row['requirement']) for row in contract['requirements']}
        tested = {(receipt['stage'], row['requirement']) for row in receipt.get('completed', [])}
        if receipt.get('entry'):
            tested.add((receipt['stage'], receipt['entry']['requirement']))
        for name, wanted in (('tested_requirements', tested), ('untested_requirements', expected - tested)):
            rows = data.get(name)
            require(isinstance(rows, list) and all(isinstance(row, dict) and set(row) == {'stage', 'requirement'}
                            and pm.nonempty(row['stage']) and pm.nonempty(row['requirement']) for row in rows)
                    and len(rows) == len(wanted) and {(row['stage'], row['requirement']) for row in rows} == wanted,
                    'validation report must list actual ' + name)
        return dict(run_id=data['run_id'], model=data['model'], report_sha256=digest(report_bytes),
                    author_run_sha256=record_digest(run), review_receipt=review, gate_receipt=receipt)


def current_validation(pm, root, base, manifest, db=None):
    checked_mapping(pm, root, base, manifest)
    evidence = manifest.get('validation')
    require(isinstance(evidence, dict) and pm.nonempty(evidence.get('operator')) and evidence.get('bundle'),
            'current trusted expert validation snapshot required; validate a new expert version')
    scope = pm.session(root, readonly=True) if db is None else nullcontext(pm.integrity._ledger.as_session(db))
    with scope as connection:
        anchor=pm.integrity.records(connection,'expert_validation').get(manifest['id']+'/'+manifest['version'])
    require(anchor and anchor.get('bundle')==evidence['bundle'], 'trusted expert validation database anchor differs from the package snapshot')
    view, bundle = evidence_bundles.use_bundle(root, evidence['bundle'])
    evidence_bundles.use_record(root, 'expert_validation', manifest['id']+'/'+manifest['version'],
                                anchor, evidence['bundle'])
    require(anchor.get('receipt_sha256')==record_digest(bundle['context']), 'trusted expert validation receipt anchor changed')
    current = verify_validation(pm, root, base, manifest, evidence, db, snapshot_root=view, frozen_receipt=bundle['context'].get('gate_receipt'))
    if 'project_id' in bundle['context']:
        current['project_id'] = evidence_bundles.project_identity(root, False)['project_id']
        require(current['project_id'] == bundle['context']['project_id'], 'project_mismatch: expert validation belongs to another project')
    require(all(evidence.get(key) == value for key, value in current.items()) and bundle['context'] == current,
            'expert validation receipt changed; validate a new version')


def validate(pm, root, params, db=None, operator=None):
    pm.command_evidence.maintenance(root)
    if db is None:
        with pm.session(root) as connection:
            connection.begin()
            result=validate(pm,root,params,db=connection,operator=operator)
            connection.commit()
            return result
    base, m = read(pm, root, {k:params[k] for k in ('id','version')})
    require(m['state'] in {'awaiting_validation', 'validated', 'enabled'}, 'adaptation incomplete or conflicts unresolved')
    require(m['preset_sha256'] == allowed(pm, root, m['profession']), 'profession preset changed')
    text = (base/'METHODS.md').read_text(encoding='utf-8')
    require(not re.search(r'(?:/(?:Users|home)/|[A-Z]:\\|\.\./|~/)', text), 'unadapted storage path in methods')
    evidence = params.get('evidence')
    if m['state'] == 'enabled':
        require(pm.nonempty(operator), 'authenticated validation operator required')
        stored = m['validation']
        require(isinstance(evidence, dict) and all(evidence.get(k) == stored.get(k)
                for k in ('runner', 'report', 'source_sha256', 'scenario_view')), 'enabled expert requires original evidence')
        current_validation(pm, root, base, m, db)
        return m
    checked = verify_validation(pm, root, base, m, evidence, db)
    require(pm.nonempty(operator), 'authenticated validation operator required')
    checked['project_id'] = evidence_bundles.project_identity(root, True)['project_id']
    refs = dict(checked['gate_receipt']['files'], **checked['review_receipt']['files'], **checked['gate_receipt'].get('authority_files', {}), **checked['gate_receipt'].get('view_files', {}))
    bundle = evidence_bundles.seal_bundle(root, [dict(path=name, sha256=sha) for name, sha in refs.items()], checked,
        destination='management/expert-validations/' + component(m['id']) + '/' + component(m['version']) + '/' + component(checked['run_id']), follow_refs=False)
    identity=m['id']+'/'+m['version']
    old=pm.integrity.records(db,'expert_validation').get(identity)
    require(old is None or old.get('bundle')==bundle and old.get('receipt_sha256')==record_digest(checked),
            'validated expert snapshot is pinned in the original database; create a new version')
    if old is None:
        pm.integrity.save(pm,db,'expert_validation',dict(id=identity,bundle=bundle,receipt_sha256=record_digest(checked),operator=operator,at=pm.now()))
    if m['state'] == 'awaiting_validation' and isinstance(m.get('matrix_packages'), dict):
        m['matrix_packages']['validated'] = installed_package(pm, root)
    m.update(state='validated', validation=dict(evidence, **checked, bundle=bundle, operator=operator, at=pm.now()))
    return save(pm, base, m, root)


def enable(pm, root, params, db=None, operator=None):
    pm.command_evidence.maintenance(root)
    base, m = read(pm, root, {k:params[k] for k in ('id','version')})
    require(m['state'] in {'validated','enabled'}, 'validated expert required')
    review_points(m.get('review_points'))
    require(m['preset_sha256'] == allowed(pm, root, m['profession']), 'profession preset changed')
    require(pm.nonempty(params.get('person')) and pm.nonempty(params.get('quote')) and pm.nonempty(operator), 'enable requires person, exact authorization quote and authenticated operator')
    current_validation(pm, root, base, m, db)
    if db is None:
        with pm.session(root, readonly=True) as connection:
            pm.authorized(params['person'], [None], pm.task_map(connection), pm.roster(root))
    else:
        pm.authorized(params['person'], [None], pm.task_map(db), pm.roster(root))
    if m['state'] == 'enabled':
        return m
    m.update(state='enabled', enable_authorization=dict(person=params['person'], quote=params['quote'], operator=operator, at=pm.now()))
    return save(pm, base, m, root)


def disable(pm, root, params):
    pm.command_evidence.maintenance(root)
    base, m = read(pm, root, {k:params[k] for k in ('id','version')})
    require(pm.nonempty(params.get('reason')), 'disable reason required')
    m.update(state='disabled', disabled_reason=params['reason'])
    return save(pm, base, m, root)


def inventory_lock(root):
    """For callers that read the task database in one transaction: take the lock before it, never inside it."""
    present = (Path(root) / 'management/.project-ledger.lock').is_file()
    return evidence_bundles.project_lock(root, existing_only=True) if present else nullcontext()


def inventory(pm, root, db):
    """Report package and instance evidence without changing dispatch decisions."""
    refs = {}
    if db is not None:
        for inst in pm.integrity.records(db, 'instance').values():
            expert = inst.get('expert') or {}
            if expert.get('id') and expert.get('version') and not is_builtin(expert):
                refs.setdefault((expert['id'], expert['version']), []).append(inst)
    inventory_reasons = [] if db is not None else ['任务库缺失，无法核实例绑定']
    directory = pm.local(root, 'experts')
    if directory.is_dir():
        for name in directory.iterdir():
            try:
                if name.is_symlink() or not name.is_dir():
                    continue
                for version in name.iterdir():
                    if not version.name.startswith('.') and (version.is_dir() or version.is_symlink()):
                        refs.setdefault((name.name, version.name), [])
            except OSError:
                inventory_reasons.append(name.name + '：无法枚举该专家的版本')
    current = installed_package(pm, root)
    rows = []
    for (name, version), instances in sorted(refs.items()):
        identity = dict(id=name, version=version)
        reasons = []
        row = dict(identity, profession=instances[0].get('profession') if instances else None,
                   state='unknown', matrix_packages={}, current_package=current, matrix_match='unknown',
                   contract_revision=dict(saved=None, current=None), contract_record='missing',
                   contract='unknown', advice='无法判断', reasons=reasons,
                   instances=[dict(id=i['id'], binding='unknown') for i in instances])
        rows.append(row)
        try:
            evidence_bundles.file(root, (folder(pm, root, identity) / 'manifest.json').relative_to(root).as_posix())
            _, m = read(pm, root, identity)
            row.update(profession=m['profession'], state=m['state'])
            row['contract_revision'], row['contract_record'] = revision_record(pm, m)
            pinned = manifest_binding(identity, m)
            for result, inst in zip(row['instances'], instances):
                same = pinned == inst['expert'] and inst.get('profession') == m['profession']
                result['binding'] = 'same' if same else 'changed'
            stamps = m.get('matrix_packages', {})
            if isinstance(stamps, dict):
                row['matrix_packages'] = stamps
            if m.get('validation') or m['state'] in {'enabled', 'validated'}:
                latest = 'validated'
            elif 'adapted' in row['matrix_packages'] or m['state'] in {'blocked', 'awaiting_validation'}:
                latest = 'adapted'
            else:
                latest = 'prepared'
            value = row['matrix_packages'].get(latest)
            if isinstance(value, str) and value.strip() and '未知' not in (current, value):
                row['matrix_match'] = 'match' if current == value else 'mismatch'
            else:
                reasons.append('现装回执或最近时点版本未知')
            for stage, stamp in row['matrix_packages'].items():
                if stage != latest and stamp != current:
                    reasons.append(stage + ' 时的版本与现装回执不同或未知')
            saved = m.get('framework_contract_sha256')
            if isinstance(saved, str) and re.fullmatch('[0-9a-f]{64}', saved):
                actual = framework_contract(pm, root, m['profession'], m.get('stages'))['sha256']
                row['contract'] = 'same' if saved == actual else 'changed'
            if m['state'] in {'validated', 'enabled'} and (
                    row['contract'] == 'changed' or row['contract_record'] == 'changed'):
                row['advice'] = '须重导'
                row['adaptation'] = '待适配'
                for binding_row in row['instances']:
                    if binding_row['binding'] == 'same':
                        binding_row['binding'] = '待适配'
            elif m['state'] == 'enabled' and db is not None:
                with evidence_bundles.project_lock(root, existing_only=True):
                    require(binding(pm, root, m['profession'], identity, db) == pinned,
                            'expert changed during inventory')
                if all(i['binding'] == 'same' for i in row['instances']):
                    row['advice'] = '继续用'
                else:
                    reasons.append('实例绑定已变')
            elif m['state'] in {'awaiting_adaptation', 'blocked', 'awaiting_validation'}:
                reasons.append('可在原包重做适配')
            else:
                reasons.append('当前状态或任务库不足以核实启用绑定')
        except (ValueError, OSError, KeyError, TypeError, AttributeError, pm.integrity._ledger.LedgerError):
            reasons.append('包、现行契约、账本锁或绑定证据缺失或损坏')
    return dict(packages=rows, reasons=inventory_reasons)


if __name__ == '__main__':
    import argparse
    import pm_tasks
    parser = argparse.ArgumentParser(description='查询本项目的专家包与实例绑定')
    parser.add_argument('--project', required=True, type=Path)
    root = parser.parse_args().project.resolve()
    guard = pm_tasks.admission.load_write_guard()
    present = guard.ledger_store_for(root, 'tasks', path=pm_tasks.local(root, guard.TASK_DB)).present()
    with inventory_lock(root), (pm_tasks.session(root, readonly=True) if present else nullcontext()) as db:
        if db is not None:
            db.begin(immediate=False)
        print(json.dumps(inventory(pm_tasks.api(), root, db), ensure_ascii=False, indent=2))
