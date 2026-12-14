"""在新版包中只读检查旧项目，列出未来升级需要处理的事项。
建议用 python3 -I -B 运行。未隔离时脚本会自行重启（Windows 需手动指定），
重启前解释器启动阶段的加载不在保护范围内。"""
import os
import sys

if (__name__ == '__main__' and sys._getframe().f_back is None
        and not (sys.flags.isolated and sys.flags.dont_write_bytecode)):
    if os.name == 'nt' or not sys.executable:
        sys.exit('请用 python3 -I -B 运行本预检。')
    os.execv(sys.executable, [sys.executable, '-I', '-B', os.path.abspath(__file__), *sys.argv[1:]])

sys.dont_write_bytecode = True

import argparse
from contextlib import closing, contextmanager
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import tempfile

RECEIPT = 'management/install-receipt.json'
TOOLS = 'matrix/orchestration/tools/'
BASE = 'matrix/base/tools/'
NOTE = '本版不提供原地升级；安装器仍会拒绝装有其他版本的项目；真升级在后续版本。'
INVALID = (ValueError, TypeError, AttributeError, KeyError, IndexError)


def load(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def read(path):
    value = json.loads(path.read_bytes())
    if not isinstance(value, dict):
        raise ValueError('需要对象')
    return value


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def safe(name):
    return (isinstance(name, str) and bool(Path(name).parts) and name == Path(name).as_posix() and not Path(name).is_absolute()
            and '..' not in Path(name).parts and '\x00' not in name and ':' not in name)


def inside(child, parent):
    path, anchor = child.resolve(), parent.stat()
    return any(os.path.samestat(a.stat(), anchor) for a in (path, *path.parents) if a.exists())


def scratch(target):
    # tempfile's automatic directory probe itself writes a file.
    for name in (os.environ.get('TMPDIR'), '/tmp', '/var/tmp', os.environ.get('TEMP')):
        if name:
            base = Path(name).resolve()
            if base.is_dir() and not inside(base, target):
                try:
                    temp = tempfile.TemporaryDirectory(dir=str(base))
                except OSError:
                    continue
                if inside(Path(temp.name), target):
                    os.rmdir(temp.name)
                    break
                return temp
    raise OSError('找不到项目外的临时目录')


DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
ACCESS = 'management/runtime/platform-access.json'
PRIVATE = {'.ssh', '.gnupg', '.aws', '.azure', '.kube', '.docker', '.git', '.codex', '.claude',
           'node_modules', '.venv', 'venv', '__pycache__', '.netrc', '_netrc', '.pgpass', '.npmrc',
           '.pypirc', '.git-credentials', 'auth.json', 'credentials', '.mcp.json', 'mcp.json'}
BUNDLE_FILE = re.compile(r'(management/(?:evidence/[^/]+|expert-validations/[^/]+/[^/]+/[^/]+))/files/(.+)', re.S)
SECRETS = set('credential credentials secret secrets token tokens password passwords passwd apikey'.split())
LEDGERS = ('tasks', 'single', 'affairs', 'coordination')
SIDECARS = ('-wal', '-shm', '-journal')
ABSENT, UNKNOWN = object(), object()


def private(part):
    name = part.lower()
    return (name in PRIVATE or name.startswith('.env') or re.fullmatch(r'id_[^.]+(?:\.pub)?', name)
            or name.endswith(('.pem', '.key', '.p12', '.pfx', '.jks', '.keystore', '.kdbx'))
            or SECRETS.intersection(re.split('[._-]', name)))


def parents(name):
    return [name, *(p.as_posix() for p in Path(name).parents if p.parts)]


class Project:
    """All source operations are relative to pinned directory descriptors."""
    def __init__(self, target, root, package, report, inst, old):
        self.root, self.report, self.info = root, report, report['read_only']
        self.meta, self.unreadable, self.copied = {}, self.info['skip_reasons'], set()
        self.store = load(package / TOOLS / 'ledger_store.py')
        self.dbs = {self.store.KINDS[k][0] for k in LEDGERS}
        self.allowed = {p + ext for p in self.dbs for ext in ('', *SIDECARS)} | {
            RECEIPT, ACCESS, 'management/project-identity.json'}
        self.manifest = read(package / 'MANIFEST.json')
        self.fd = os.open(target, DIRECTORY)
        self.inst, self.old = inst, old

    def skip(self, name, reason):
        self.unreadable[name] = reason

    def scan(self, fd, name, recurse=False):
        leaf = Path(name).name
        try:
            st = os.stat(leaf, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            return
        self.meta[name] = st
        if stat.S_ISLNK(st.st_mode):
            self.skip(name, 'link')
        elif stat.S_ISDIR(st.st_mode):
            if self.denied(name) and not BUNDLE_FILE.match(name):
                self.skip(name, 'private')
            elif recurse or name in self.dirs:
                child = os.open(leaf, DIRECTORY, dir_fd=fd)
                try:
                    for item in sorted(os.listdir(child)):
                        sub = name + '/' + item
                        self.scan(child, sub, recurse or sub in self.skills)
                finally:
                    os.close(child)
        elif not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            self.skip(name, 'hardlink_or_special')

    def denied(self, name):
        if name in self.trusted:
            return False
        if re.fullmatch(r'\.claude/settings[^/]*\.json|\.codex/(config\.toml|hooks\.json)', name, re.I):
            return True
        skill = name.startswith(self.prefixes) or (not self.file(name) and (
            name in self.hosts or name in self.dirs or name in self.skills))
        return any(private(Path(p).name) and not (skill and p in self.hosts and p.lower() in {'.claude', '.codex'})
                   for p in parents(name))

    def allowed_content(self, p):
        if p.startswith('management/'):
            return (p in self.allowed or re.fullmatch(r'management/(project-chain|stage-receipts|review-bindings)/[^/]+\.json', p)
                    or re.match(r'management/(evidence/[a-fA-F0-9]{64}|expert-validations)/', p))
        if p.startswith('experts/'):
            return re.fullmatch('experts/[^/]+/[^/]+/manifest[.]json', p)
        return p in self.entries or p.startswith(('matrix/', *self.prefixes)) or ('/' not in p and p.lower().endswith('.md'))

    def file(self, p):
        return p in self.meta and stat.S_ISREG(self.meta[p].st_mode)

    def blocked(self, p):
        return next((a for a in parents(p) if a in self.unreadable), None)

    @contextmanager
    def parent(self, name):
        fd = os.dup(self.fd)
        try:
            for p in reversed(parents(name)[1:]):
                if p not in self.meta:
                    self.scan(fd, p)
                if p not in self.meta or p in self.unreadable or not stat.S_ISDIR(self.meta[p].st_mode):
                    yield None
                    return
                child = os.open(Path(p).name, DIRECTORY, dir_fd=fd)
                os.close(fd)
                fd = child
            yield fd
        finally:
            os.close(fd)

    def fetch(self, name, reference=False):
        if name in self.copied:
            return
        with self.parent(name) as fd:
            if fd is None:
                return
            if name not in self.meta:
                self.scan(fd, name)
            if not self.file(name) or self.unreadable.get(name) in ('link', 'hardlink_or_special'):
                return
            if self.denied(name) or (not reference and not self.allowed_content(name)):
                self.skip(name, 'private')
                return
            dest = self.root / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            source = os.open(Path(name).name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
            with os.fdopen(source, 'rb') as stream:
                current = os.fstat(source)
                if not os.path.samestat(self.meta[name], current) or current.st_nlink != 1:
                    raise OSError('复制期间文件类型改变')
                with dest.open('xb') as out:
                    shutil.copyfileobj(stream, out)
            self.unreadable.pop(name, None)
            self.copied.add(name)

    def mapped(self, files):
        return {self.inst.target_path(p, d): v for p, v in files.items()
                if safe(p) and self.inst.managed(p) for d in self.dirs}

    def collect(self):
        self.dirs, self.hosts, self.skills, self.trusted, self.prefixes = [], set(), set(), set(), ()
        self.fetch(RECEIPT)
        self.receipt = {}
        if RECEIPT in self.copied:
            try:
                data = read(self.root / RECEIPT)
                if (not isinstance(data.get('package'), str) or not data['package']
                        or not all(isinstance(data.get(k, []), list) for k in ('written', 'entries'))):
                    raise ValueError()
                self.receipt = data
            except INVALID:
                self.report['refusals'].append('安装回执损坏，请恢复回执。')
        try:
            self.dirs = skill_dirs(self.receipt)
        except INVALID:
            self.report['unverifiable'].append('技能目录无法核实，按默认位置列出。')
            self.dirs = ['.agents/skills']
        self.hosts = {d.split('/')[0] for d in self.dirs}
        self.entries = [p for p in self.receipt.get('entries', []) if safe(p) and '/' not in p]
        managed = self.receipt.get('managed')
        rows = managed.get('files') if isinstance(managed, dict) else None
        self.new = self.mapped(self.manifest['files'])
        self.previous = {}
        if self.old:
            try:
                installed = self.receipt.get('package')
                if not installed:
                    for name in sorted(os.listdir(self.fd)):
                        if name.lower().endswith('.md'):
                            self.fetch(name)
                    markers = self.inst.other_release(self.root, self.manifest['package'])
                    installed = next((m[0] for marker in markers for m in self.inst.KIT_VERSION.finditer(marker)), None)
                source = read(self.old / 'MANIFEST.json')
                if not installed or source['package'] != installed or not isinstance(source['files'], dict):
                    raise ValueError()
                previous = self.mapped(source['files'])
                if not all(re.fullmatch('[0-9a-f]{64}', v) for v in previous.values()):
                    raise ValueError()
                self.previous = previous
            except INVALID + (OSError,):
                self.report['unverifiable'].append('旧包清单无法核实，改查回执。')
                self.old = None
        self.trusted = self.new.keys() | self.previous.keys()
        self.managed = self.trusted | {r['path'] for r in self.receipt.get('written', []) +
                       (rows if isinstance(rows, list) else []) if isinstance(r, dict) and safe(r.get('path'))}
        self.skills = {'/'.join(p.split('/')[:3]) for p in self.managed if p.startswith(tuple(d+'/' for d in self.dirs))}
        self.prefixes = tuple(s + '/' for s in self.skills)
        trees = {'matrix', 'management', 'experts'}
        fixed = trees | set(self.entries) | set(self.inst.LEGACY_FILES) | set(self.dirs)
        scope = fixed | self.managed
        # Hooks in written need a type check even though their contents are private.
        extra = {p for p in self.managed if not p.startswith(('matrix/', 'management/', 'experts/', *self.prefixes))}
        for p in sorted(fixed | extra):
            with self.parent(p) as fd:
                if fd is not None:
                    self.scan(fd, p, p in trees)
        for p in sorted(os.listdir(self.fd)):
            if p not in self.meta and (p.lower().endswith('.md') or
                    stat.S_ISLNK(os.stat(p, dir_fd=self.fd, follow_symlinks=False).st_mode)):
                self.scan(self.fd, p)
        for p in sorted(self.meta):
            if self.unreadable.get(p) == 'link' and (p.startswith(('matrix/', 'management/', 'experts/', *self.prefixes))
                    or any(s == p or s.startswith(p + '/') for s in scope)):
                self.report['refusals'].append(f'{p} 是符号链接，请核实后换成实际文件或目录。')
            if self.file(p) and not BUNDLE_FILE.match(p):
                self.fetch(p)

    def finish(self):
        self.info.update(copied_paths=len(self.copied), skipped=sorted(self.unreadable), unreadable=len(self.unreadable))
        for p, reason in sorted(self.unreadable.items()):
            if (p in self.managed or p in self.entries or p in self.allowed or p.startswith(('matrix/', *self.prefixes))
                    or any(q.startswith(p + '/') for q in self.managed)):
                self.report['unverifiable'].append(f'{p} 无法读取（{reason}），无法核实。')


def skill_dirs(receipt):
    primary = receipt.get('skills_dir', '.agents/skills')
    extra = (receipt.get('managed') or {}).get('skills_dirs', [])
    if not isinstance(extra, list):
        raise ValueError('受管目录无效')
    dirs = [primary] + extra
    if not all(safe(p) and len(Path(p).parts) == 2 for p in dirs):
        raise ValueError('技能目录无效')
    return sorted(set(dirs))


def version(name):
    match = re.search(r'/(\d+)\.(\d+)(?:\.(\d+))?$', name)
    return tuple(map(int, match.groups('0'))) if match else ()


def changes(project, report):
    receipt, inst = project.receipt, project.inst
    refuse, unknown = report['refusals'], report['unverifiable']
    result = {key: [] for key in ('add', 'replace', 'same', 'custom_both', 'custom_common', 'remove')}
    result.update(entries=project.entries, entry_policy='只替换受管块，保留块外文字。')
    new, old, previous = project.new, project.old, project.previous
    written = {r['path']: r.get('after') for r in receipt.get('written', [])
               if isinstance(r, dict) and safe(r.get('path'))}
    managed = receipt.get('managed') or {}
    try:
        rows = managed['files']
        inventory = {r['path']: r['sha256'] for r in rows if safe(r['path'])
                     and re.fullmatch('[0-9a-f]{64}', r['sha256'])}
        prefixes = tuple(d + '/' for d in ['matrix', *skill_dirs(receipt)])
        if (not isinstance(rows, list) or len(inventory) != len(rows) or not managed['skills_dirs']
                or not all(p.startswith(prefixes) for p in inventory)):
            raise ValueError()
    except INVALID:
        inventory = None
        if managed:
            unknown.append('受管清单不完整，改查末次写入。')
    known = {p: v for p, v in written.items() if isinstance(v, str) and re.fullmatch('[0-9a-f]{64}', v)}
    known.update(inventory or {})
    for p in sorted(written.keys() | (inventory or {}).keys()):
        if p not in project.meta and not project.blocked(p):
            refuse.append(f'安装缺件 {p}，请从备份恢复。')
        elif p in project.meta and not project.file(p):
            refuse.append(f'{p} 类型异常，请恢复普通文件。')
    present = {p for p in project.meta if p.startswith(('matrix/', *project.prefixes)) and project.file(p)}
    gap = present - known.keys()
    result['receipt_gap'] = len(gap)
    if gap:
        unknown.append(f'有 {len(gap)} 个受管文件不在回执里，给出旧版包可以核得更全。')
    if present and not receipt and not project.blocked(RECEIPT):
        refuse.append('有受管文件却没有有效安装回执，请核实安装是否完成。')
    for p in sorted(new.keys() | previous.keys() | present):
        if project.blocked(p):
            continue
        if p in project.meta and not project.file(p):
            refuse.append(f'{p} 类型异常，请恢复普通文件。')
            continue
        actual = sha(project.root / p) if p in present else None
        before = previous.get(p, ABSENT) if old else known.get(p, ABSENT if inventory is not None else UNKNOWN)
        if actual and before is UNKNOWN:
            unknown.append(f'{p} 缺旧版摘要，无法判断是否混入新版。')
        elif actual and before != actual:
            if actual == new.get(p) and report['installed'] != report['candidate']:
                refuse.append(f'{p} 混入新版，请恢复同一版文件。')
            elif p.endswith('.py') and actual != new.get(p):
                refuse.append(f'{p} 手换文件来路不明，请移出受管目录或说明来路。')
        if p not in new:
            if actual and before is ABSENT:
                unknown.append(f'{p} 不属于旧版也不属于新版，升级不处理。')
            elif actual and before is not UNKNOWN:
                result['remove'].append(p)
        elif not actual:
            result['add'].append(p)
        elif actual == new[p]:
            result['same'].append(p)
        elif actual == before:
            result['replace'].append(p)
        elif before is not UNKNOWN:
            result['custom_common' if p in inst.CRITICAL_COMMON else 'custom_both'].append(p)
        if re.fullmatch(r'matrix/professions/[^/]+/profession.json', p) and p not in new:
            if p in previous or (not old and p in known):
                report['reasons'].append(f'专业已移出新版，请先迁移 {p}。')
            elif actual:
                refuse.append(f'{p} 是自建专业，请先核实迁移办法。')
    return result


def entries(project, report):
    inst, candidate = project.inst, report['candidate']
    versions = {}
    for p in sorted(project.copied):
        if '/' in p or not (p.lower().endswith('.md') or p in project.entries):
            continue
        text = (project.root / p).read_text(errors='replace')
        if inst.BEGIN not in text and inst.END not in text:
            continue
        block, end, _ = text.partition(inst.BEGIN)[2].partition(inst.END)
        versions[p] = {m[0] for m in inst.KIT_VERSION.finditer(block)}
        if not end or text.count(inst.BEGIN) != 1 or text.count(inst.END) != 1:
            report['unverifiable'].append(f'{p} 入口块不完整或重复，无法核实。')
    if report['installed'] != candidate or any(v - {candidate} for v in versions.values()):
        for p, found in versions.items():
            if candidate in found:
                report['refusals'].append(f'{p} 入口混入新版，请恢复一致版本。')
    return bool(versions)


def add_output(report, name, kind, key, ref=None):
    path = ref['path'] if isinstance(ref, dict) and ref.get('path') else f'{kind}/{key}'
    tag = (path, ref['sha256']) if isinstance(ref, dict) and ref.get('sha256') else (kind, key)
    if tag not in report['_outputs']:
        report['_outputs'].add(tag)
        report['confirmed_outputs'].append(dict(name=name, path=path, checks=['无法核实'] * 4))


def chain(project, package, report):
    root, unknown, refuse = project.root, report['unverifiable'], report['refusals']
    evidence = load(package / BASE / 'review_evidence.py')
    identity = evidence.IDENTITY_PATH
    paths, receipts, bindings = ([p for p in project.meta if re.fullmatch(f'management/{d}/[^/]+[.]json', p)]
                                 for d in ('project-chain', 'stage-receipts', 'review-bindings'))
    if bindings:
        unknown.append(f'审阅绑定 {len(bindings)} 份未逐份核验。')
    if identity not in project.meta:
        if paths or receipts or bindings:
            refuse.append('已有登记缺项目身份，请从原项目恢复身份和登记链。')
        return
    if project.blocked(identity):
        return
    try:
        body = read(root / identity)
        if body.get('format') != 'matrix-project-identity/1':
            report['reasons'].append('身份格式变化，请先核实身份。')
            unknown.append('旧身份格式无法核实。')
            return
        evidence.project_identity(root)
        skipped = {p for p in paths + receipts if project.blocked(p)}
        rows, previous, contexts = [], None, {}
        for seq, p in enumerate(sorted(paths), 1):
            if Path(p).name != '%06d.json' % seq:
                raise ValueError()
            if p in skipped:
                previous = UNKNOWN
                continue
            row = read(root / p)
            if (not isinstance(row['kind'], str) or row['seq'] != seq or (previous is not UNKNOWN and row['prev_sha256'] != previous)
                    or row['project_id'] != body['project_id'] or not row['kind'] or not row['recorded_at']
                    or row['mode_at_seal'] not in ('team', 'single_conversation')):
                raise ValueError()
            previous = sha(root / p)
            rows.append(row)
            project.team |= row['mode_at_seal'] == 'team'
            ref, name = row['ref'], row['ref']['path']
            if not safe(name) or not re.fullmatch('[0-9a-f]{64}', ref['sha256']):
                refuse.append('登记链断裂，登记引用非法。')
                return
            if (m := BUNDLE_FILE.match(name)) and m[2] not in {f['logical_path'] for f in read(root / m[1] / 'manifest.json')['files']}:
                raise ValueError()
            project.fetch(name, reference=True)
            blocked = project.blocked(name)
            if blocked:
                if project.unreadable[blocked] == 'link':
                    refuse.append(f'登记引用经过符号链接 {blocked}。')
                skipped.add(name)
            else:
                evidence.verify_ref(root, ref)
        if not skipped:
            rows = evidence.project_chain(root)
        registered = {(r['kind'], r['ref']['path'], r['ref']['sha256']) for r in rows}
        for row in rows:
            ref, kind, name = row['ref'], row['kind'], row['ref']['path']
            if name in skipped:
                continue
            if kind == 'bundle':
                manifest = read(root / name)
                prefix = str(Path(name).parent / 'files') + '/'
                members = {m['logical_path']: m['sha256'] for m in manifest['files']}
                if (any(set(m) != {'logical_path', 'sha256'} for m in manifest['files'])
                        or manifest['format'] != 'matrix-evidence-bundle/1' or len(members) != len(manifest['files'])
                        or not all(safe(k) and re.fullmatch('[0-9a-f]{64}', v) for k, v in members.items())
                        or any(p.startswith(prefix) and project.file(p) and p[len(prefix):] not in members for p in project.meta)):
                    raise ValueError()
                for k in members:
                    project.fetch(prefix + k)
                missing = {k for k in members if project.blocked(prefix + k)}
                context = contexts[name] = manifest['context']
                if context.get('project_id', body['project_id']) != body['project_id']:
                    refuse.append('证据包属于别的项目。')
                if missing:
                    skipped.update(prefix + k for k in missing)
                    for k in members.keys() - missing:
                        evidence.verify_ref(root / prefix, dict(path=k, sha256=members[k]))
                    continue
                evidence.verify_registered_bundle(root, ref)
                if context.get('confirmation_receipt') or context.get('outcome') == 'approved':
                    add_output(report, context.get('scope') or context.get('stage') or name, kind, name, ref)
            elif kind != 'stage_receipt':
                unknown.append(f'登记种类 {kind} 无法核实。')
                if 'confirm' in kind:
                    data = read(root / name) if name.endswith('.json') else {}
                    add_output(report, data.get('name') or data.get('scope') or name, kind, name, ref)
        if skipped:
            unknown.append(f'登记链有 {len(skipped)} 份引用无法读取，无法核实。')
        for p in sorted(set(receipts) - skipped):
            stored = read(root / p)
            bundle = stored['bundle']
            if (Path(p).name != bundle['sha256'] + '.json' or ('stage_receipt', p, sha(root / p)) not in registered
                    or ('bundle', bundle['path'], bundle['sha256']) not in registered):
                raise ValueError()
            if not skipped:
                evidence.stage_receipt(root, bundle)
            elif bundle['path'] in contexts:
                context = contexts[bundle['path']]
                expected = dict(bundle=bundle, **{k: context.get(k) for k in ('role', 'stage', 'state_path')})
                if 'project_id' in stored:
                    expected['project_id'] = context['project_id']
                if stored != expected:
                    raise ValueError()
    except INVALID + (OSError,):
        refuse.append('登记链断裂或证据摘要不符，请恢复原登记及证据。')


def schema(db):
    return [tuple(row) for row in db.execute('SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name')]


def platform(project, package, report):
    if ACCESS not in project.meta:
        return
    try:
        config = read(project.root / ACCESS)
        api = load(package / TOOLS / 'platform_api.py')
        if config.get('schema') != api.SPEC:
            report['unverifiable'].append('外部平台配置版本无法核实。')
        elif any(isinstance(v, dict) and v.get('active') is True and api.pm.nonempty(v.get('actor'))
                 for v in config.get('principals', {}).values()):
            note = '配置里 enabled 为假，但正式鉴权不看这个键。' if config.get('enabled') is False else ''
            report['refusals'].append('外部平台接管运行，请把主体停用或删除平台配置后再预检。' + note)
    except INVALID + (OSError,):
        report['refusals'].append('平台配置无法核实，请先确认平台已停用。')


def ledgers(project, package, report):
    root, store, unknown = project.root, project.store, report['unverifiable']
    blank = root.parent / 'blank'
    (blank / 'management/write-control').mkdir(parents=True)
    bindings, flight = set(), report['in_flight']
    report['task_database'] = '已发现'
    if store.TASKS not in project.meta:
        team = project.team or any(p in project.meta for p in ('management/instance-config.json',
                'management/views/index.md', *(store.TASKS + ext for ext in SIDECARS)))
        report['task_database'] = '缺失' if team else '不适用'
        if team:
            report['refusals'].append('有团队记录却缺任务库，请恢复任务库。如为单对话，请核实遗留的 instance-config.json。')
    if not project.dbs.intersection(project.copied):
        return bindings
    pm = load(package / TOOLS / 'pm_tasks.py')
    coord = load(package / TOOLS / 'coordination.py')

    def expected(kind, rel):
        if kind == 'coordination':
            coord.execute(blank, dict(op='init', config=dict(protocol='professional-collaboration/0.1',
                                                              authorization='precheck', frontdoor_id='precheck')))
            fresh = sqlite3.connect(blank / rel)
        elif kind == 'tasks':
            fresh = pm.connect(blank)
        else:
            guard = load(package / TOOLS / 'write_guard.py')
            fresh = getattr(store, kind)(blank, guard.connect_ledger).writer()
        with closing(fresh):
            return schema(fresh)

    def record(table, key, data, typ=None):
        if not isinstance(data, dict) or not isinstance(key, str):
            raise ValueError()
        if table == 'tasks':
            state = data['state']
            if state not in pm.STATES or state in pm.STATES - pm.TERMINAL - {'planned'}:
                flight.append(dict(task=key, state=state))
                if state not in pm.STATES:
                    unknown.append(f'任务 {key} 未知状态 {state}。')
            if (data.get('human_review') or {}).get('outcome') == 'approved':
                add_output(report, data.get('title') or key, table, key)
        elif table == 'pm_records':
            if typ == 'instance':
                ref = data.get('expert')
                if ref and ref != {'id': 'builtin', 'version': 'installed'} and all(
                        safe(ref.get(k)) and '/' not in ref[k] for k in ('id', 'version')):
                    bindings.add((ref['id'], ref['version']))
            elif typ == 'runtime_owner' and key == 'project' and data['mode'] == 'external':
                report['refusals'].append('运行已交外部平台接管，请先协调停用平台。')
            elif typ == 'launch' and data['state'] in pm.platform.ACTIVE:
                flight.append(dict(launch=key, state=data['state']))
            if typ == 'p1_connection':
                add_output(report, 'P-1 接入 ' + str(data.get('scope') or key), typ, key, data.get('stage_receipt'))
            elif typ == 'expert_validation':
                add_output(report, key, typ, key, data.get('bundle'))
            elif data.get('confirmation_receipt'):
                add_output(report, data.get('scope') or key, typ, key, data['confirmation_receipt'])
        elif table == 'requests' and coord.leased(data):
            flight.append(dict(request=key, ledger=kind))
        elif table == 'write_grants' and data['revoked'] is False and not data.get('consumed'):
            flight.append(dict(grant=key, ledger=kind))

    queries = dict(tasks='id,data', pm_records='id,data,kind', requests='id,body', write_grants='id,data',
                   permissions='id,remaining', replies='1')
    for kind in LEDGERS:
        rel = store.KINDS[kind][0]
        if rel not in project.copied:
            continue
        try:
            with closing(sqlite3.connect((root / rel).as_uri() + '?mode=ro', uri=True)) as db:
                db.execute('PRAGMA trusted_schema=OFF')
                actual = schema(db)
                try:
                    if actual != expected(kind, rel):
                        report['reasons'].append(f'{kind} 库结构变化，请先迁移台账。')
                except INVALID + (sqlite3.Error, OSError, RuntimeError):
                    unknown.append(f'{kind} 库结构无法比对。')
                tables = {name for typ, name, _, sql in actual if typ == 'table' and sql.startswith('CREATE TABLE')}
                db.text_factory = bytes
                for table, columns in queries.items():
                    if table not in tables:
                        continue
                    bad = 0
                    try:
                        for row in db.execute(f'SELECT {columns} FROM {table}'):
                            try:
                                row = tuple(v.decode('utf-8') if isinstance(v, bytes) else v for v in row)
                                if table == 'replies':
                                    unknown.append('旧答复是否全部封存无法核实，请逐份确认。')
                                    break
                                if table == 'permissions':
                                    if isinstance(row[0], str) and row[1] > 0:
                                        flight.append(dict(grant=row[0], ledger=kind))
                                else:
                                    record(table, row[0], json.loads(row[1]), *row[2:])
                            except INVALID:
                                bad += 1
                    except sqlite3.Error:
                        unknown.append(f'{kind}.{table} 表无法核实。')
                    if bad:
                        unknown.append(f'{kind}.{table} 有 {bad} 条记录无法解析。')
        except sqlite3.Error:
            unknown.append(f'{kind} 台账无法核实，请检查完整性和格式。')
    return bindings


def experts(project, package, bindings, report):
    root = project.root
    practice = load(package / BASE / 'practice_profiles.py')
    lock = package / 'matrix/base/expert-contracts.json'
    if not lock.exists():
        report['unverifiable'].append('新包没有约定清单，只比摘要。')
    found = {tuple(p.split('/')[1:]) for p, st in project.meta.items() if stat.S_ISDIR(st.st_mode)
             and re.fullmatch('experts/[^/]+/[^/]+', p)}
    for key, version_id in sorted(found | bindings):
        path = root / 'experts' / key / version_id / 'manifest.json'
        row = dict(id=key, version=version_id, bound=(key, version_id) in bindings, status='missing_record')
        report['experts'].append(row)
        try:
            m = read(path)
            profession = row['profession'] = m['profession']
            if (m['id'], m['version']) != (key, version_id) or not safe(profession) or '/' in profession:
                raise ValueError()
            registry = read(root / 'matrix/professions' / profession / 'profession.json')
            if registry['id'] != profession or not re.fullmatch('[0-9a-f]{64}', m['framework_contract_sha256']):
                raise ValueError()
            stages = m.get('stages')
            contract = practice.professional_contract(registry, stages)
            same = contract['sha256'] == m['framework_contract_sha256']
            if lock.exists():
                current = practice.contract_revision(profession)
                saved = m['framework_contract_revision']
                row.update(old_revision=saved['revision'], new_revision=current['revision'])
                if type(saved['revision']) is not int:
                    raise ValueError()
                same = same and saved['revision'] == current['revision'] and saved.get('contract', 1) == current['contract']
                candidate = read(package / 'matrix/professions' / profession / 'profession.json')
                try:
                    same = same and practice.professional_contract(candidate, stages)['sha256'] == contract['sha256']
                except ValueError:
                    same = False
            row['status'] = 'carry_over' if same else 'revalidate'
            if not same:
                row['note'] = '仅此包需重验，其他专业不受影响。'
        except INVALID + (OSError,):
            report['unverifiable'].append(f'{key}/{version_id} 缺专家或约定记录，请补齐。')


def inspect(project, package, report):
    root, inst = project.root, project.inst
    candidate = report['candidate'] = project.manifest['package']
    try:
        markers = inst.other_release(root, candidate)
    except INVALID:
        markers = []
    markers.extend(p for p in inst.LEGACY_FILES if p in project.meta and p not in markers)
    report['markers'] = markers
    matches = [m[0] for marker in markers for m in inst.KIT_VERSION.finditer(marker)]
    installed = report['installed'] = project.receipt.get('package') or next(iter(matches), None)
    has_entry = entries(project, report)
    if any(version(p) > version(candidate) for p in [*matches, installed or '']):
        report['refusals'].append('目标版本较低，不能降级，请换用更高版本。')
    report['changes'] = changes(project, report)
    platform(project, package, report)
    project.team = False
    report['_outputs'] = set()
    chain(project, package, report)
    bindings = ledgers(project, package, report)
    del report['_outputs']
    experts(project, package, bindings, report)
    project.finish()
    reasons = report['reasons']
    if any(p in markers for p in inst.LEGACY_FILES) or any(
            m in marker for marker in markers for m in inst.LEGACY_MARKERS):
        reasons.append('旧版受管路径变化，请先安排迁移。')
    if report['refusals']:
        category = 'refused'
        reasons.extend(report['refusals'])
    elif reasons:
        category = 'large'
    elif not (has_entry or markers or report['experts'] or report['in_flight'] or report['confirmed_outputs']
              or project.meta.keys() & (project.dbs | {RECEIPT, 'management/project-identity.json'})
              or any(project.file(p) and p.startswith(('matrix/', 'management/project-chain/',
                     'management/stage-receipts/', 'management/review-bindings/')) for p in project.meta)):
        category = 'not_installed'
        reasons.append('未发现安装记录，请按新项目安装说明核实。')
    else:
        category = 'medium'
    if report['in_flight']:
        reasons.append('在途工作交回或收口后再升。')
    if any(e['bound'] and e['status'] == 'revalidate' for e in report['experts']):
        reasons.append('实例绑定的专家约定已变，请先重验相关包。')
    if category != 'not_installed':
        reasons.append('本版无法核实确认成果的四格比对，请保留原项目，暂不判小类。')
    report['category'] = category


def page(report):
    changes = report['changes']
    lines = [f"现装 {report['installed'] or '未知'} → 目标 {report['candidate']}，类别 {report['category']}，时长待定。"]
    lines.append('任务库：' + report['task_database'])
    lines.extend('原因：' + r for r in report['reasons'])
    lines.extend('确认成果待比对：' + str(r['name']) for r in report['confirmed_outputs'])
    for row in report['experts']:
        if row['status'] != 'carry_over':
            lines.append(f"专家 {row['id']}/{row['version']} {row.get('profession', '')} "
                         f"{row.get('old_revision', '?')} → {row.get('new_revision', '?')}，"
                         + row.get('note', '请补齐记录。'))
    lines.extend('在途：' + json.dumps(x, ensure_ascii=False) for x in report['in_flight'])
    lines.append('，'.join(f'{label} {len(changes[key])} 件' for key, label in
                          [('add', '新增'), ('replace', '替换'), ('same', '不变'), ('remove', '移除')]))
    for key, label in [('custom_common', '共用规则先手工合并'), ('custom_both', '双方均改，请提供合并稿')]:
        if changes[key]:
            lines.append(label + '：' + '、'.join(changes[key]))
    if changes['entries']:
        lines.append('、'.join(changes['entries']) + ' ' + changes['entry_policy'])
    lines.extend(report['unverifiable'])
    if report['isolation'] != 'isolated':
        lines.append('当前未隔离，请用 python3 -I -B 运行本预检。')
    return '\n'.join(lines + [report['note']])


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(1, message + '\n')


def main():
    parser = Parser(description=__doc__)
    parser.add_argument('--target', type=Path, required=True)
    parser.add_argument('--old-package', type=Path)
    parser.add_argument('--text', action='store_true')
    args = parser.parse_args()
    package = next((p for p in Path(__file__).resolve().parents
                    if (p / 'MANIFEST.json').is_file() and (p / 'install.py').is_file()), None)
    if not package:
        parser.error('请在新版包目录运行')
    target = args.target.resolve()
    if not target.is_dir() or inside(target, package) or inside(package, target) or args.target.is_symlink():
        parser.error('请选择独立且存在的项目目录，把新版包放到项目外再运行')
    if args.old_package:
        old = args.old_package.resolve()
        if (not old.is_dir() or inside(old, target) or inside(target, old)
                or (old / 'MANIFEST.json').is_symlink()):
            parser.error('请提供项目外的旧版包目录')
    info = dict(skip_reasons={}, temp_removed=False)
    result = dict(schema='matrix-upgrade-precheck/1', target=str(target), upgrade_available_in_this_release=False,
                  note=NOTE, reasons=[], refusals=[], experts=[], in_flight=[], confirmed_outputs=[],
                  isolation='isolated' if sys.flags.isolated else 'not_isolated',
                  unverifiable=[], read_only=info)
    with scratch(target) as temp:
        root = Path(temp) / 'project'
        root.mkdir()
        inst = load(package / "install.py")
        project = Project(target, root, package, result, inst, args.old_package)
        try:
            project.collect()
            inspect(project, package, result)
        finally:
            os.close(project.fd)
    info['temp_removed'] = not Path(temp).exists()
    print(page(result) if args.text else json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        print('预检出错：' + str(error), file=sys.stderr)
        raise SystemExit(2)
