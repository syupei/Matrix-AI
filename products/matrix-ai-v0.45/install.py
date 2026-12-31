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


def block(package, skills_dir):
    return BLOCK_TEMPLATE.format(package=package, skills=skills_dir)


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


def install(target, apply=False, skills_dir='.agents/skills', entries=('AGENTS.md',), *, guard_configs=None,
            allow_external_driver=False, git_control=None):
    root = Path(target).resolve()
    if not root.is_dir():
        raise ValueError('target project must exist')
    if apply:
        guard_module().ledger_evidence().maintenance(root)
    skills_dir = check_skills_dir(skills_dir)
    entries = [check_entry(e) for e in (entries or ['AGENTS.md'])]
    manifest = json.loads((ROOT / 'MANIFEST.json').read_text())
    other = other_release(root, manifest['package'])
    if other:
        raise ValueError('another release is installed (' + '; '.join(other) + '); this release is for new projects '
                         'only and does not upgrade or migrate them')
    guidance_keys = {PKG_SKILLS + r + '/GUIDANCE-INDEX.md' for r in ROLES} | {'matrix/base/GUIDANCE-INDEX.md'}
    plans, preserved, guidance = [], [], []

    for rel, expected in sorted(manifest['files'].items()):
        if not managed(rel):
            continue
        data = (ROOT / rel).read_bytes()
        if sha(data) != expected:
            raise ValueError('package hash mismatch: ' + rel)
        dest_rel = target_path(rel, skills_dir)
        dest = safe(root, dest_rel)
        before = dest.read_bytes() if dest.exists() else None
        if before == data:
            continue
        if before is not None:
            if rel in guidance_keys:
                guidance.append(dest_rel)
                continue
            if rel.startswith(PKG_RULES) and rel not in CRITICAL_COMMON:
                preserved.append(dest_rel)
                continue
            raise ValueError('custom/unknown existing file requires merge before install: ' + dest_rel)
        plans.append((dest_rel, before, data))

    package = manifest['package']
    new_block = block(package, skills_dir)
    for entry in entries:
        dest = safe(root, entry)
        before = dest.read_bytes() if dest.exists() else None
        content = (before or b'').decode()
        updated = update_entry(content, new_block)
        if updated.encode() != before:
            plans.append((entry, before, updated.encode()))

    # Validate every destination before any mutation.
    for rel, before, _ in plans:
        if before is not None:
            backup = safe(root, 'management/install-backups/' + sha(before) + '/' + rel)
            if backup.exists() and backup.read_bytes() != before:
                raise ValueError('backup conflict: ' + rel)
    receipt = safe(root, 'management/install-receipt.json')
    raw = receipt.read_bytes() if receipt.is_file() else None
    previous = json.loads(raw) if raw is not None else {}
    guard = guard_module()
    verify_upgrade(root, guard, raw, previous, package)
    person_only_switches(guard, previous.get('guard', {}), allow_external_driver)
    guard_plans, guard_report = guard_plan(root, guard, guard_configs, previous.get('guard', {}),
                                           external_driver=allow_external_driver)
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
              'guidance_review_required': guidance, 'guard': guard_report}
    if not apply:
        return {'dry_run': True, 'changes': [x[0] for x in plans], **report}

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
        guard_report['digest'] = guard.config_digest(root)
        result = {'installed': True, 'at': datetime.now(timezone.utc).isoformat(), 'written': written,
                  'managed': managed_inventory(root, manifest, skills_dir, history),
                  **report, 'runtime_initialized': False,
                  'professional_business_sources_modified': False,
                  'note': 'Per-file atomic and rerunnable; not a project-wide transaction. Runtime and adoption are verified separately.'}
        if 'upgrade' in previous:
            result['upgrade'] = previous['upgrade']
        if written or not verified or any(guard_report[key] != previous.get('guard', {}).get(key)
                                                   for key in ('configs', 'disabled', 'post_tool_use',
                                                               'external_driver', 'git')) or result['managed'] != previous.get('managed'):
            atomic(receipt, json.dumps(result, ensure_ascii=False, indent=2).encode())
            guard.record_write(root, guard.RECEIPT, guard.sha(receipt),
                               'install-upgrade' if 'upgrade' in result else 'install')
        capture_baseline(root)
    return result


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--target', required=True, help='project root')
    p.add_argument('--apply', action='store_true', help='write changes (default: preview only)')
    p.add_argument('--skills-dir', default='.agents/skills',
                   help='where the host discovers project skills, e.g. .agents/skills or .claude/skills')
    p.add_argument('--entry', action='append',
                   help='instruction file that receives the managed entry block; repeatable (default AGENTS.md)')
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
            result = install(args.target, args.apply, args.skills_dir, args.entry or ['AGENTS.md'],
                             guard_configs=args.guard_config, allow_external_driver=args.allow_external_driver,
                             git_control=args.git_control)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (ValueError, OSError, KeyError) as e:
        print(json.dumps({'error': str(e)}, ensure_ascii=False))
        raise SystemExit(1)
