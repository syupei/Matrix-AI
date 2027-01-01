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
from contextlib import closing, contextmanager, suppress
from functools import lru_cache
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import struct
import tempfile
import unicodedata

RECEIPT = 'management/install-receipt.json'
LEGACY = ('matrix-ai/0.38', 'matrix-ai/0.40', 'matrix-ai/0.41')
ARCHIVE_INDEX = 'management/legacy/v0.38/manifest.json'
TOOLS = 'matrix/orchestration/tools/'
BASE = 'matrix/base/tools/'
NOTE = '预检不执行升级，换版须用独立发行包的 upgrade.py。安装器仍拒绝异版。恢复工作或首次业务写入后不可整退。升到 0.44 后若自行在 model-fit.json 加入 retrospective，回退 0.43 前请先移除该项。'
WRITES = 'management/write-control/protected-writes.jsonl'
CELLS = ('pass_pass', 'pass_fail', 'fail_pass', 'fail_fail', 'unknown')
SOURCES = ('stage', 'bundle', 'human', 'binding', 'intake', 'tone', 'display', 'tasks', 'p1_connection', 'direction_sample',
           'input_admission', 'input', 'delivery', 'release', 'expert_validation', 'instance', 'reply', 'candidate')
INVALID = (ValueError, TypeError, AttributeError, KeyError, IndexError)


def load(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@lru_cache(maxsize=1)
def review_evidence():
    return load(Path(__file__).resolve().parents[2] / 'base/tools/review_evidence.py')


@contextmanager
def transaction_directory(tx, parts):
    """逐级固定事务目录，目录链接也不可用作中转。"""
    root = Path(tx).absolute()
    directory = os.open(root.anchor, DIRECTORY)
    try:
        for part in (*root.parts[1:], *parts):
            child = os.open(part, DIRECTORY, dir_fd=directory)
            os.close(directory)
            directory = child
        yield directory
    finally:
        os.close(directory)


@contextmanager
def transaction_stream(tx, name, *, optional=False):
    """事务文件唯一读取入口。打开前核类型和链接数，读取前再核同一文件。"""
    if not safe(name):
        raise ValueError('非法事务文件名')
    parts = Path(name).parts
    with transaction_directory(tx, parts[:-1]) as directory:
        try:
            prior = os.stat(parts[-1], dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            if optional:
                yield None
                return
            raise
        if not stat.S_ISREG(prior.st_mode) or prior.st_nlink != 1:
            raise ValueError('异常事务文件：' + name)
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, 'rb') as stream:
            current = os.fstat(fd)
            if not os.path.samestat(prior, current) or current.st_nlink != 1 or not stat.S_ISREG(current.st_mode):
                raise ValueError('事务文件已替换')
            yield stream


def transaction_bytes(tx, name, *, optional=False):
    with transaction_stream(tx, name, optional=optional) as stream:
        return None if stream is None else stream.read()


def transaction_plan(tx):
    doc = json.loads(transaction_bytes(tx, 'plan.json'))
    if not isinstance(doc, dict) or not isinstance(doc.get('plan'), dict):
        raise ValueError('事务计划损坏')
    return doc


def read(path):
    value = json.loads(path.read_bytes())
    if not isinstance(value, dict):
        raise ValueError('需要对象')
    return value


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()


def stamp(st):
    return st.st_dev, st.st_ino, st.st_mode, st.st_nlink, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def alias(name):
    return unicodedata.normalize('NFC', name).casefold()


def safe(name):
    return (isinstance(name, str) and bool(Path(name).parts) and name == Path(name).as_posix() and not Path(name).is_absolute()
            and '\\' not in name and '..' not in Path(name).parts and '\x00' not in name and ':' not in name)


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
HOST_FILES = {'.claude/settings.json', '.codex/config.toml', '.codex/hooks.json'}
PRIVATE = {'.ssh', '.gnupg', '.aws', '.azure', '.kube', '.docker', '.git', '.codex', '.claude',
           'node_modules', '.venv', 'venv', '__pycache__', '.netrc', '_netrc', '.pgpass', '.npmrc',
           '.pypirc', '.git-credentials', 'auth.json', 'credentials', '.mcp.json', 'mcp.json'}
BUNDLE_FILE = re.compile(r'(management/(?:evidence/[^/]+|expert-validations/[^/]+/[^/]+/[^/]+))/files/(.+)', re.S)
SECRETS = set('credential credentials secret secrets token tokens password passwords passwd apikey'.split())
LEDGERS = ('tasks', 'single', 'affairs', 'coordination')
SIDECARS = ('-wal', '-shm', '-journal')
UNKNOWN = object()


def private(part):
    name = part.lower()
    return (name in PRIVATE or name.startswith('.env') or re.fullmatch(r'id_[^.]+(?:\.pub)?', name)
            or name.endswith(('.pem', '.key', '.p12', '.pfx', '.jks', '.keystore', '.kdbx'))
            or SECRETS.intersection(re.split('[._-]', name)))


def parents(name):
    return [name, *(p.as_posix() for p in Path(name).parents if p.parts)]


class Project:
    """All source operations are relative to pinned directory descriptors."""
    def __init__(self, target, root, package, report, inst, old, answers=None):
        self.root, self.report, self.info = root, report, report['read_only']
        self.meta, self.unreadable, self.copied = {}, self.info['skip_reasons'], set()
        self.store = load(package / TOOLS / 'ledger_store.py')
        self.dbs = {self.store.KINDS[k][0] for k in LEDGERS}
        self.allowed = {p + ext for p in self.dbs for ext in ('', *SIDECARS)} | {
            RECEIPT, ACCESS, WRITES, ARCHIVE_INDEX, 'management/project-identity.json', 'management/output-roots.json', 'management/instance-config.json'}
        self.manifest = self.shipped = read(package / 'MANIFEST.json')
        self.answers = answers or {}
        self.target = target
        self.fd = os.open(target, DIRECTORY)
        self.anchor = stamp(os.fstat(self.fd))
        self.names = {}
        self.jobs = {}
        self.original_receipt = None
        self.complete = True
        self.merges = {}
        self.full = report.get('full_snapshot', False)
        self.inst, self.old = inst, old

    def choose(self, installed):
        """逐个选专家：目标只留要装的，返回现装的专家。旧回执没有这一项，就是五个全装。"""
        inst = self.inst
        imports = inst.own_experts(self.target)
        try:
            before = inst.installed_experts(self.receipt, imports)
        except INVALID as error:
            self.report['refusals'].append(str(error))
            before = inst.installed_experts(dict(package=installed), imports)
        rows = inst.choose_experts(self.answers, before, self.shipped, imports)
        current, chosen = inst.chosen_experts(before) if before else set(inst.OPTIONS), inst.chosen_experts(rows)
        self.manifest = dict(self.shipped, files=inst.selected_files(self.shipped['files'], chosen))
        self.report['builtin_experts'] = dict(rows=rows, added=sorted(chosen - current), dropped=sorted(current - chosen),
                                              edited=[], unfinished=None)
        if installed == self.shipped['package'] and chosen != current:
            self.report['refusals'].append('已经是这一版。补装或去掉专家请用同一个包的 install.py，带同样的 --with 或 --without。')
        return current

    def skip(self, name, reason):
        self.unreadable[name] = reason

    def scan(self, fd, name, recurse=False):
        leaf = Path(name).name
        try:
            st = os.stat(leaf, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            return
        if not safe(name):
            raise ValueError('异常路径')
        if name in self.meta and stamp(st) != stamp(self.meta[name]):
            raise OSError('快照期间路径变化')
        if self.names.setdefault(alias(name), name) != name:
            self.report["refusals"].append('重名路径：' + name)
        self.meta[name] = st
        if leaf == '.git':
            self.report['repositories'].append(str(Path(name).parent))
        if stat.S_ISLNK(st.st_mode):
            self.skip(name, 'link')
        elif stat.S_ISDIR(st.st_mode):
            if self.denied(name) and not BUNDLE_FILE.match(name):
                self.skip(name, 'private')
            elif recurse or name in self.dirs:
                child = os.open(leaf, DIRECTORY, dir_fd=fd)
                try:
                    if not os.path.samestat(os.fstat(child), st):
                        raise OSError('目录已替换')
                    for item in sorted(os.listdir(child)):
                        sub = name + '/' + item
                        self.scan(child, sub, recurse or sub in self.skills)
                finally:
                    os.close(child)
        elif not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            self.skip(name, 'hardlink_or_special')

    def denied(self, name):
        if alias(name).startswith(alias(self.store.CREDENTIALS)):
            return True
        if name in self.trusted:
            return False
        if re.fullmatch(r'\.claude/settings[^/]*\.json|\.codex/(config\.toml|hooks\.json)', name, re.I):
            return True
        skill = name.startswith(self.prefixes) or (not self.file(name) and (
            name in self.hosts or name in self.dirs or name in self.skills))
        return any(private(Path(p).name) and not (skill and p in self.hosts and p.lower() in {'.claude', '.codex'})
                   for p in parents(name))

    def allowed_content(self, p):
        if p.startswith(('management/review-sources/', 'management/instances/')):
            return True
        if p in ('management/people.json', 'management/model-fit.json', 'management/expert-professions.json'):
            return True
        if p.startswith('management/'):
            return (p in self.allowed or re.fullmatch(r'management/upgrade/[a-f0-9]{32}/released[.]json', p)
                    or re.fullmatch(r'management/(project-chain|stage-receipts|review-bindings)/[^/]+\.json', p)
                    or re.match(r'management/(evidence/[a-fA-F0-9]{64}|expert-validations)/', p))
        if p.startswith('experts/'):
            return True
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
                if not os.path.samestat(self.meta[p], os.fstat(child)):
                    os.close(child)
                    raise OSError('上级目录已替换')
                os.close(fd)
                fd = child
            yield fd
        finally:
            os.close(fd)

    def fetch(self, name, reference=False):
        if not safe(name) or name in self.copied:
            return
        with self.parent(name) as fd:
            if fd is None:
                return
            if name not in self.meta:
                self.scan(fd, name)
            if not self.file(name) or self.unreadable.get(name) in ('link', 'hardlink_or_special'):
                return
            if self.denied(name) or (not self.full and not reference and not self.allowed_content(name)):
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
        # Earlier installs only retained the last host. Read each managed link independently.
        for name in sorted(os.listdir(self.fd)):
            if not name.lower().endswith('.md'):
                continue
            self.fetch(name)
            if name not in self.copied:
                continue
            text = (self.root / name).read_text(errors='replace')
            if self.inst.BEGIN not in text:
                continue
            if name not in self.entries:
                self.entries.append(name)
            block = text.partition(self.inst.BEGIN)[2].partition(self.inst.END)[0]
            links = set(re.findall(r'\(([^()/]+/[^()/]+)/matrix-[^/]+/SKILL[.]md\)', block))
            if len(links) != 1 or not safe(next(iter(links))):
                self.report['unverifiable'].append(name + ' 无法确定技能目录。')
                continue
            self.report['entry_map'][name] = links.pop()
        self.dirs = sorted(set(self.dirs) | set(self.report['entry_map'].values()))
        self.hosts = {d.split('/')[0] for d in self.dirs}
        installed = self.receipt.get('package', '')
        current = self.choose(installed)
        self.new = self.mapped(self.manifest['files'])
        number = installed.partition('/')[2]
        source = Path(__file__).resolve().parents[1] / 'upgrade/releases' / (('0.38' if number == '0.39' else number) + '.json')
        self.release = {}
        if re.fullmatch(r'matrix-ai/0[.]\d+([.]\d+)?', installed) and source.is_file():
            inventory = 'matrix/orchestration/upgrade/releases/' + source.name
            if source == self.inst.ROOT / inventory and (
                    source.is_symlink() or sha(source) != self.manifest['files'].get(inventory)):
                self.report['refusals'].append('随包发行清单摘要异常。')
            else:
                self.release = read(source)
        if installed == self.manifest['package'] and (self.receipt.get('upgrade') or not source.is_file()):
            self.release = dict(self.shipped, manifest_sha256=sha(self.inst.ROOT / 'MANIFEST.json'))
        self.fetch(WRITES)
        if self.release and WRITES in self.copied:
            try:
                guard = load(self.inst.ROOT / TOOLS / 'write_guard.py')
                recovered = self.inst.recover_skill_dirs(self.root, guard, self.release)
                self.dirs = sorted(set(self.dirs) | {d for d in recovered if safe(d) and len(Path(d).parts) == 2})
                self.hosts = {d.split('/')[0] for d in self.dirs}
                self.new = self.mapped(self.manifest['files'])
            except INVALID + (OSError,):
                self.report['unverifiable'].append('无法从安装留底还原技能目录。')
        self.release_files = self.inst.selected_files(self.release.get('files', {}), current)
        self.previous = self.mapped(self.release_files)
        if self.old:
            try:
                manifest = self.old / 'MANIFEST.json'
                if manifest.is_symlink() or manifest.stat().st_nlink != 1 or not self.release or sha(manifest) != self.release['manifest_sha256']:
                    raise ValueError()
                for entry in self.old.rglob('*'):
                    if entry.is_symlink() or (entry.suffix.lower() in ('.py', '.pyc', '.so', '.pth', '.pyd')
                            and entry.relative_to(self.old).as_posix() not in self.release['files']):
                        raise ValueError()
                for rel, expected in self.release['files'].items():
                    path = self.inst.safe(self.old, rel)
                    st = path.lstat()
                    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or sha(path) != expected:
                        raise ValueError()
            except INVALID + (OSError,):
                self.report['refusals'].append('原包与发行清单不符，请提供 ' + installed)
                self.old = None
        self.trusted = self.new.keys() | self.previous.keys()
        self.managed = self.trusted | {r['path'] for r in self.receipt.get('written', []) +
                       (rows if isinstance(rows, list) else []) if isinstance(r, dict) and safe(r.get('path'))}
        self.skills = {'/'.join(p.split('/')[:3]) for p in self.managed if p.startswith(tuple(d+'/' for d in self.dirs))}
        self.prefixes = tuple(s + '/' for s in self.skills)
        trees = {'matrix', 'management', 'experts'}
        for name in sorted(os.listdir(self.fd)):
            if name not in self.hosts and name not in trees:
                self.scan(self.fd, name, True)
        for directory in self.dirs:
            with self.parent(directory) as fd:
                if fd is not None:
                    self.scan(fd, directory, True)
        fixed = trees | set(self.entries) | set(self.inst.LEGACY_FILES) | set(self.dirs)
        fixed |= HOST_FILES
        self.scope = fixed | self.managed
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
        self.report['repositories'] = sorted(set(self.report['repositories']))
        for p in sorted(self.meta):
            if any(p.startswith(d + '/matrix-') for d in self.dirs):
                if self.file(p) and p.endswith(('.py', '.pyc', '.so', '.pth')) and p not in self.trusted:
                    self.report['refusals'].append(p + ' 手换或额外可加载代码。')
            if self.file(p) and (self.full or not BUNDLE_FILE.match(p)):
                self.fetch(p)

    def link_policy(self):
        kept, errors, hardlinks = [], [], []
        found = {p: (reason, self.meta[p].st_mode) for p, reason in self.unreadable.items()}
        for p in HOST_FILES - found.keys():
            # 宿主目录按私密不扫，但升级要写这几个文件，类型得先看。上级是链接的已在上级那一条报。
            with suppress(FileNotFoundError, NotADirectoryError):
                if not stat.S_ISLNK(os.stat(p.split('/')[0], dir_fd=self.fd, follow_symlinks=False).st_mode):
                    st = os.stat(p, dir_fd=self.fd, follow_symlinks=False)
                    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                        found[p] = ('host', st.st_mode)
        for p, (reason, mode) in sorted(found.items()):
            # 凭据类的文件本来就不读不动，是管道或硬链接也不碍事；宿主配置要写，不在此列。
            if reason == 'private' or self.denied(p) and not stat.S_ISLNK(mode) and p not in HOST_FILES:
                continue
            if not (stat.S_ISLNK(mode) or stat.S_ISREG(mode)):
                if stat.S_ISFIFO(mode):
                    errors.append(p + ' 是管道，先停用或移到项目外，再重新预检。')
                elif stat.S_ISSOCK(mode):
                    errors.append(p + ' 是套接字，先关掉用它的程序或移到项目外，再重新预检。')
                else:
                    errors.append(p + ' 是设备或其他特殊文件，请移到项目外再重新预检。')
            elif (p.startswith(('matrix/', 'management/', 'experts/', *self.prefixes))
                  or any(p.startswith(d + '/matrix-') for d in self.dirs)
                  or any(q == p or q.startswith(p + '/') for q in self.scope)):
                if stat.S_ISLNK(mode):
                    errors.append(p + ' 是符号链接，请核实后换成实际文件或目录。')
                else:
                    hardlinks.append(p + ' 是硬链接，请换成独立文件。')
            else:
                kept.append(p)
        return kept, errors, hardlinks

    def validate(self):
        if stamp(self.target.lstat()) != self.anchor:
            raise OSError('项目已变化，重新预检')
        for p, before in list(self.meta.items()):
            with self.parent(p) as fd:
                if fd is None or stamp(os.stat(Path(p).name, dir_fd=fd, follow_symlinks=False)) != stamp(before):
                    raise OSError('快照已失效：' + p)

    def finish(self):
        self.info.update(copied_paths=len(self.copied), skipped=sorted(self.unreadable), unreadable=len(self.unreadable))
        for p, reason in sorted(self.unreadable.items()):
            if reason == 'private' and not self.denied(p) and (
                    p in self.managed or p in self.entries or p in self.allowed
                    or p.startswith(('matrix/', *self.prefixes)) or any(q.startswith(p + '/') for q in self.managed)):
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
    result.update(preserve=[], conflicts=[], entries=project.entries, entry_policy='只替换受管块，保留块外文字。')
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
    dropped = report['builtin_experts']
    gone = project.previous.keys() - project.mapped(
        inst.selected_files(project.release_files, set(inst.OPTIONS) - set(dropped['dropped']))).keys()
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
    if receipt.get('upgrade') and receipt.get('package') == report['candidate']:
        saved = receipt['upgrade']
        if (not isinstance(saved, dict) or saved.get('target') != report['candidate']
                or not re.fullmatch('[0-9a-f]{64}', str(saved.get('restrictions')))
                or not inventory):
            refuse.append('同版复验缺升级记录、限制摘要或受管清单。')
        elif set(inventory) != set(previous):
            refuse.append('同版受管文件集合不一致。')
        else:
            for path, checksum in inventory.items():
                if path not in project.copied or sha(project.root / path) != checksum:
                    refuse.append('同版受管实值不符：' + path)
    if receipt and not project.release:
        refuse.append('无可信发行清单，请核实安装来源。')
    if receipt and not project.entries:
        unknown.append('缺少安装入口。')
    if set(project.dirs) != set(report['entry_map'].values()) or set(project.entries) != set(report['entry_map']):
        unknown.append('入口与已装技能目录不一致。')
    missing = sorted(previous.keys() - present)
    if missing:
        project.complete = False
        result['missing'] = missing
        refuse.append(f'安装缺件 {len(missing)} 份，请恢复 {missing[0]} 等原件。')
    if receipt.get('package') == 'matrix-ai/0.39':
        if missing or any(project.blocked(p) or sha(project.root / p) != h for p, h in previous.items()):
            refuse.append('无法按 0.38 发行件确认来源。')
        else:
            report['installed'] = project.release['package']
    if present and not receipt and not project.blocked(RECEIPT):
        refuse.append('有受管文件却没有有效安装回执，请核实安装是否完成。')
    for p in sorted(new.keys() | previous.keys() | present):
        if project.blocked(p):
            continue
        if p in project.meta and not project.file(p):
            refuse.append(f'{p} 类型异常，请恢复普通文件。')
            continue
        actual = sha(project.root / p) if p in present else None
        before = previous.get(p)
        if actual and before is None:
            if p in new:
                result['conflicts'].append(p)
                refuse.append(p + ' 目标新增路径已占用，不能认领或混入新版。')
            elif p.endswith(('.py', '.pyc', '.so', '.pyd', '.pth')):
                refuse.append(p + ' 手换或额外可加载代码。')
            elif p.endswith('/profession.json'):
                refuse.append(p + ' 是自建专业，请先核实迁移办法。')
            else:
                result['preserve'].append(p)
        elif not before:
            result['add'].append(p)
        elif not actual:
            continue
        elif p in gone:
            result['remove'].append(p)
            if actual != before:
                dropped['edited'].append(p)
        elif actual != before:
            if actual == new.get(p):
                refuse.append(p + ' 混入新版，请恢复同一版文件。')
            elif not p.endswith(('.md', '.txt')):
                refuse.append(p + ' 手换工具、登记或约定文件，不能手合。')
            elif p in inst.CRITICAL_COMMON:
                result['custom_common'].append(p)
            elif new.get(p) == before:
                result['preserve'].append(p)
            else:
                result['custom_both'].append(p)
        elif p not in new:
            result['remove'].append(p)
            if p.endswith('/profession.json'):
                refuse.append(p + ' 原专业移出，不能升级。')
        else:
            result['same' if actual == new[p] else 'replace'].append(p)
    if (result['custom_common'] or result['custom_both']) and not old:
        unknown.append('手合需要可信原包 ' + str(report['installed']))
    return result


def collisions(project, report):
    added = project.new.keys() - project.previous.keys()
    ids = {'retrospective'} | {p.split('/')[2] for p in added if p.endswith('/profession.json')}
    aliases = {alias(q): q for q in added}
    # 发行清单列文件而不列目录。升级后验证时，随包专业与技能的根目录也属于已安装内容。
    owned = {alias(p) for p in project.previous}
    owned.update(alias(str(Path(p).parent)) for p in project.previous
                 if p.endswith(('/profession.json', '/SKILL.md')))
    # 回退只还原文件，可能留下新专业及技能的空目录树。只认候选的原路径，
    # 别名、额外目录、任一文件、链接或不可读项仍须拒绝。
    directories = {str(parent) for name in added for parent in Path(name).parents}
    def vacant(name):
        return name in directories and all(
            path in directories and stat.S_ISDIR(st.st_mode) and path not in project.unreadable
            for path, st in project.meta.items() if path == name or path.startswith(name + '/'))
    def reserved(name):
        return any(name in (k, 'matrix-' + k) or name.startswith('matrix-' + k + '-') for k in ids)
    for p in sorted(project.meta):
        parts = p.split('/')
        if alias(p) in owned:
            continue
        if ((len(parts) == 3 and (p.startswith('matrix/professions/') or '/'.join(parts[:2]) in project.dirs)
             and reserved(alias(parts[2])) and not vacant(p)) or aliases.get(alias(p), p) != p):
            project.scope.add(p)
            report['refusals'].append(p + ' 同名自建专业或技能。')
        if p.endswith('/profession.json') and p in project.copied:
            try:
                reg = read(project.root / p)
                if any(reserved(alias(k)) for k in [reg['id'], *reg.get('aliases', []), *reg.get('skills', [])]):
                    report['refusals'].append(p + ' 登记名或别名冲突。')
            except INVALID:
                report['refusals'].append(p + ' 登记损坏。')



def entries(project, report):
    inst = project.inst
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
    if any(v != {report['installed']} for v in versions.values()):
        for p, found in versions.items():
            if found != {report['installed']} and not (report['installed'] == 'matrix-ai/0.39' and found == {'matrix-ai/0.38'}):
                report['refusals'].append(f'{p} 入口混入新版，请恢复一致版本。')
    return bool(versions)


def add_output(report, name, kind, key, ref=None):
    path = ref['path'] if isinstance(ref, dict) and ref.get('path') else f'{kind}/{key}'
    tag = (kind, digest(name), path, ref['sha256']) if isinstance(ref, dict) and ref.get('sha256') else (kind, key)
    if tag not in report['_outputs']:
        report['_outputs'].add(tag)
        report['confirmed_outputs'].append(dict(name=name, path=path, checks=['无法核实'] * 4))


def chain(project, package, report):
    root, unknown, refuse = project.root, report['unverifiable'], report['refusals']
    evidence = review_evidence()
    identity = evidence.IDENTITY_PATH
    paths, receipts, bindings = ([p for p in project.meta if re.fullmatch(f'management/{d}/[^/]+[.]json', p)]
                                 for d in ('project-chain', 'stage-receipts', 'review-bindings'))
    if report['installed'] == 'matrix-ai/0.38':
        if not (project.complete and project.release and not paths and identity not in project.meta
                and all(p in project.copied and sha(root / p) == h for p, h in project.previous.items())):
            refuse.append('无法核实无身份旧版，或混入新链。')
            return
        if receipts or bindings:
            report['reasons'].append('0.38 回执与绑定需要封存。')
        return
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
        report['project_id'] = evidence.project_identity(root)['project_id']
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
                project.scope.add(blocked)
                if project.unreadable[blocked] == 'link':
                    refuse.append(f'登记引用经过符号链接 {blocked}。')
                skipped.add(name)
            else:
                evidence.verify_ref(root, ref)
        report['chain_head'] = previous if isinstance(previous, str) else None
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
                 and not (v.get('upgrade_only') is True and v.get('operations') == ['tasks.command']
                          and v.get('task_ops') == ['human_attention', 'human_review'])
                 for v in config.get('principals', {}).values()):
            note = '配置里 enabled 为假，但正式鉴权不看这个键。' if config.get('enabled') is False else ''
            report['refusals'].append('外部平台接管运行，请把主体停用或删除平台配置后再预检。' + note)
    except INVALID + (OSError,):
        report['refusals'].append('平台配置无法核实，请先确认平台已停用。')


def normalized(rows, legacy=False):
    result = []
    for kind, name, table, sql in rows:
        if legacy and (kind == 'trigger' or table == 'write_grants'):
            continue
        # Keep literal contents and every operator, constraint and index.
        tokens = re.findall(r"""'(?:''|[^'])*'|"(?:""|[^"])*"|\w+|[^\s]""", sql or '')
        result.append((kind, name, table, tuple(t if t.startswith(("'", '"')) else t.lower() for t in tokens)))
    return result


def fingerprint(db, supplement_rows=(), incident_baseline=None):
    # Keep TEXT lossless even for malformed UTF-8. sqlite3 delivers BLOB as
    # bytes independently of text_factory. Lengths delimit adjacent cells.
    if incident_baseline is not None:
        # 只扣除与计划逐字节相等的基线。重升时另核原始行指纹。
        payload = json.dumps(incident_baseline, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
        row = db.execute("SELECT rowid FROM pm_records WHERE kind='incident_baseline' AND id='0.44' AND data=?",
                         (payload,)).fetchone()
        if row:
            supplement_rows = {*supplement_rows, row[0]}
    original = db.text_factory
    result = {}
    try:
        db.text_factory = lambda raw: ('T', raw)
        for (_, name), in db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"):
            name = name.decode()
            if not re.fullmatch('[a-zA-Z_0-9]+', name):
                raise ValueError('未知表名')
            h = hashlib.sha256()
            count = 0
            for row in db.execute(f'SELECT rowid,* FROM "{name}" ORDER BY rowid'):
                if name == 'pm_records' and row[0] in supplement_rows:
                    continue
                h.update(struct.pack('>I', len(row)))
                for value in row:
                    if isinstance(value, tuple):
                        raw = b'T' + value[1]
                    elif isinstance(value, bytes):
                        raw = b'B' + value
                    elif isinstance(value, int):
                        raw = b'I' + struct.pack('>q', value)
                    elif isinstance(value, float):
                        raw = b'R' + struct.pack('>d', value)
                    elif value is None:
                        raw = b'N'
                    else:
                        raise ValueError('未知存储类型')
                    h.update(struct.pack('>Q', len(raw)))
                    h.update(raw)
                count += 1
            result[name] = dict(count=count, sha256=h.hexdigest())
    finally:
        db.text_factory = original
    return result


def ledger_shape(project, db, kind, rel, expected, guard, known):
    report = project.report
    actual = schema(db)
    seal = guard.schema_digest(guard.schema_rows(db))
    saved = known.get(rel)
    legacy = report['installed'] in LEGACY
    if db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
        raise ValueError('台账完整性检查失败')
    if not legacy and saved and saved == seal and normalized(actual) == normalized(expected):
        state = 'protected'
    elif legacy and kind == 'coordination' and saved == seal and normalized(actual) == normalized(expected):
        state = 'damaged'
        report['refusals'].append('旧版项目的协同库已受保护，无法重复迁移。请先备份当前项目，在独立目录恢复补保护前的完整项目备份，'
                                  '用原版协同工具确认话题表已建立，再运行升级预检。切换前请核对并补录新增协同记录。')
    elif not saved and legacy and kind in ('tasks', 'coordination') and normalized(actual) == normalized(expected, True):
        state = 'migrate'
        report['reasons'].append(kind + ' 原结构已知，需要补保护。')
    else:
        state = 'damaged'
        report['refusals'].append(kind + ' 结构、触发器或留底异常。')
    report['ledgers'][kind] = dict(state=state, schema=seal, rows=fingerprint(db), path=rel)


def compare_replies(project, rows):
    report = project.report
    consumed = set()
    linked = set()
    for key, record in rows['replies'].items():
        linked.add(record.get('grant'))
        grant = rows['write_grants'].get(record.get('grant'), {})
        decision = rows['decisions'].get(grant.get('decision'), {})
        receipt = rows['receipts'].get(grant.get('run_id'), {})
        if decision:
            consumed.add(grant['decision'])
        protected = report['ledgers'].get('single', {}).get('state') == 'protected'
        job(project, 'reply', key, dict(record=record, grant=grant, decision=decision, protected=protected,
            receipt=receipt, person=decision.get('person'), scope=decision.get('scope')), use='single_write')
    for gid in sorted(rows['write_grants'].keys() - linked):
        report['unverifiable'].append('写授权缺答复键：' + gid)
    for key in sorted(rows['decisions'].keys() - consumed):
        report['replies']['unsealed'].append(key)
        job(project, 'reply', key, rows['decisions'][key])


def references(data):
    if isinstance(data, list):
        for child in data:
            yield from references(child)
    if isinstance(data, dict):
        if safe(data.get('path')) and isinstance(data.get('sha256'), str):
            yield dict(path=data['path'], sha256=data['sha256'])
        for child in data.values():
            yield from references(child)


def job(project, source, key, data, ref=None, use=None):
    report = project.report
    evidence = review_evidence()
    if ref is not None:
        if isinstance(ref, dict) and isinstance(ref.get('path'), str) and 'sha256' in ref:
            ref = evidence.upgrade_reference(ref)
        if (not isinstance(ref, dict) or not safe(ref.get('path'))
                or not re.fullmatch('[a-f0-9]{64}', str(ref.get('sha256', '')))):
            report['unverifiable'].append(key + ' 的引用缺路径或摘要。')
            ref = None
    token, meta = evidence.upgrade_decision(report.get('project_id') or report['target'], source, key, data, ref, use)
    if token in project.jobs:
        project.jobs[token]['origins'].append(key)
        return
    project.jobs[token] = dict(source=source, key=key, data=data, ref=ref, identity=meta, origins=[key])
    for r in references(data):
        project.fetch(r['path'], reference=True)


def follow_inputs(project):
    # Resolve only explicit paths and project-relative string references. Do not
    # sweep arbitrary user file contents into a replay tree.
    visited = set()
    def visit(value):
        if isinstance(value, dict):
            for k, v in value.items():
                visit(k)
                visit(v)
        elif isinstance(value, list):
            for child in value:
                visit(child)
        elif (isinstance(value, str) and value in project.meta and value not in visited
              and project.file(value) and safe(value) and not project.denied(value)):
            visited.add(value)
            project.fetch(value, reference=True)
            if value in project.copied and value.endswith('.json'):
                try:
                    visit(json.loads((project.root / value).read_bytes()))
                except ValueError:
                    pass
    for item in project.jobs.values():
        visit(item['data'])
    for name in sorted(project.copied):
        if name.endswith('/manifest.json') and name.startswith('management/evidence/'):
            visit(name)


def candidates(project):
    root, report = project.root, project.report
    bindings = {}
    seen = {}
    for name in sorted(project.copied):
        try:
            if name.startswith('management/stage-receipts/') and name.endswith('.json'):
                row = read(root / name)
                job(project, 'stage', name, row, row['bundle'])
            elif name.startswith('management/review-bindings/') and name.endswith('.json'):
                bindings[name] = read(root / name)
            elif re.fullmatch('management/evidence/[^/]+/manifest[.]json', name):
                manifest = read(root / name)
                context = manifest['context']
                ref = dict(path=name, sha256=sha(root / name))
                job(project, 'bundle', name, context, ref)
                for member in manifest['files']:
                    if safe(member['logical_path']):
                        project.fetch(str(Path(name).parent / 'files' / member['logical_path']))
                if 'response' in context:
                    job(project, 'human', name, context, ref)
                    response = context['response']
                    identity = review_evidence().response_identity(root, response)
                    bound = review_evidence().response_registrations(root, identity)[0]
                    seen[bound] = ref
                    job(project, 'binding', bound, context, ref)
                if context.get('state_path'):
                    job(project, 'stage', name, context, ref, 'stage_check')
                    path = root / Path(name).parent / 'files' / str(context['state_path'])
                    state = read(path) if safe(context['state_path']) and path.is_file() else {}
                    for field, source in (('intake_basis', 'intake'), ('delivery_records', 'delivery'),
                                          ('tone_contract', 'tone'), ('delivery_display', 'display')):
                        if state.get(field):
                            job(project, source, name, context, ref, source)
                    if state.get('current') in ('E-4.1', 'Q-4'):
                        job(project, 'release', name, context, ref, 'release')
        except INVALID + (OSError,):
            report['unverifiable'].append(name + ' 候选记录损坏。')
    for name, binding in bindings.items():
        if name not in seen:
            report['replies']['unsealed'].append(name)
            job(project, 'binding', name, binding)
    for name in sorted(project.meta):
        if name.startswith(('product/', 'design/', 'shared/', 'exchange/')) and project.file(name) and name not in project.copied:
            report['pending_intake'].append(name)
    follow_inputs(project)
    for row in report['confirmed_outputs']:
        if not any(row['path'] in (j['key'], (j['ref'] or {}).get('path'), j['source'] + '/' + j['key'])
                   for j in project.jobs.values()):
            job(project, 'candidate', row['path'], row)


def classify(report, jobs, results):
    counts = {s: dict(total=0, **dict.fromkeys(CELLS, 0)) for s in SOURCES}
    report['denominators'] = counts
    report['comparisons'] = rows = []
    report['impact'] = impact = dict(supplement=[], reconfirm=[], rectify=[], unknown=[], affected_tasks=[])
    for key, item in jobs.items():
        judgments = [side.get(key, dict(result=None, reason='未能重放')) for side in results]
        old, new = (j['result'] for j in judgments)
        cell = 'unknown' if None in (old, new) else CELLS[(not old)*2 + (not new)]
        group = counts[item['source']]
        group[cell] += 1
        group['total'] += 1
        rows.append(dict(id=key, source=item['source'], identity=item['identity'], origins=item['origins'],
                         old=judgments[0], new=judgments[1], cell=cell, usable=cell == 'pass_pass'))
        if cell != 'pass_pass':
            impact[dict(pass_fail='supplement', fail_pass='reconfirm', fail_fail='rectify', unknown='unknown')[cell]].append(key)
        for row in report['confirmed_outputs']:
            if row['path'] in (item['source'] + '/' + item['key'], (item['ref'] or {}).get('path')):
                row['checks'] = [cell == c for c in CELLS[:4]] if cell != 'unknown' else ['无法核实']*4
        purpose = item['identity'].get('purpose')
        if purpose == 'single_write' and cell == 'pass_pass':
            report['replies']['consumed'].append(item['key'])
        if purpose == 'human_attention':
            data = item['data']
            rows[-1].update(request=item['key'], response=data.get('response_identity'), consumers=data['consumers'])
            if cell != 'pass_pass' or report.get('installed') == 'matrix-ai/0.38':
                report['replies']['unsealed'].append(item['key'])
                rows[-1].update(usable=False, restriction='旧答复不得补签，须重新展示和答复')
                impact.setdefault('denied_replies', []).append(dict(request=item['key'],
                    response=data.get('response_identity'), display=data.get('display_bundle'),
                    bundle=data.get('response_bundle'), check=key))
                if key not in impact['reconfirm']:
                    impact['reconfirm'].append(key)
        if report.get('installed') == 'matrix-ai/0.38' and (
                item['source'] in ('stage', 'human', 'binding', 'bundle', 'tone', 'intake', 'delivery', 'display', 'release')
                or item['data'].get('stage_transition') or item['data'].get('human_review')):
            rows[-1].update(usable=False, restriction='登记封存后须重新展示和答复')
            if key in impact['supplement']:
                impact['supplement'].remove(key)
            if key not in impact['reconfirm']:
                impact['reconfirm'].append(key)
        if item['source'] == 'instance':
            for expert in report['experts']:
                if item['data'].get('expert', {}).get('id') == expert['id'] and item['data']['expert'].get('version') == expert['version']:
                    expert['dispatchable'] = new is True and expert['status'] == 'carry_over'
                    expert.setdefault('instances', []).append(dict(id=item['key'], old=old, new=new))
                    if new is not True and expert['status'] == 'carry_over':
                        expert['status'] = 'missing_record' if new is None else 'revalidate'
                        expert['note'] = judgments[1]['reason']
    for group in counts.values():
        if not group['total']:
            group['not_applicable'] = '现场未发现此类记录'
    if impact['unknown']:
        report['unverifiable'].append('有用途无法核实，隔离前不可执行。')
    tasks = {j['key']: j['data'] for j in jobs.values() if j['source'] == 'tasks'}
    restricted = {v['id'] for expert in report['experts'] if not expert.get('dispatchable')
                  for v in expert.get('instances', [])}
    paths = {t: {r['path'] for r in references(data)} for t, data in tasks.items()}

    def downstream(seeds):
        affected = set(seeds)
        while True:
            more = {t.get('parent') for k, t in tasks.items() if k in affected}
            more.update(k for k, t in tasks.items()
                        if affected.intersection(t.get('dependencies', []) + t.get('completion_requires', [])))
            if not (more - {None} - affected):
                return sorted(affected)
            affected.update(more - {None})

    # 不可派的专家、原本就未通过的用途不能因另一项补件完成而解禁。
    fixed = {t for t, data in tasks.items() if any(data.get(k) in restricted for k in ('owner', 'executor', 'checker'))}
    by_item = {}
    for row in rows:
        if row['usable']:
            continue
        key = row['id']
        item = jobs[key]
        # 双版均未完成只记整改。复工仍走准入，父项、依赖和发布实时核 effective_done。
        # 只排除任务本身的完成检查，不覆盖独立输入、阶段回执、专家或未知项。
        if (row['cell'] == 'fail_fail' and item['source'] in ('tasks', 'release', 'delivery')
                and item['data'] == tasks.get(item['key'])
                and item['data'].get('state') in ('planned', 'running', 'waiting_review', 'blocked')):
            continue
        path = row['identity']['object'].get('path')
        seeds = {t for t in tasks if path in paths[t]}
        if item['source'] in ('tasks', 'input', 'release', 'delivery') or item['key'] in tasks:
            seeds.add(item['key'])
        if item['data'].get('task_id') in tasks:
            seeds.add(item['data']['task_id'])
        if key in impact['unknown'] or key in impact['rectify']:
            fixed.update(seeds)
        else:
            by_item[key] = downstream(seeds)
    impact['fixed_tasks'] = downstream(fixed)
    impact['by_item'] = by_item
    impact['affected_tasks'] = sorted(set(impact['fixed_tasks']).union(*by_item.values()))
    impact['items'] = []
    replay = load(Path(__file__).with_name('upgrade_replay.py'))
    for row in rows:
        key = row['id']
        if key not in by_item:
            continue
        j, identity = jobs[key], row['identity']
        task = j['data'].get('task_id') or j['key']
        # 文件引用仍逐字节核验，任务对象则只固定对应用途的版本。
        obj = identity['object']
        version = {}
        if (task in tasks and j['source'] in ('tasks', 'input', 'delivery', 'release')
                and not j['data'].get('state_path')):
            expected = digest(replay.task_version(tasks[task], j['source']))
            version['task_version'] = expected
            if 'id' in obj:
                obj = dict(id=task, sha256=expected)
        impact['items'].append(dict(id=key, task=task, source=j['source'], key=j['key'],
            purpose=identity['purpose'], authority=identity.get('authority'),
            scope=identity.get('scope') or [task], scope_placeholder=not identity.get('scope'), object=obj,
            difference=dict(cell=row['cell'], old=row['old'], new=row['new'], reason=row.get('restriction')),
            stage=bool(j['data'].get('state_path')), affected=by_item[key],
            team='tasks' in report.get('ledgers', {}), **version,
            releases=[t for t in by_item[key] if tasks.get(t, {}).get('release') or
                      (tasks.get(t, {}).get('practice_stage') or {}).get('current') in ('E-4.1', 'Q-4')]))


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
    guard = load(package / TOOLS / 'write_guard.py')
    try:
        known = guard.protected_writes(root)
        if WRITES in project.copied:
            for line in (root / WRITES).read_bytes().splitlines():
                if not isinstance(json.loads(line)['file'], str):
                    raise ValueError()
    except INVALID + (OSError,):
        report['refusals'].append('留底损坏。')
        known = {}
    git = guard.git_control()
    if git.BOOK in known or git.BOOK in project.meta:
        project.fetch(git.BOOK, reference=True)
        try:
            if git.BOOK not in project.copied:
                raise ValueError()
            for key, item in git.book(guard, root).items():
                if item['status'] in git.PENDING:
                    flight.append(dict(git=key, state=item['status']))
        except INVALID + (OSError,):
            report['refusals'].append('Git 流水缺失、未登记或摘要不符。')
    upgrade = project.receipt.get('upgrade')
    if isinstance(upgrade, dict) and upgrade.get('archive'):
        if ARCHIVE_INDEX not in project.copied or sha(root / ARCHIVE_INDEX) != upgrade['archive']:
            report['refusals'].append('旧登记封存清单缺失或摘要不符。')
    try:
        raw = (root / RECEIPT).read_bytes() if RECEIPT in project.copied else None
        project.inst.verify_upgrade(root, guard, raw, project.receipt, report['installed'])
        # 先核现场原件。所有字节经固定的项目目录描述符读取，模拟前再核现场版本。
        if upgrade:
            evidence = review_evidence()
            evidence.maintenance_history(root, evidence.maintenance(root))
            project.validate()
            project.original_receipt = raw.decode('utf-8')
    except INVALID + (OSError,):
        report['refusals'].append('升级回执留底或限制摘要不符，请先恢复。')
    for rel in sorted(project.dbs):
        if rel not in project.copied and (rel in known or any(rel + ext in project.meta for ext in SIDECARS)):
            report['refusals'].append('缺失库：' + rel)
    # 凭据不进普通副本。用现场目录项与守卫留底核对，不能用 copied 判断。
    if any(alias(name) == alias(store.CREDENTIALS) for name in known) and not project.file(store.CREDENTIALS):
        report['credentials'] = '有留底却缺失'
        report['refusals'].append('凭据库有守卫留底却缺失，请先恢复原库。')
    work = {'tasks': {}, 'instance': {}}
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

    attentions, consumers, launches, stops = {}, [], {}, []

    def record(table, key, data, typ=None):
        if not isinstance(data, dict):
            raise ValueError()
        if table == 'tasks' or (table == 'pm_records' and typ != 'human_attention'):
            for ref in (data.get('confirmation_receipt'), (data.get('human_review') or {}).get('review_receipt')):
                if isinstance(ref, dict):
                    consumers.append((key, ref))
        if table == 'tasks':
            job(project, 'tasks', key, data)
            for name in data.get('inputs', []):
                if safe(name):
                    project.fetch(name, reference=True)
                ref = dict(path=name, sha256=sha(root / name)) if safe(name) and name in project.copied else None
                job(project, 'input', key, data, ref, 'input:' + str(name))
            for field in ('admitted_inputs', 'intake_review_id', 'completion_requires', 'stage_transition'):
                if data.get(field):
                    job(project, 'input', key, data, use=field)
            stage = (data.get('practice_stage') or {}).get('current')
            if stage in ('E-4.1', 'Q-4') or data.get('release'):
                job(project, 'release', key, data)
            if data.get('practice_receipt') or data.get('delivery_records'):
                job(project, 'delivery', key, data)
            review = data.get('human_review') or {}
            if review.get('review_receipt'):
                job(project, 'human', key, review, review['review_receipt'], 'task_review')
            elif review.get('quote'):
                report['replies']['unsealed'].append(key)
            state = data['state']
            work['tasks'][key] = data
            if state not in pm.STATES or state in pm.STATES - pm.TERMINAL - {'planned'}:
                flight.append(dict(task=key, state=state))
                if state not in pm.STATES:
                    unknown.append(f'任务 {key} 未知状态 {state}。')
            if (data.get('human_review') or {}).get('outcome') == 'approved':
                add_output(report, data.get('title') or key, table, key)
        elif table == 'pm_records':
            if typ == 'project_identity' and ('project_id' not in report or data.get('project_id') != report['project_id']):
                report['refusals'].append('任务库身份与项目身份不符。')
            if typ == 'project_pause' and key == 'project':
                report['paused'] = data.get('state') == 'paused'
            if typ == 'pm_pending_files':
                flight.append(dict(pending=key))
            if typ == 'human_attention' and data.get('kind') == 'confirmation' and (
                    data.get('seconds') is not None or any(k in data for k in (
                        'response_message', 'response_bundle', 'response_identity', 'response_ref', 'review_receipts'))):
                attentions[key] = data
            elif typ in ('p1_connection', 'direction_sample', 'input_admission', 'expert_validation', 'delivery', 'release'):
                job(project, typ, key, data, data.get('stage_receipt') or data.get('bundle') or data.get('confirmation_receipt'))
            elif data.get('confirmation_receipt'):
                job(project, 'human', key, data, data['confirmation_receipt'], typ)
            elif typ == 'attention' and data.get('quote'):
                report['replies']['unsealed'].append(key)
            if typ == 'instance':
                work['instance'][key] = data
                ref = data.get('expert')
                if ref and ref != {'id': 'builtin', 'version': 'installed'} and all(
                        safe(ref.get(k)) and '/' not in ref[k] for k in ('id', 'version')):
                    job(project, 'instance', key, data)
                    bindings.add((ref['id'], ref['version']))
            elif typ == 'runtime_owner' and key == 'project' and data['mode'] == 'external':
                report['refusals'].append('运行已交外部平台接管，请先协调停用平台。')
            elif typ == 'launch':
                launches[key] = data
                if data['state'] in pm.platform.ACTIVE:
                    flight.append(dict(launch=key, state=data['state']))
            if typ in ('change', 'native_stop'):
                stops.append(data)
            if typ == 'p1_connection':
                add_output(report, 'P-1 接入 ' + str(data.get('scope') or key), typ, key, data.get('stage_receipt'))
            elif typ == 'expert_validation':
                add_output(report, key, typ, key, data.get('bundle'))
            elif data.get('confirmation_receipt'):
                add_output(report, data.get('scope') or key, typ, key, data['confirmation_receipt'])
        elif table == 'receipts' and data.get('outcome') == 'received' and not data.get('closed_at'):
            flight.append(dict(receipt=key, ledger=kind))
        elif table == 'requests' and coord.leased(data):
            flight.append(dict(request=key, ledger=kind))
        elif table == 'write_grants' and data['revoked'] is False and not data.get('consumed'):
            flight.append(dict(grant=key, ledger=kind))

    queries = dict(tasks='id,data', pm_records='id,data,kind', requests='id,body', write_grants='id,data',
                   permissions='id,data,remaining', replies='id,data', decisions='id,data', receipts='id,data')
    for kind in LEDGERS:
        rel = store.KINDS[kind][0]
        if rel not in project.copied:
            continue
        try:
            with closing(sqlite3.connect((root / rel).as_uri() + '?mode=ro', uri=True)) as db:
                db.execute('PRAGMA trusted_schema=OFF')
                actual = schema(db)
                single = {k: {} for k in ('replies', 'decisions', 'write_grants', 'receipts')}
                try:
                    ledger_shape(project, db, kind, rel, expected(kind, rel), guard, known)
                    if kind == 'tasks' and version(report['installed'] or '') < (0, 44, 0) <= version(report['candidate']):
                        ledger = report['ledgers'][kind]
                        saved = db.execute("SELECT data FROM pm_records WHERE kind='incident_baseline' AND id='0.44'").fetchone()
                        if saved:
                            # 回退保留的基线仍是同一份计划内容。额外绑定含基线的原始指纹，防止缺行。
                            baseline = json.loads(saved[0])
                            if not isinstance(baseline, dict) or baseline.get('id') != '0.44' or saved[0] != pm.canon(baseline):
                                raise ValueError('已有事故基线异常')
                            report['retained_incident_rows'] = ledger['rows']['pm_records']
                            ledger['rows'] = fingerprint(db, incident_baseline=baseline)
                        else:
                            for name in (guard.LOG, guard.STOP):
                                project.fetch(name, reference=True)
                            db.row_factory = sqlite3.Row
                            try:
                                rows = pm.views.event_rows(pm.integrity._ledger.as_session(db))
                            finally:
                                db.row_factory = None
                            baseline = pm.projects.incident_baseline(pm, root, guard, rows[-1]['seq'] if rows else 0, rows)
                        ledger['incident_baseline'] = baseline
                except INVALID + (sqlite3.Error, OSError, RuntimeError):
                    report['refusals'].append(f'{kind} 库结构无法比对。')
                tables = {name for typ, name, _, sql in actual if typ == 'table' and sql.startswith('CREATE TABLE')}
                # 只给 TEXT 加标记，逐行解码，避免 BLOB 同字节冒充文本键。
                db.text_factory = lambda raw: (raw,)
                for table, columns in queries.items():
                    if table not in tables:
                        continue
                    types = tuple(int if name == 'remaining' else str for name in columns.split(','))
                    bad = 0
                    try:
                        for row in db.execute(f'SELECT {columns} FROM {table}'):
                            try:
                                row = tuple(v[0].decode('utf-8') if isinstance(v, tuple) else v for v in row)
                                if not all(isinstance(v, t) for v, t in zip(row, types)):
                                    if kind == 'single' and table == 'replies':
                                        job(project, 'reply', '异常答复键-' + digest(repr(row[0])),
                                            dict(record={}, grant={}, decision={}, receipt={}), use='single_write')
                                    raise ValueError('台账列类型错误')
                                if kind == 'single' and table in single:
                                    single[table][row[0]] = json.loads(row[1])
                                if table == 'permissions':
                                    if row[2] > 0:
                                        flight.append(dict(grant=row[0], ledger=kind))
                                else:
                                    record(table, row[0], json.loads(row[1]), *row[2:])
                            except INVALID:
                                bad += 1
                    except sqlite3.Error:
                        unknown.append(f'{kind}.{table} 表无法核实。')
                    if bad:
                        unknown.append(f'{kind}.{table} 有 {bad} 条记录无法解析。')
                if kind == 'single':
                    try:
                        compare_replies(project, single)
                    except INVALID:
                        unknown.append('单对话答复记录损坏。')
        except sqlite3.Error:
            unknown.append(f'{kind} 台账无法核实，请检查完整性和格式。')
    selection = report['builtin_experts']
    if set(selection['dropped']) - {project.inst.IMPORTER} and store.TASKS in project.copied:
        selection['unfinished'] = project.inst.expert_work(work['tasks'], work['instance'], selection['dropped'], pm.TERMINAL)
        if selection['unfinished']:
            report['refusals'].append(project.inst.UNFINISHED + project.inst.work_lines(selection['unfinished']))
    held = held_runs(launches, stops, flight, pm.platform.ACTIVE)
    if held:
        report['held_runs'] = held
    for key, data in attentions.items():
        try:
            receipts = data.get('review_receipts', [])
            if not isinstance(receipts, list):
                raise ValueError('确认回执列表损坏')
            refs = receipts.copy()
            uses = []
            for consumer, ref in consumers:
                if safe(ref.get('path')) and ref['path'] in project.copied:
                    binding = read(root / ref['path'])['context']
                    if binding.get('request_id') == key:
                        uses.append(consumer)
                        if ref not in refs:
                            refs.append(ref)
            # 消费者只补充未回填的引用。保留原列表中的重复项，整组回执共用一次请求判定。
            ref = refs[0] if len(refs) == 1 else None
            job(project, 'reply', key, dict(data, consumers=uses, review_receipts=refs), ref, 'human_attention')
        except INVALID + (OSError,):
            unknown.append('确认记录无法核实：' + key)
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
            candidate = read(package / 'matrix/professions' / profession / 'profession.json')
            row.update(practice.contract_compatibility(m, candidate))
            same = row['compatible']
            row.update(state=m.get('state'), dispatchable=False)
            if same and (key, version_id) not in bindings:
                job(project, 'instance', key + '/' + version_id,
                    dict(expert=dict(id=key, version=version_id), profession=profession, unbound=True))
            row['status'] = 'carry_over' if same else 'revalidate'
            if not same:
                row['note'] = '仅此包需重验，其他专业不受影响。'
        except INVALID + (OSError,):
            report['unverifiable'].append(f'{key}/{version_id} 缺专家或约定记录，请补齐。')


def draft_folders(project, package, report):
    # 新版新增的成果目录随升级补登，列在清单页，确认升级才写。
    report['draft_roots'], report['draft_roots_with_code'] = [], []
    if report['refusals'] or not project.release:
        return
    guard = load(package / TOOLS / 'write_guard.py')
    try:
        added, _ = guard.draft_roots_upgrade(project.root, project.root / 'matrix', package / 'matrix')
        for name in added:
            try:  # 问文件系统，不比名字：不分大小写的磁盘上 Content 就是 content
                mode = os.stat(name, dir_fd=project.fd, follow_symlinks=False).st_mode
            except FileNotFoundError:
                mode = None
            exists = mode is not None
            if exists and not stat.S_ISDIR(mode):
                raise ValueError(name + ' 已被同名文件或链接占用')
            code = guard.code_in(project.target / name) if exists else None
            if code:  # 登记后这些代码改了就提交不了，所以不登记，照旧走写权
                report['draft_roots_with_code'].append(dict(name=name, code=code))
            else:
                report['draft_roots'].append(dict(name=name, exists=exists))
    except INVALID + (OSError,) as error:
        report['unverifiable'].append('成果目录登记不可核：' + str(error))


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
    collisions(project, report)
    report['host_configuration'] = {p: dict(mode=stat.S_IMODE(st.st_mode), size=st.st_size, modified_ns=st.st_mtime_ns)
                                    for p, st in project.meta.items()
                                    if p in HOST_FILES}
    report['credentials'] = ('待受信复核' if any(alias(p) == alias(project.store.CREDENTIALS) for p in project.meta)
                             else '未发现')
    if report['credentials'] == '待受信复核' and report['installed'] in LEGACY:
        report['reasons'].append('凭据库须受信复核后补保护。')
    if project.store.CREDENTIALS not in project.meta and any(
            alias(p).startswith(alias(project.store.CREDENTIALS)) for p in project.meta):
        report['refusals'].append('凭据库缺失或路径异常。')
    guard = project.receipt.get('guard')
    report['guard'] = {k: guard[k] for k in ('configs', 'disabled', 'post_tool_use', 'external_driver', 'git')
                       if isinstance(guard, dict) and k in guard}
    report['backup_bytes'] = sum(st.st_size for p, st in project.meta.items()
                                 if project.file(p) and st.st_nlink == 1 and not project.denied(p))
    report['required_bytes'] = report['backup_bytes'] * 3 + sum((package / p).stat().st_size for p in project.shipped['files'])
    platform(project, package, report)
    project.team = False
    draft_folders(project, package, report)
    report['_outputs'] = set()
    chain(project, package, report)
    report['preserved_links'], errors, hardlinks = project.link_policy()
    report['refusals'].extend(errors)
    report['unverifiable'].extend(hardlinks)
    bindings = ledgers(project, package, report)
    if project.inst.IMPORTER in report['builtin_experts']['dropped']:
        started = project.inst.open_imports(project.inst.import_manifests(project.root))
        if started:
            report['refusals'].append(project.inst.UNFINISHED + project.inst.work_lines(started))
    del report['_outputs']
    experts(project, package, bindings, report)
    if (report['task_database'] == '已发现' and report['installed'] != 'matrix-ai/0.38'
            and 'project_id' not in report):
        report['refusals'].append('团队台账缺项目身份。')
    candidates(project)
    if report['installed'] == 'matrix-ai/0.38' and not report['refusals']:
        try:
            archive = load(Path(__file__).with_name('upgrade_legacy.py')).registrations(project)
            if archive:
                report['archive'] = archive
                if not report['reasons']:
                    report['reasons'].append('旧登记需要封存。')
        except INVALID + (OSError,):
            report['refusals'].append('旧登记、文件名或证据闭包不符。')
    project.finish()
    report['files'] = {p: sha(root / p) for p in sorted(project.copied) if not p.endswith(SIDECARS)}
    report['snapshot'] = digest({p: stamp(st) for p, st in project.meta.items() if not project.denied(p)})
    report['old_manifest'] = project.release.get('manifest_sha256')
    report['new_manifest'] = sha(package / 'MANIFEST.json')
    report['merges'] = {p: hashlib.sha256(b).hexdigest() for p, b in project.merges.items()}
    results = ({}, {})
    if not installed and (has_entry or report['ledgers'] or report['experts']):
        report['unverifiable'].append('安装来源未核实。')
    if project.release and not report['refusals']:
        replay = load(Path(__file__).with_name('upgrade_replay.py'))
        try:
            results = replay.compare(project, package)
        except (RuntimeError, OSError, ValueError) as exc:
            report['unverifiable'].append('重放失败：' + str(exc))
    classify(report, project.jobs, results)
    project.validate()
    reasons = report['reasons']
    if any(p in markers for p in inst.LEGACY_FILES) or any(
            m in marker for marker in markers for m in inst.LEGACY_MARKERS):
        reasons.append('旧版受管路径变化，请先安排迁移。')
    report['transactions'] = sorted({p.split('/')[2] for p in project.meta if p.startswith('management/upgrade/')
                                     and p.count('/') >= 2 and p.endswith('/active.json')})
    if report['transactions']:
        category = 'resume'
    elif report['refusals']:
        category = 'refused'
        reasons.extend(report['refusals'])
    elif installed and installed == candidate:
        category = 'verify'
    elif reasons or project.manifest.get('upgrade_floor', {}).get(installed) == 'large':
        category = 'large'
    elif not (has_entry or markers or report['experts'] or report['in_flight'] or report['confirmed_outputs']
              or project.meta.keys() & (project.dbs | {RECEIPT, 'management/project-identity.json'})
              or any(project.file(p) and p.startswith(('matrix/', 'management/project-chain/',
                     'management/stage-receipts/', 'management/review-bindings/')) for p in project.meta)):
        category = 'not_installed'
        reasons.append('未发现安装记录，请按新项目安装说明核实。')
    else:
        impact = report['impact']
        medium = (report['unverifiable'] or report['replies']['unsealed'] or impact['supplement'] or impact['reconfirm']
                  or any(e['bound'] and e['status'] != 'carry_over' for e in report['experts'])
                  or report['changes']['custom_common'] or report['changes']['custom_both']
                  or project.manifest.get('upgrade_floor', {}).get(installed) == 'medium')
        category = 'medium' if medium else 'small'
    if report['in_flight']:
        reasons.append('在途工作交回或收口后再升。')
    if any(e['bound'] and e['status'] == 'revalidate' for e in report['experts']):
        reasons.append('实例绑定的专家约定已变，请先重验相关包。')
    if category == 'small' and not project.release:
        category = 'medium'
    report['category'] = category
    report['provisional'] = bool(report['in_flight'])
    blockers = report['blockers'] = report['refusals'] + report['unverifiable']
    if report['credentials'] == '待受信复核':
        report['trusted_review_required'] = True
    if not project.release:
        blockers.append('缺发行清单。')
    if report['provisional']:
        blockers.append('先排空在途工作。')
    if category not in ('small', 'medium', 'large'):
        blockers.append('不允许切换：' + category)
    needed = set(report['changes']['custom_common'] + report['changes']['custom_both'])
    if set(project.merges) != needed:
        blockers.append('合并稿与计划不一致。')
    report['eligible'] = not blockers
    report['upgrade_available_in_this_release'] = report['eligible']
    report['executable'] = False
    report['plan_digest'] = plan_digest(report)


def held_runs(launches, stops, flight, active):
    """0.44 以前启动、因改需求冻结的运行，旧版没有放开的办法。进程组确已不在的单列，由决定人在升级时确认。"""
    held = []
    for rid, run in launches.items():
        waiting = [s for s in stops if s.get('pending_stops', {}).get(rid, {}).get('state') == '停止待核']
        others = [r for k, r in launches.items() if k != rid and r['state'] in active
                  and (r.get('parent_run') == rid or r.get('task_id') == run.get('task_id'))]
        if (run['state'] != 'running' or not waiting or any(s.get('native_conflict') for s in waiting) or others
                or type(run.get('pid')) is not int or run['pid'] <= 1 or run.get('purpose') != 'start'
                or any(run.get(k) for k in ('machine', 'generation', 'runtime_owner', 'runner_binding', 'child_runs'))):
            continue
        try:
            os.killpg(run['pid'], 0)
        except ProcessLookupError:
            held.append(dict(run=rid, task=run['task_id'], pid=run['pid']))
        except OSError:
            pass
    for row in held:
        flight[:] = [x for x in flight if x.get('launch') != row['run'] and x != dict(task=row['task'], state='running')]
    return held


def plan_digest(report):
    return digest({k: v for k, v in report.items() if k not in ('read_only', 'isolation', 'full_snapshot', 'plan_digest')
                   and (k != 'preserved_links' or v)})


def expert_lines(selection):
    install = load(Path(__file__).resolve().parents[3] / 'install.py')
    label = lambda ids: '、'.join(install.OPTIONS[key][0] for key in ids)
    rows = {key: row for key, row in selection['rows'].items() if key != install.IMPORTER}
    tool = selection['rows'][install.IMPORTER]
    kept, absent = ([key for key, row in rows.items() if row['installed'] is value] for value in (True, False))
    lines = ['专家装：' + (label(kept) or '无') + '。' + ('不装：' + label(absent) + '。' if absent else '')]
    if selection['added']:
        lines.append('这次补装：' + label(selection['added']) + '。')
    if selection['dropped']:
        lines.append('这次去掉：' + label(selection['dropped']) + '，原件在备份里。换后开新会话。'
                     + ('' if selection['unfinished'] is not None or selection['dropped'] == [install.IMPORTER]
                        else '单对话查不到未完成的工作，请自己确认。'))
        if selection['edited']:
            lines.append('去掉的文件里这些改过：' + '、'.join(selection['edited']))
    if tool['installed'] and install.IMPORTER not in selection['added']:
        lines.append('导入工具照旧带着。' if tool['answered'] else '导入工具照旧带着，因为项目接过自己的专家。')
    elif not tool['installed'] and install.IMPORTER not in selection['dropped']:
        lines.append('导入工具不装，已启用的自有专家不受影响。要接入自己的专家时加 --with 导入工具 补装。')
    unanswered = [key for key, row in rows.items() if not row['answered']]
    if unanswered:
        lines.append('没问过：' + label(unanswered) + '，按现装沿用。请问本人哪个不要，答了加 --without 或 --with 重跑预检。')
    return lines


def page(report):
    changes = report['changes']
    lines = [f"现装 {report['installed'] or '未知'} → 目标 {report['candidate']}，类别 {report['category']}，时长待定。"]
    guard = report.get('guard') or {}
    if (() < version(report['installed'] or '') < (0, 44, 0) <= version(report['candidate'])
            and 'git' not in guard and
            any(not guard.get('disabled', {}).get(c) for c in guard.get('configs', []))):
        lines.append('Git 行为有变：受管提交、推送改用专用入口。原历史只作观察起点，人工照旧。升级后请重新自检。')
    lines.extend(f"成果目录补登 {row['name']}/。以后往里写不用写权，只放文稿，代码别放。"
                 + ('目录已有，里面都是文稿类文件（网页、json、yaml 也算）。' if row['exists'] else '') for row in report.get('draft_roots', []))
    lines.extend(f"{row['name']}/ 里有代码或其他文件（如 {row['code']}），不登记为成果目录，往里写照旧要写权。"
                 for row in report.get('draft_roots_with_code', []))
    lines.extend(expert_lines(report['builtin_experts']))
    lines.append('任务库：' + report['task_database'])
    lines.extend('原因：' + r for r in report['reasons'])
    lines.extend('确认成果待比对：' + str(r['name']) for r in report['confirmed_outputs'])
    for row in report['experts']:
        if row['status'] != 'carry_over':
            lines.append(f"专家 {row['id']}/{row['version']} {row.get('profession', '')} "
                         f"{row.get('old_revision', '?')} → {row.get('new_revision', '?')}，"
                         + row.get('note', '请补齐记录。'))
    lines.extend(f"任务 {row['task']} 的运行 {row['run']} 因改需求停在待核，进程 {row['pid']} 在这台机器上已不在（在别的机器跑过的，请到那台核）。你给的“已停”也包括它和它留下的后台程序；"
                 f"升级后在项目根目录运行 python3 -B matrix/orchestration/tools/launch.py --project . --stop {row['run']} --reason 已停 放开。" for row in report.get('held_runs', []))
    lines.extend('在途：' + json.dumps(x, ensure_ascii=False) for x in report['in_flight'])
    lines.append('，'.join(f'{label} {len(changes[key])} 件' for key, label in
                          [('add', '新增'), ('replace', '替换'), ('same', '不变'), ('remove', '移除')]))
    for key, label in [('custom_common', '共用规则先手工合并'), ('custom_both', '双方均改，请提供合并稿')]:
        if changes[key]:
            lines.append(label + '：' + '、'.join(changes[key]))
    if changes['entries']:
        lines.append('、'.join(changes['entries']) + ' ' + changes['entry_policy'])
    lines.extend('台账 ' + k + '：' + v['state'] for k, v in report['ledgers'].items())
    lines.extend('专业变更 ' + p for p in changes['add'] + changes['remove'] + changes['replace']
                 if p.endswith('/profession.json'))
    lines.extend('仓库 ' + name for name in report['repositories'])
    lines.extend('入口 ' + p + ' → ' + d + '，换后开新会话并核验守卫与信任。' for p, d in report['entry_map'].items())
    links = report.get('preserved_links')
    if links:
        lines.append(f'共 {len(links)} 个链接，原样保留，备份里不含它们的内容。任务用到的文件若是链接，会列为要重新核对。')
        lines.extend(links[:20])
    lines.extend('阻因：' + reason for reason in report['blockers'])
    lines.extend(row['source'] + ' ' + str(row['origins'][0]) + ' ' + row['cell'] + ' ' + str(row['identity']['authority'] or '决定人待核')
                 + '，原判 ' + row['old']['reason'] + '，目标判 ' + row['new']['reason']
                 for row in report['comparisons'])
    lines.extend(key + '：' + '、'.join(changes[key]) for key in ('add','remove','replace','preserve') if changes[key])
    lines.extend(['计划摘要 ' + report['plan_digest'], '备份 ' + report['recovery'],
                  f"备份约 {report['backup_bytes']} 字节，所需空间约 {report['required_bytes']} 字节。",
                  f"补件 {len(report['impact']['supplement'])}，重答 {len(report['impact']['reconfirm'])}。机器耗时待定，等人时间待定。",
                  '凭据库：' + report['credentials'], '守卫选择：' + str(report['guard'].get('configs', [])),
                  '安装与受控状态分别核实。私人对话未查，未封答复不可沿用。'])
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
    parser.add_argument('--with', dest='include', action='append', default=[], metavar='专家', help='装这个专家，可重复，all 为全部')
    parser.add_argument('--without', dest='exclude', action='append', default=[], metavar='专家', help='不装或去掉这个专家，可重复')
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
    result = check(target, package, args.old_package, include=args.include, exclude=args.exclude)
    print(page(result) if args.text else json.dumps(result, ensure_ascii=False, indent=2))


def check(target, package, old=None, *, merges=None, recovery=None, capture=None, include=(), exclude=()):
    target = target.resolve()
    default = target.parent / (target.name + '.matrix-upgrade')
    info = dict(skip_reasons={}, temp_removed=False)
    result = dict(schema='matrix-upgrade-precheck/2', success=True, entry_map={}, ledgers={}, repositories=[],
                  recovery=str(recovery or default), replies=dict(consumed=[], unsealed=[]), pending_intake=[], paused=False, target=str(target), upgrade_available_in_this_release=False,
                  note=NOTE, reasons=[], refusals=[], experts=[], in_flight=[], confirmed_outputs=[],
                  isolation='isolated' if sys.flags.isolated else 'not_isolated',
                  unverifiable=[], read_only=info)
    with scratch(target) as temp:
        root = Path(temp) / 'project'
        root.mkdir()
        inst = load(package / "install.py")
        project = Project(target, root, package, result, inst, old, inst.expert_answers(include, exclude))
        project.merges = merges or {}
        try:
            project.collect()
            inspect(project, package, result)
            if capture:
                capture(project)
        finally:
            os.close(project.fd)
    info['temp_removed'] = not Path(temp).exists()
    return result


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        print('预检出错：' + str(error), file=sys.stderr)
        raise SystemExit(2)
