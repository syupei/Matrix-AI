#!/usr/bin/env python3
"""Preserving installer for Matrix-AI.

Installs the skills into the host's skills directory and the rules and tools
into matrix/, adds or updates one managed entry block in the project's
instruction file(s), and never touches project data or business outputs. Each
release is for new projects only: a project that has any other release
installed is refused, not upgraded or migrated. Run without --apply first to
preview.
"""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shlex
import tempfile
from datetime import datetime, timezone

ROOT = Path(__file__).resolve().parent
PKG_SKILLS = '.agents/skills/'
PKG_RULES = 'matrix/'
BEGIN = '<!-- matrix-ai:begin -->'
END = '<!-- matrix-ai:end -->'
# A project with any other release installed is refused (each release is for new projects only).
KIT_VERSION = re.compile(r'(?:professional-agents-kit|matrix-ai)/(\d+)\.(\d+)(?:\.(\d+))?')
# Entry text and rule files written by earlier kits, including the professional-agents line before Matrix-AI.
LEGACY_MARKERS = ['<!-- professional-agents:begin -->', '<!-- pm-agent-test:begin -->', '# 产品与设计联合试验入口',
                  '# 产品 Agent 试验项目', '<!-- professional-agent-collaboration:begin -->']
LEGACY_FILES = ['collaboration/CORE.md', 'collaboration/MATRIX.md', 'shared/stage_gate.py']
ROLES = ['matrix-front-desk', 'matrix-project-management', 'matrix-product', 'matrix-experience-design',
         'matrix-code-engineering-intake', 'matrix-code-engineering-solution', 'matrix-code-engineering-build', 'matrix-quality-engineering', 'matrix-retrospective',
         'matrix-collaboration', 'matrix-content-design', 'matrix-profession-builder']
# Shared rules that every role depends on: a custom copy must be merged by hand first.
CRITICAL_COMMON = ['matrix/base/CORE.md', 'matrix/base/USER-INTERACTION.md',
                   'matrix/orchestration/PM-REPORTING.md', 'matrix/base/COPY-QUALITY.md',
                   'matrix/professions/product/STRUCTURED-HANDOFF.md', 'matrix/orchestration/TEAM.md']
# The experts a person picks one by one; everything else is the main framework and is always installed.
EXPERTS = {'product': ('产品', '定位、需求、规则、验收'), 'content-design': ('内容设计', '界面文案、提示、引导'),
           'experience-design': ('体验设计', '流程、界面、资产'), 'code-engineering': ('研发', '承接、方案、构建'),
           'quality-engineering': ('质量', '测试、验收包')}
# Left out unless the project has its own experts: it only fetches and adapts one from a Git address.
IMPORTER = 'expert-import'
OPTIONS = {**EXPERTS, IMPORTER: ('导入工具', '接入自己的专家')}
OPEN_IMPORTS = ('awaiting_adaptation', 'blocked', 'awaiting_validation')
# Files outside an expert's own skills that only this expert reads.
EXPERT_RULES = {'code-engineering': ('matrix/professions/code-engineering/GAME-ENGINEERING.md',)}
BLOCK_TEMPLATE = BEGIN + '''
## 专业 Agent（{package}）

新需求或外部材料先做[接入检查](matrix/base/STAGE-GATES.md#新需求接入)，再选角色。单聊见[总入口](matrix/base/MATRIX.md)。

| 任务 | 角色 |
| --- | --- |
| 主对话前台 | [matrix-front-desk]({skills}/matrix-front-desk/SKILL.md) |
| 项目统筹 | [matrix-project-management]({skills}/matrix-project-management/SKILL.md) |
| 产品 | [matrix-product]({skills}/matrix-product/SKILL.md) |
| 文案 | [matrix-content-design]({skills}/matrix-content-design/SKILL.md) |
| 设计 | [matrix-experience-design]({skills}/matrix-experience-design/SKILL.md) |
| E-1：承接与建模 | [matrix-code-engineering-intake]({skills}/matrix-code-engineering-intake/SKILL.md) |
| E-2：方案与骨架 | [matrix-code-engineering-solution]({skills}/matrix-code-engineering-solution/SKILL.md) |
| E-3–4：构建与发布 | [matrix-code-engineering-build]({skills}/matrix-code-engineering-build/SKILL.md) |
| 质量工程 | [matrix-quality-engineering]({skills}/matrix-quality-engineering/SKILL.md) |
| 复盘 | [matrix-retrospective]({skills}/matrix-retrospective/SKILL.md) |
| 专业维护 | [matrix-profession-builder]({skills}/matrix-profession-builder/SKILL.md) |

安装不启动角色。
''' + END + '\n'


def sha(data):
    return hashlib.sha256(data).hexdigest()


def expert_skills(expert):
    if expert == IMPORTER:
        return []
    registry = ROOT / PKG_RULES / 'professions' / expert / 'profession.json'
    return json.loads(registry.read_text(encoding='utf-8'))['skills']


def expert_owners():
    """Package path or skill folder prefix -> the expert it belongs to, read from the profession registries."""
    owners = {PKG_SKILLS + skill + '/': expert for expert in EXPERTS for skill in expert_skills(expert)}
    owners.update((rel, expert) for expert, rules in EXPERT_RULES.items() for rel in rules)
    owners['matrix/orchestration/expert-import/'] = IMPORTER
    return owners


def expert_files(files):
    """Split package files by expert; a file in none of the lists belongs to the main framework."""
    owned = {part: {} for part in OPTIONS}
    owners = expert_owners()
    for rel, value in files.items():
        expert = owners.get('/'.join(rel.split('/')[:3]) + '/') or owners.get(rel)
        if expert:
            owned[expert][rel] = value
    return owned


def selected_files(files, chosen):
    skipped = {rel for expert, owned in expert_files(files).items() if expert not in chosen for rel in owned}
    return {rel: value for rel, value in files.items() if rel not in skipped}


def expert_answers(include=(), exclude=()):
    """What the person answered, by id or Chinese name; `all` answers for the five experts, not the import tool."""
    names = {name: expert for expert, (label, _) in OPTIONS.items() for name in (expert, label)}
    answers = {}
    for values, install_it in ((include, True), (exclude, False)):
        for value in values or ():
            if value != 'all' and value not in names:
                raise ValueError('没有这个专家：' + value + '。可选 all、' + '、'.join(OPTIONS))
            for expert in EXPERTS if value == 'all' else [names[value]]:
                if answers.setdefault(expert, install_it) != install_it:
                    raise ValueError('同一个专家既写了装又写了不装：' + expert)
    return answers


def own_experts(root):
    """The project has registered or allowed experts of its own."""
    return (root / 'management/expert-professions.json').is_file() or any(root.glob('experts/*/*/manifest.json'))


def installed_experts(receipt, imports=False):
    """The recorded choice. Receipts before 0.46 have none: those releases always installed every expert,
    and the import tool was part of the main framework, so it is kept only where it has been used."""
    rows = receipt.get('experts')
    if rows is None:
        return {part: dict(installed=part != IMPORTER or imports, answered=False) for part in OPTIONS} if receipt else {}
    if (not isinstance(rows, dict) or rows.keys() != OPTIONS.keys()
            or not all(isinstance(row, dict) and type(row.get('installed')) is bool for row in rows.values())):
        raise ValueError('安装回执里的专家选择损坏，请从备份恢复回执。')
    return rows


def choose_experts(answers, previous, manifest, imports=False):
    """Unanswered experts keep the recorded choice; on a new project they are installed, the import tool only
    if the project already has experts of its own."""
    owned, components, result = expert_files(manifest['files']), manifest.get('components', {}), {}
    for expert in OPTIONS:
        before = previous.get(expert, {})
        row = dict(installed=answers.get(expert, before.get('installed', expert != IMPORTER or imports)),
                   answered=expert in answers or before.get('answered') is True)
        if row['installed']:
            if expert != IMPORTER:
                row['skills'] = {skill: components.get(skill) for skill in expert_skills(expert)}
            row.update(sha256=sha(json.dumps(owned[expert], sort_keys=True).encode()))
        result[expert] = row
    return result


def chosen_experts(rows):
    return {expert for expert, row in rows.items() if row['installed']}


MODE_NEXT = '第二问人答了的，装完按 matrix/base/PROJECT-MODES.md 第 1 节记下来，不再重问；没问过的，第一次请人作答时一起问。'
UNFINISHED = '要去掉的还有没做完的，先做完、改派、取消或停用再来：'


def expert_question():
    return '\n'.join(['第一问：这个安装包带五个专家，默认全装。哪个不装？',
                      *(f'{n}. {label}：{scope}' for n, (label, scope) in enumerate(EXPERTS.values(), 1)),
                      '不装的专家以后可以补装。没装时，要用到它的工作会停下来问你怎么办。',
                      '要接入自己的专家，再加装导入工具（--with 导入工具）。', '', '第二问：' + mode_question()])


def mode_question():
    """The one wording of the choice lives in the rule file; the installer only shows it."""
    text = (ROOT / 'matrix/base/CORE.md').read_text(encoding='utf-8')
    return '\n'.join(line[1:].strip() for line in text.splitlines() if line.startswith('>'))


def expert_work(tasks, instances, experts, terminal):
    """Open tasks that rely on the given built-in experts; work held by an imported expert is not theirs."""
    names = {name: expert for expert in experts for name in (expert, *expert_skills(expert))}
    found = []
    for key, task in tasks.items():
        if task.get('state') in terminal:
            continue
        people = [instances.get(task.get(k)) or {} for k in ('owner', 'executor', 'checker')]
        imported = {name for person in people if (person.get('expert') or {}).get('id') not in (None, 'builtin')
                    for name in (person.get('profession'), person.get('role'))}
        used = {task.get('role'), task.get('profession')} | {
            name for person in people for name in (person.get('profession'), person.get('role'))}
        hit = {names[name] for name in used - imported if name in names}
        if hit:
            found.append(dict(task=key, title=task.get('title'), state=task.get('state'), experts=sorted(hit)))
    return found


def open_imports(manifests):
    """Imported experts that are not adapted and validated yet, from {id/version: manifest or None if unreadable}."""
    return [dict(task=name, title='导入还没做完', state=(data or {}).get('state', '读不出'), experts=[IMPORTER])
            for name, data in sorted(manifests.items()) if data is None or data.get('state') in OPEN_IMPORTS]


def import_manifests(root):
    found = {}
    for path in root.glob('experts/*/*/manifest.json'):
        try:
            data = json.loads(path.read_bytes())
        except (OSError, ValueError):
            data = None
        found['/'.join(path.parts[-3:-1])] = data if isinstance(data, dict) else None
    return found


def unfinished_work(root, experts):
    """None when the project has no team task ledger: a single conversation keeps no list to check."""
    tasks = package_module('matrix/orchestration/tools/pm_tasks.py', 'matrix_install_tasks')
    ledger = package_module('matrix/orchestration/tools/ledger_store.py', 'matrix_install_ledgers')
    if not (root / ledger.KINDS['tasks'][0]).is_file():
        return None
    with tasks.session(root, readonly=True) as db:
        rows = {row['id']: json.loads(row['data']) for row in db.fetch_all('tasks.tasks_by_id')}
        return expert_work(rows, tasks.integrity.records(db, 'instance'), experts, tasks.TERMINAL)


def work_lines(rows):
    return '；'.join(f"{row['task']} {row['title']}（{'、'.join(OPTIONS[e][0] for e in row['experts'])}）" for row in rows)


def package_module(rel, name):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def block(package, skills_dir, chosen=None):
    text = BLOCK_TEMPLATE.format(package=package, skills=skills_dir)
    absent = [skill for expert in EXPERTS if chosen is not None and expert not in chosen for skill in expert_skills(expert)]
    for skill in absent:
        text = text.replace(f'[{skill}]({skills_dir}/{skill}/SKILL.md)', '未装')
    if absent:
        text = text.replace('安装不启动角色。', '用到“未装”的先问人，见[缺专家](matrix/base/REVIEW-PREPARE.md#1-主动征求意见的节点)。安装不启动角色。')
    return text


def managed_entries(root):
    """Every project instruction file with a managed block, and the skills folder its block points to."""
    found = {}
    for entry in sorted(root.glob('*.md')):
        if not entry.is_file() or entry.is_symlink():
            continue
        text = entry.read_text(encoding='utf-8', errors='replace')
        if BEGIN in text and END in text:
            links = set(re.findall(r'\(([^()/]+/[^()/]+)/matrix-[^/]+/SKILL[.]md\)', text.partition(BEGIN)[2].partition(END)[0]))
            if len(links) != 1:
                raise ValueError(entry.name + ' 的受管入口认不出技能目录，请先恢复入口')
            found[entry.name] = links.pop()
    return found


def check_skills_dir(value):
    parts = Path(value).parts
    if Path(value).is_absolute() or len(parts) != 2 or any(p in ('.', '..') for p in parts):
        raise ValueError('skills dir must be a relative path of exactly two levels, e.g. .agents/skills or .claude/skills')
    return '/'.join(parts)


def check_entry(value):
    p = Path(value)
    if p.is_absolute() or len(p.parts) != 1 or p.suffix.lower() != '.md':
        raise ValueError('entry must be a Markdown file in the project root, e.g. AGENTS.md or CLAUDE.md')
    return value


def safe(root, rel):
    p = root / rel
    if Path(rel).is_absolute() or '..' in Path(rel).parts or not p.resolve().is_relative_to(root):
        raise ValueError('unsafe destination: ' + str(rel))
    for node in [p, *p.parents]:
        if node == root:
            break
        if node.is_symlink():
            raise ValueError('symlink destination: ' + str(rel))
        if node != p and node.exists() and not node.is_dir():
            raise ValueError('parent is not a directory: ' + str(node))
    if p.exists() and not p.is_file():
        raise ValueError('destination is not file: ' + str(rel))
    return p


def atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix='.pa-install-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def managed(rel):
    return rel.startswith(PKG_SKILLS) or rel.startswith(PKG_RULES)


def target_path(rel, skills_dir):
    return skills_dir + '/' + rel[len(PKG_SKILLS):] if rel.startswith(PKG_SKILLS) else rel


def recover_skill_dirs(root, guard, manifest):
    # Without a verified receipt only installer writes can attest to a prior host.
    dirs = set()
    for row in guard.rows(root / guard.WRITES):
        if row.get('tool') != 'install' or not isinstance(row.get('file'), str):
            continue
        parts = row['file'].split('/', 2)
        if len(parts) == 3 and row.get('sha256') and row['sha256'] == manifest['files'].get(PKG_SKILLS + parts[2]):
            dirs.add('/'.join(parts[:2]))
    return sorted(dirs)


def managed_inventory(root, manifest, skills_dir, previous):
    old = previous.get('managed')
    dirs = old.get('skills_dirs') if isinstance(old, dict) else None
    skills_dirs = set()
    for value in [skills_dir, previous.get('skills_dir')] + (dirs if isinstance(dirs, list) else []):
        if not isinstance(value, str) or '\x00' in value:
            continue
        try:
            skills_dirs.add(check_skills_dir(value))
        except ValueError:
            continue

    # Retain the package digest for reviewed handoffs. Never bless edited bytes.
    rows = old.get('files') if isinstance(old, dict) else None
    known = {row['path']: row for row in (rows if isinstance(rows, list) else [])
             if isinstance(row, dict) and isinstance(row.get('path'), str) and row.get('sha256')}
    files = []
    for rel, expected in manifest['files'].items():
        if not managed(rel):
            continue
        for directory in skills_dirs if rel.startswith(PKG_SKILLS) else [skills_dir]:
            path = target_path(rel, directory)
            try:
                dest = safe(root, path)
            except (ValueError, RuntimeError):
                continue
            try:
                if dest.stat().st_nlink != 1:
                    continue
                if sha(dest.read_bytes()) == expected:
                    files.append({'path': path, 'sha256': expected})
                elif path in known:
                    files.append(known[path])
            except (FileNotFoundError, NotADirectoryError):
                continue
    return {'skills_dirs': sorted(skills_dirs), 'files': sorted(files, key=lambda row: row['path'])}


def update_entry(content, new_block):
    """Replace the managed block or prepend a new one."""
    if BEGIN in content or END in content:
        if content.count(BEGIN) != 1 or content.count(END) != 1 or content.index(BEGIN) > content.index(END):
            raise ValueError('malformed managed block')
        return content[:content.index(BEGIN)] + new_block.rstrip('\n') + content[content.index(END) + len(END):]
    return new_block + '\n' + content


def other_release(root, package):
    """What shows that a release other than this one, or an earlier kit, is installed."""
    found = []
    receipt = root / 'management/install-receipt.json'
    if receipt.is_file() and not receipt.is_symlink():
        installed = str(json.loads(receipt.read_text()).get('package', ''))
        if installed != package:
            found.append('management/install-receipt.json: ' + (installed or 'unknown package'))
    for entry in sorted(root.glob('*.md')):
        if not entry.is_file() or entry.is_symlink():
            continue
        text = entry.read_text(errors='replace')
        if BEGIN in text and END in text and text.index(BEGIN) < text.index(END):
            for m in KIT_VERSION.finditer(text[text.index(BEGIN):text.index(END)]):
                if m[0] != package:
                    found.append(f'{entry.name}: {m[0]}')
        found += [f'{entry.name}: {marker}' for marker in LEGACY_MARKERS if marker in text]
    found += [rel for rel in LEGACY_FILES if (root / rel).exists()]
    return found



GUARD_SCRIPT = 'matrix/orchestration/tools/write_guard.py'


def guard_module():
    spec = importlib.util.spec_from_file_location('matrix_install_guard', ROOT / GUARD_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def guard_config(before, host, command):
    """Each host adapter merges the guard's hooks into its own project configuration."""
    return guard_module().adapter(host).install_hooks(before, command)


def guard_plan(root, guard, configs, previous, *, external_driver=False):
    selected = dict.fromkeys(configs or previous.get('configs', []))
    hosts = {path: host for host, path in guard.HOST_CONFIG.items()}
    if not selected.keys() <= hosts.keys():
        raise ValueError('--guard-config 仅接受项目宿主配置路径')
    plans, enabled, disabled, definitions = [], [], {}, {}
    for rel in selected:
        host = hosts[rel]
        command = shlex.join(['python3', '-B', str(root / GUARD_SCRIPT), '--root', str(root),
                              'check', '--host', host])
        try:
            dest = safe(root, rel)
            before = dest.read_bytes() if dest.exists() else None
            data = guard.adapter(host).install_hooks(before, command)
            if data != before:
                if before is not None:
                    backup = safe(root, 'management/install-backups/' + sha(before) + '/' + rel)
                    if backup.exists() and backup.read_bytes() != before:
                        raise ValueError('配置备份冲突')
                plans.append((rel, before, data))
                definitions[rel] = dict(command=command, before=sha(before) if before is not None else None, after=sha(data))
            enabled.append(rel)
        except (ValueError, OSError, TypeError) as error:
            disabled[rel] = str(error)
    session_state = ('待自检；本会话启动时未装，未受控；生效前只做产品与只读工作'
                     if enabled else '未受控：拦不住提前写入')
    # Only the person installing may let outside programs drive this project; the receipt is protected.
    return plans, dict(configs=enabled, post_tool_use=enabled, disabled=disabled, definitions=definitions,
                       session_state=session_state, external_driver=external_driver is True)


def host_session_signs(guard):
    """Signs that this install runs inside a host session, where the project's agent could be the one running it:
    the hosts' own environment markers, or a host program among this process's ancestors. None: cannot tell."""
    signs = [mark for module in guard.host_adapters().values()
             for mark in module.env_findings(os.environ, None, own=False)]
    ancestry = guard.process_ancestry()
    if ancestry is None:
        return None
    return signs + sorted({name for name in ancestry if name.casefold() in guard.host_programs()})


def outside_host_session(guard, what, when='', command='命令'):
    """Refuse unless this runs in the person's own terminal: no host environment marker, no host program above."""
    signs = host_session_signs(guard)
    if signs is None or signs:
        where = ('查不到进程祖先链，不能确认不在宿主会话里' if signs is None
                 else '是在宿主会话里运行的（' + '、'.join(signs) + '）')
        raise ValueError(what + '只能由本人在宿主会话之外的终端里' + when + '改；本次' + where
                         + '。请关掉宿主，在系统终端里重跑这条' + command)


def person_only_switches(guard, previous, allow_external_driver):
    """The outside-program switch and platform registrations change only in the person's own install."""
    changes = []
    if (previous.get('external_driver') is True) != (allow_external_driver is True):
        changes.append('外部程序驱动开关')
    if previous.get('platform_adapters'):
        changes.append('平台适配登记')
    if not changes:
        return
    outside_host_session(guard, '、'.join(changes), '安装时', '安装命令')


FRONTDESK_SESSION = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,199}')


def platform_module():
    spec = importlib.util.spec_from_file_location('matrix_install_platform',
                                                  ROOT / 'matrix/orchestration/tools/platform_api.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def bind_frontdesk(target, binding, apply=False):
    """The person rebinds the team front desk to one host session, from a terminal outside any host session.
    Only the front desk principal's `sessions` in the protected platform-access configuration changes."""
    root = Path(target).resolve()
    guard = guard_module()
    if apply:
        guard.ledger_evidence().maintenance(root)
    host, _, session = (binding or '').partition(':')
    if host not in guard.HOST_CONFIG or not FRONTDESK_SESSION.fullmatch(session):
        raise ValueError('--frontdesk-session 须写成 宿主:会话号，宿主为 ' + '、'.join(sorted(guard.HOST_CONFIG)))
    outside_host_session(guard, '团队前台会话绑定')
    platform = platform_module()
    rel = platform.CONFIG
    dest = safe(root, rel)
    if not dest.is_file():
        raise ValueError('本项目没有团队平台配置（' + rel + '），单对话不用绑定前台')
    before = dest.read_bytes()
    principal = platform.frontdesk_principal(root)
    data = json.loads(before)
    data['principals'][principal]['sessions'] = [dict(host=host, session=session)]
    after = (json.dumps(data, ensure_ascii=False, indent=2) + '\n').encode()
    report = dict(target=str(root), config=rel, principal=principal, sessions=[dict(host=host, session=session)],
                  note='只换绑前台会话：之前绑定的会话不再能登记决定')
    if not apply:
        return dict(dry_run=True, changes=[rel] if after != before else [], **report)
    with guard.ledger_evidence().project_lock(root):
        guard.ledger_evidence().maintenance(root)
        if dest.read_bytes() != before:
            raise ValueError('concurrent edit; rerun preflight: ' + rel)
        backup = safe(root, 'management/install-backups/' + sha(before) + '/' + rel)
        if not backup.exists():
            atomic(backup, before)
        atomic(dest, after)
        guard.record_write(root, rel, guard.protected_file_digest(root, dest), 'install')
    return dict(bound=True, **report)


def capture_baseline(root):
    source = ROOT / 'matrix/base/tools/intake_gate.py'
    spec = importlib.util.spec_from_file_location('matrix_install_intake', source)
    intake = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(intake)
    intake.workspace.capture_write_baseline(root, intake.evidence)

def protected_upgrade(root, guard):
    """核独立留底。无法识别升级历史时不能按普通安装重建。"""
    lookup = getattr(guard, 'protected_upgrade', None)
    if lookup is not None:
        proof = lookup(root)
        if proof is not None and (not isinstance(proof, dict) or not all(
                re.fullmatch('[a-f0-9]{64}', str(proof.get(k))) for k in ('receipt', 'restrictions'))):
            raise ValueError('升级留底缺回执或限制摘要，请先恢复。')
        return proof
    rows = [row for row in guard.rows(safe(root, guard.WRITES)) if row.get('file') == guard.RECEIPT]
    if any(row.get('tool') != 'install' for row in rows) or (root / 'management/legacy/v0.38/manifest.json').exists():
        return dict(receipt=rows[-1]['sha256'] if rows else None)


def verify_upgrade(root, guard, raw, previous, package):
    proof = protected_upgrade(root, guard)
    if proof is None and 'upgrade' not in previous:
        return
    upgrade = previous.get('upgrade')
    if (proof is None or not raw or not isinstance(upgrade, dict) or upgrade.get('target') != package
            or not re.fullmatch('[a-f0-9]{64}', str(upgrade.get('restrictions')))
            or guard.protected_writes(root).get(guard.RECEIPT) != sha(raw)
            or proof['receipt'] != sha(raw)
            or proof.get('restrictions', upgrade['restrictions']) != upgrade['restrictions']):
        raise ValueError('升级记录或限制摘要未核实，请先恢复安装回执。')


def expert_removals(root, manifest, dirs, previous, chosen):
    """Files of the experts no longer wanted: (path, before) to remove, which of them had been edited, and
    files in their skill folders that did not come with the package and stay."""
    rows, edited, foreign = [], [], []
    for expert, owned in expert_files(manifest['files']).items():
        if expert in chosen:
            continue
        for rel, expected in sorted(owned.items()):
            for directory in dirs if rel.startswith(PKG_SKILLS) else dirs[:1]:
                dest_rel = target_path(rel, directory)
                dest = safe(root, dest_rel)
                before = dest.read_bytes() if dest.exists() else None
                # Without a recorded install only untouched package bytes are an interrupted earlier run's.
                if before is None or sha(before) != expected and not previous.get(expert, {}).get('installed'):
                    continue
                rows.append((dest_rel, before))
                if sha(before) != expected:
                    edited.append(dest_rel)
        if expert != IMPORTER and previous.get(expert, {}).get('installed'):
            for folder in [safe(root, f'{d}/{skill}/SKILL.md').parent for d in dirs for skill in expert_skills(expert)]:
                known = {target_path(rel, folder.parent.relative_to(root).as_posix()) for rel in owned}
                foreign += [name for name in (p.relative_to(root).as_posix() for p in sorted(folder.rglob('*')) if p.is_file())
                            if name not in known]
    return rows, edited, foreign


def install(target, apply=False, skills_dir=None, entries=None, *, guard_configs=None,
            allow_external_driver=False, git_control=None, with_experts=(), without_experts=()):
    root = Path(target).resolve()
    if not root.is_dir():
        raise ValueError('target project must exist')
    if any(os.path.samefile(p, ROOT) for p in (root, *root.parents)):  # 不按字面比，磁盘可能不分大小写
        raise ValueError('这是安装包自己的目录，什么都没写。--target 填你的项目目录。')
    if apply:
        guard_module().ledger_evidence().maintenance(root)
    answers = expert_answers(with_experts, without_experts)
    receipt = safe(root, 'management/install-receipt.json')
    raw = receipt.read_bytes() if receipt.is_file() else None
    previous = json.loads(raw) if raw is not None else {}
    kept = {}
    if answers and raw is not None and guard_module().protected_writes(root).get('management/install-receipt.json') == sha(raw):
        # Changing experts later keeps the host layout and the switches the person set; an unsealed receipt vouches for none.
        skills_dir, entries = skills_dir or previous.get('skills_dir'), entries or previous.get('entries')
        kept = previous.get('guard', {})
        allow_external_driver = allow_external_driver or kept.get('external_driver') is True
    skills_dir = check_skills_dir(skills_dir or '.agents/skills')
    entries = [check_entry(e) for e in (entries or ['AGENTS.md'])]
    manifest = json.loads((ROOT / 'MANIFEST.json').read_text())
    other = other_release(root, manifest['package'])
    if other:
        raise ValueError('another release is installed (' + '; '.join(other) + '); this release is for new projects '
                         'only and does not upgrade or migrate them')
    guidance_keys = {PKG_SKILLS + r + '/GUIDANCE-INDEX.md' for r in ROLES} | {'matrix/base/GUIDANCE-INDEX.md'}
    plans, preserved, guidance, edits = [], [], [], []
    registered = guard_module().protected_writes(root)
    imports = own_experts(root)
    before_experts = installed_experts(previous, imports)
    experts = choose_experts(answers, before_experts, manifest, imports)
    chosen = chosen_experts(experts)
    known_dirs = [skills_dir] + [d for d in (previous.get('managed') or {}).get('skills_dirs', []) if d != skills_dir]
    added = {rel for expert, owned in expert_files(manifest['files']).items() for rel in owned
             if expert in chosen and (not before_experts[expert]['installed'] if before_experts else expert == IMPORTER)}
    files = selected_files(manifest['files'], chosen)

    for rel, expected, directory in [(rel, expected, d) for rel, expected in sorted(files.items())
                                     for d in (known_dirs if rel in added and rel.startswith(PKG_SKILLS) else [skills_dir])]:
        if not managed(rel):
            continue
        data = (ROOT / rel).read_bytes()
        if sha(data) != expected:
            raise ValueError('package hash mismatch: ' + rel)
        dest_rel = target_path(rel, directory)
        dest = safe(root, dest_rel)
        before = dest.read_bytes() if dest.exists() else None
        if before == data:
            continue
        if before is not None:
            if rel in guidance_keys:
                guidance.append(dest_rel)
                continue
            if rel.startswith(PKG_RULES) and rel not in CRITICAL_COMMON and rel not in added:
                preserved.append(dest_rel)
                continue
            if registered.get(dest_rel) == sha(before):  # merged by an upgrade, or approved by the front desk
                edits.append(dest_rel)
                continue
            raise ValueError(dest_rel + ' 和安装包里的不一样，这处改动也没有登记过，这次什么都没写。先把它移到项目外，'
                             '再运行同一条命令装回原件；还要那处改动的，装完再加回去。')
        plans.append((dest_rel, before, data))

    package = manifest['package']
    blocks = dict.fromkeys(entries, skills_dir)
    if before_experts and chosen != chosen_experts(before_experts):
        blocks = {**managed_entries(root), **blocks}  # every host's entry lists the same experts
    for entry, directory in blocks.items():
        new_block = block(package, directory, chosen)
        dest = safe(root, entry)
        before = dest.read_bytes() if dest.exists() else None
        content = (before or b'').decode()
        updated = update_entry(content, new_block)
        if updated.encode() != before:
            plans.append((entry, before, updated.encode()))

    removals, edited, foreign = expert_removals(root, manifest, known_dirs, before_experts, chosen)
    dropped = chosen_experts(before_experts) - chosen
    unknown = False
    unfinished = open_imports(import_manifests(root)) if IMPORTER in dropped else []
    if dropped - {IMPORTER}:
        work = unfinished_work(root, dropped - {IMPORTER})
        unknown = work is None
        unfinished = (work or []) + unfinished
    if apply and unfinished:
        raise ValueError(UNFINISHED + work_lines(unfinished))

    # Validate every destination before any mutation.
    for rel, before in [(rel, before) for rel, before, _ in plans] + removals:
        if before is not None:
            backup = safe(root, 'management/install-backups/' + sha(before) + '/' + rel)
            if backup.exists() and backup.read_bytes() != before:
                raise ValueError('backup conflict: ' + rel)
    guard = guard_module()
    verify_upgrade(root, guard, raw, previous, package)
    person_only_switches(guard, {k: v for k, v in previous.get('guard', {}).items() if k != 'platform_adapters' or not kept},
                         allow_external_driver)
    guard_plans, guard_report = guard_plan(root, guard, guard_configs, previous.get('guard', {}),
                                           external_driver=allow_external_driver)
    if kept.get('platform_adapters'):
        guard_report['platform_adapters'] = kept['platform_adapters']
    prior_git = previous.get('guard', {}).get('git', {})
    if prior_git and guard.protected_writes(root).get(guard.RECEIPT) != sha(raw):
        if prior_git.get('trees') or prior_git.get('disabled'):
            raise ValueError('Git 登记来源未核实。请本人从可信备份恢复与留底一致的 management/install-receipt.json，再在会话外终端给安装命令加 --git-control on 重认并自检')
        prior_git = {}
    if git_control:
        outside_host_session(guard, 'Git 代办开关')
    git_registration = bool(guard_report['configs'] or git_control or prior_git.get('enabled')
                            or prior_git.get('disabled') or (root / guard.STATE / 'git').exists())
    if git_registration:
        guard_report['git'] = guard.git_control().registration(
            guard, root, bool(guard_report['configs']), prior_git, git_control)
    else:
        guard_report['git'] = dict(enabled=False, disabled=False, generation=prior_git.get('generation', 0),
                                   trees={}, notice='Git 代办保护未生效')
    output_roots = guard.draft_roots_plan(root, ROOT / PKG_RULES)
    if output_roots:
        plans.append(output_roots)
    plans.extend(guard_plans)
    report = {'package': package, 'target': str(root), 'skills_dir': skills_dir, 'entries': entries,
              'preserved_custom_common': preserved, 'preserved_custom_guidance': guidance,
              'guidance_review_required': guidance, 'experts': experts, 'guard': guard_report}
    notes = []
    absent = [EXPERTS[e][0] for e in EXPERTS if e not in chosen]
    default = [EXPERTS[e][0] for e in EXPERTS if e in chosen and not experts[e]['answered']]
    if absent:
        notes.append('不装：' + '、'.join(absent) + '。以后用同一版安装包加 --with 补装。')
    if default:
        notes.append(('没问过专家选择，' if not any(experts[e]['answered'] for e in EXPERTS) else '没有答到，')
                     + '按默认装：' + '、'.join(default) + '。')
    if edits:
        notes.append('这些文件改过、已登记，照旧留着：' + '、'.join(edits))
    if edited:
        notes.append('去掉的专家里这些文件改过，原件在备份里：' + '、'.join(edited))
    if foreign:
        notes.append('去掉的专家目录里有不是安装包带来的文件，留着没动：' + '、'.join(foreign))
    if unknown:
        notes.append('单对话查不到未完成的工作，请自己确认要去掉的专家没有做到一半的事。')
    if experts[IMPORTER]['installed'] and not experts[IMPORTER]['answered']:
        notes.append('项目接过自己的专家，照旧带着导入工具。')
    elif experts[IMPORTER]['answered'] and not experts[IMPORTER]['installed']:
        notes.append('不装导入工具。要接入自己的专家时加 --with 导入工具 补装，已启用的不受影响。')
    if before_experts and chosen != chosen_experts(before_experts):
        notes.append('改完请开新会话，重读入口。')
    if not apply:
        if unfinished:
            notes.append(UNFINISHED + work_lines(unfinished))
        question = {} if previous or answers else {'ask_first': expert_question()}
        if question:
            notes.append('第二问的答案安装时用不到。' + MODE_NEXT)
        return {'dry_run': True, 'changes': [x[0] for x in plans], 'removes': [x[0] for x in removals],
                'unfinished': unfinished, 'expert_notes': notes, **question, **report}

    with guard.ledger_evidence().project_lock(root):
        guard.ledger_evidence().maintenance(root)
        current_receipt = safe(root, guard.RECEIPT)
        if (current_receipt.read_bytes() if current_receipt.is_file() else None) != raw:
            raise ValueError('安装回执已变化，请去掉 --apply 重新预检，确认后再安装。')
        verify_upgrade(root, guard, raw, previous, package)
        verified = raw is not None and guard.protected_writes(root).get(guard.RECEIPT) == sha(raw)
        if git_registration and (git_control or previous.get('guard', {}).get('git') != guard_report['git']):
            module = guard.git_control()
            if any(row['status'] in module.PENDING for row in module.book(guard, root).values()):
                raise ValueError('请先按原号核实在途 Git 操作')
        history = previous if verified else {'managed': {'skills_dirs': recover_skill_dirs(root, guard, manifest)}}
        written = []
        for rel, before, data in plans:
            dest = safe(root, rel)
            current = dest.read_bytes() if dest.exists() else None
            if current != before:
                raise ValueError('concurrent edit; earlier writes kept, rerun preflight: ' + rel)
            if before is not None:
                backup = safe(root, 'management/install-backups/' + sha(before) + '/' + rel)
                if not backup.exists():
                    atomic(backup, before)
            atomic(dest, data)
            guard.record_write(root, rel, guard.protected_file_digest(root, dest), 'install')
            written.append({'path': rel, 'before': sha(before) if before is not None else None, 'after': sha(data)})
        for rel, before in removals:
            dest = safe(root, rel)
            if not dest.exists() or dest.read_bytes() != before:
                raise ValueError('concurrent edit; earlier writes kept, rerun preflight: ' + rel)
            backup = safe(root, 'management/install-backups/' + sha(before) + '/' + rel)
            if not backup.exists():
                atomic(backup, before)
            dest.unlink()
            guard.record_write(root, rel, None, 'install')
            for folder in dest.parents:
                if len(folder.relative_to(root).parts) < 3 or any(folder.iterdir()):
                    break
                folder.rmdir()
        guard_report['digest'] = guard.config_digest(root)
        result = {'installed': True, 'at': datetime.now(timezone.utc).isoformat(), 'written': written,
                  'managed': managed_inventory(root, dict(manifest, files=files), skills_dir, history),
                  'removed': [{'path': rel, 'before': sha(before)} for rel, before in removals],
                  'expert_notes': notes if previous else notes + [MODE_NEXT], **report, 'runtime_initialized': False,
                  'professional_business_sources_modified': False,
                  'note': 'Per-file atomic and rerunnable; not a project-wide transaction. Runtime and adoption are verified separately.'}
        if 'upgrade' in previous:
            result['upgrade'] = previous['upgrade']
        if written or not verified or any(guard_report[key] != previous.get('guard', {}).get(key)
                                                   for key in ('configs', 'disabled', 'post_tool_use',
                                                               'external_driver', 'git')) or any(
                result[key] != previous.get(key) for key in ('managed', 'experts')):
            atomic(receipt, json.dumps(result, ensure_ascii=False, indent=2).encode())
            guard.record_write(root, guard.RECEIPT, guard.sha(receipt),
                               'install-upgrade' if 'upgrade' in result else 'install')
        capture_baseline(root)
    return result


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--target', required=True, help='project root')
    p.add_argument('--apply', action='store_true', help='write changes (default: preview only)')
    p.add_argument('--skills-dir',
                   help='where the host discovers project skills, e.g. .agents/skills (default) or .claude/skills')
    p.add_argument('--entry', action='append',
                   help='instruction file that receives the managed entry block; repeatable (default AGENTS.md)')
    p.add_argument('--with', dest='with_experts', action='append', default=[], metavar='EXPERT',
                   help='install this expert, as the person answered; repeatable, or `all`: ' + ', '.join(OPTIONS))
    p.add_argument('--without', dest='without_experts', action='append', default=[], metavar='EXPERT',
                   help='leave this expert out, or remove it from an installed project; repeatable, or `all`')
    p.add_argument('--git-control', choices=('on', 'off'), help='本人在会话外重认或停用 Git 代办')
    p.add_argument('--guard-config', action='append',
                   help='include this project hook configuration in the installation approval; repeatable')
    p.add_argument('--allow-external-driver', action='store_true',
                   help='accept confirmations from sessions driven by an outside program (default off); such '
                        'grants cannot tell a person from a child process started by this project\'s agent')
    p.add_argument('--frontdesk-session', metavar='HOST:SESSION',
                   help='team projects: bind the front desk to this host session (replaces the earlier binding); '
                        'only this change is made, run by the person in a terminal outside any host session')
    args = p.parse_args()
    try:
        if args.frontdesk_session:
            result = bind_frontdesk(args.target, args.frontdesk_session, args.apply)
        else:
            result = install(args.target, args.apply, args.skills_dir, args.entry,
                             guard_configs=args.guard_config, allow_external_driver=args.allow_external_driver,
                             git_control=args.git_control, with_experts=args.with_experts,
                             without_experts=args.without_experts)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (ValueError, OSError, KeyError) as e:
        print(json.dumps({'error': str(e)}, ensure_ascii=False))
        raise SystemExit(1)
