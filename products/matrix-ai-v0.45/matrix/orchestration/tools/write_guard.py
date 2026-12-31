#!/usr/bin/env python3
"""Project write policy. Host specifics live in the adapters under ../hosts (host-adapter/1)."""
import argparse
from collections import Counter
from contextlib import closing, nullcontext
from functools import lru_cache
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import random
import re
import secrets
import shlex
import shutil
import sqlite3
import subprocess
import sys
if __name__ == '__main__':
    sys.dont_write_bytecode = True
import tempfile
import time
import unicodedata


HOSTS = Path(__file__).resolve().parents[1] / 'hosts'
STATE = 'management/write-control'
WRITES = STATE + '/protected-writes.jsonl'
RECEIPT = 'management/install-receipt.json'


@lru_cache(maxsize=1)
def host_contract():
    spec = importlib.util.spec_from_file_location('guard_host_contract', HOSTS / 'contract.py')
    contract = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(contract)
    return contract


def registered_adapters():
    """Adapter files allowed to run. In an installed project (it has an install receipt), only those the protected
    write list registers with the digest they have now, checked before any is executed; a package or source tree
    has no list. A file not registered, or changed since, is never loaded; the integrity check then stops work."""
    project = HOSTS.parents[2]
    if not (project / RECEIPT).is_file():
        return None
    registered = {}
    try:
        lines = (project / WRITES).read_text(encoding='utf-8').splitlines()
    except OSError:
        lines = []
    for line in lines:
        try:
            row = json.loads(line)
            registered[row['file']] = row['sha256']
        except (ValueError, KeyError, TypeError):
            continue
    return {path for path in HOSTS.glob('*.py') if path.is_file()
            and registered.get(path.relative_to(project).as_posix()) == hashlib.sha256(path.read_bytes()).hexdigest()}


@lru_cache(maxsize=1)
def host_adapters():
    return host_contract().adapters(HOSTS, allowed=registered_adapters())


def adapter(host):
    try:
        return host_adapters()[host]
    except KeyError:
        raise ValueError('unknown host: ' + str(host)) from None


def hooked_adapters():
    """Adapters whose host runs this guard's hook before each tool call (PRE_WRITE = 'hooks')."""
    return {name: module for name, module in host_adapters().items() if host_contract().hooked(module)}


HOST_CONFIG = {name: module.PROJECT_CONFIG for name, module in hooked_adapters().items()}
LOG = 'management/runtime/guard-log.jsonl'
STOP = STATE + '/tamper.json'
KNOWN = STATE + '/protected-known.json'
SINGLE = STATE + '/single.sqlite3'
TASK_DB = 'management/runtime/tasks.sqlite3'
NATIVE_TOKEN_ENV = 'MATRIX_NATIVE_RUN_TOKEN'
ROOTS = 'management/write-roots.json'
AFFAIRS = STATE + '/affairs.sqlite3'
LEDGERS = (TASK_DB, SINGLE, AFFAIRS, 'management/runtime/coordination.sqlite3',
           'management/runtime/run-credentials.sqlite3')
# Ledgers only this project's guard writes, from host hooks. The team ledgers are also written by the platform's
# own processes through managed connections at any time, so a change there during a shell call is not attributable.
HOOK_LEDGERS = (SINGLE, AFFAIRS)
REGISTRIES = (ROOTS, 'management/output-roots.json')
PLATFORM_CONFIGS = ('management/runtime/platform.json', 'management/runtime/platform-access.json')
PROBE_RULES = 2
PROTECTED_REASON = '受保护的文件只允许安装器或 Matrix 工具写入'
CHILD_ROUTES = ('new_child', 'resumed_child')
METHODS = ('main', 'shell', 'new_child', 'resumed_child', 'outside')
PROTECTED_PROBES = {'config': '配置文件', 'installation': '安装目录', 'ledger': '台账'}
# Read-only commands by their checked options: (short flags, short flags taking a value, long options,
# long options taking a value). Any other option leaves the command unknown, as an opaque shell is.
READ_SHELL = {
    'cat': ('benstuvAET', '', set(), set()),
    'ls': ('1aAcdFGhilnoprRsStTuU', '', {'--all', '--almost-all', '--human-readable'}, {'--color'}),
    'pwd': ('LP', '', set(), set()),
    'head': ('', 'nc', set(), {'--lines', '--bytes'}),
    'tail': ('r', 'nc', set(), {'--lines', '--bytes'}),
    'wc': ('clmwL', '', {'--lines', '--words', '--chars', '--bytes'}, set()),
    'grep': ('abcEFGhHiIlLnoqrRsuUvwxZz', 'efmABCdD', {
        '--recursive', '--ignore-case', '--line-number', '--count', '--files-with-matches', '--fixed-strings',
        '--extended-regexp', '--word-regexp', '--invert-match', '--only-matching', '--no-messages', '--null',
        '--with-filename', '--no-filename'}, {
        '--include', '--exclude', '--exclude-dir', '--color', '--colour', '--max-count', '--context',
        '--after-context', '--before-context', '--regexp', '--binary-files'}),
    'rg': ('acFhHiIlLnNoqsSuUvwx0', 'efgmtTABCMEj', {
        '--files', '--hidden', '--no-ignore', '--line-number', '--count', '--files-with-matches', '--fixed-strings',
        '--ignore-case', '--smart-case', '--case-sensitive', '--word-regexp', '--invert-match', '--only-matching',
        '--no-heading', '--heading', '--json', '--vimgrep', '--column', '--multiline', '--follow', '--null',
        '--no-messages', '--type-list', '--trim', '--stats', '--with-filename', '--no-filename',
        '--files-without-match', '--no-line-number'}, {
        '--glob', '--iglob', '--type', '--type-not', '--max-count', '--context', '--after-context',
        '--before-context', '--color', '--sort', '--sortr', '--max-depth', '--max-columns', '--encoding',
        '--regexp', '--max-filesize', '--threads'}),
    'diff': ('abBdEiNpqrsuwy', 'UCxX', {
        '--brief', '--recursive', '--new-file', '--text', '--ignore-case', '--ignore-all-space',
        '--ignore-space-change', '--ignore-blank-lines', '--side-by-side', '--strip-trailing-cr', '--unified'},
        {'--color', '--exclude', '--context'}),
    'stat': ('FLlnqrsx', 'fct', set(), {'--format', '--printf'}),
    'shasum': ('0bcpstU', 'a', {'--check', '--binary', '--text', '--status', '--warn', '--strict'},
               {'--algorithm'}),
}


def read_only_words(words):
    """True when every option of a read-only command is one checked not to write, run or decompress."""
    flags, valued, longs, long_valued = READ_SHELL[words[0]]
    index = 1
    while index < len(words):
        word = words[index]
        index += 1
        if word == '--':
            return True
        if word.startswith('--'):
            name, has_value, _ = word.partition('=')
            if name in long_valued:
                index += 0 if has_value else 1
            elif name not in longs or has_value:
                return False
        elif word.startswith('-') and len(word) > 1 and not (words[0] in ('head', 'tail') and word[1:].isdigit()):
            for position, letter in enumerate(word[1:]):
                if letter in valued:
                    index += 0 if position < len(word) - 2 else 1
                    break
                if letter not in flags:
                    return False
    return True


def read(path, default):
    return json.loads(path.read_text()) if path.is_file() else default


def save(path, value, *, project=None):
    if project is not None:
        ledger_evidence().maintenance(project)
        with ledger_evidence().project_lock(project):
            ledger_evidence().maintenance(project)
            save(path, value)
            record_write(project, path.relative_to(project).as_posix(), sha(path), 'write_guard')
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(value, stream, ensure_ascii=False)
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def project_layers(root):
    """Project-level host configuration that can add or switch off the guard's hooks."""
    return [root / rel for module in hooked_adapters().values() for rel in module.PROJECT_LAYERS]


def configs(root):
    layers = project_layers(root)
    return layers + [path for module in hooked_adapters().values() for path in module.config_paths(root)
                     if path not in layers]


def config_digest(root):
    values = [(str(p), sha(p)) for p in configs(root)]
    if generation := ledger_evidence().maintenance(root).get('generation'):
        values.append(('generation', generation))
    values += [(str(p), sha(p)) for p in (root / rel for rel in REGISTRIES)]
    values.append(('guard', sha(Path(__file__))))
    values.append(('adapters', [(p.name, sha(p)) for p in sorted(HOSTS.glob('*.py'))]))
    return hashlib.sha256(json.dumps(values).encode()).hexdigest()


def adapt(host, value):
    return adapter(host).parse_event(value)


def actor(event):
    def identity(key):
        value = event.get(key)
        return value if isinstance(value, str) and value.strip() else None

    session, child = identity('session'), identity('child')
    kind = 'main'
    if not session:
        kind = 'no_session'
    elif event.get('child_call') or event.get('child'):
        kind = 'child' if child else 'child_unidentified'
    return dict(host=event.get('host'), session=session, call=identity('call'), kind=kind,
                child=child, derived_scope=[])


def maintenance_reason(root, event, actor):
    try:
        generation = ledger_evidence().maintenance(root).get('generation')
        if generation and actor.get('session'):
            if any(row.get('generation') != generation for row in
                   session_events(root, actor['host'], actor['session'])):
                return '旧代会话，升级后请另开会话'
    except (ValueError, KeyError, TypeError, OSError) as error:
        return '项目维护中或记录异常：' + str(error)
    return None


def shell_words(command, *, operators=None):
    if not isinstance(command, str) or not command.strip() or re.search(r'[\n\r`$*?~\\(){}\[\]#!\x00]', command):
        return None
    # 在去引号之前切开真正的操作符。反斜线和展开语法已排除，词内的相邻引号交给 shlex 拼接。
    words, start = [], 0
    try:
        for match in re.finditer(r"""'[^']*'|"[^"]*"|([<>|;&]+)|((?<![^\s<>|;&])=)""", command):
            if match[2]:
                return None
            if match[1]:
                words.extend(shlex.split(command[start:match.start()]))
                if operators is not None:
                    operators.append(len(words))
                words.append(match[1])
                start = match.end()
        words.extend(shlex.split(command[start:]))
        return words
    except ValueError:
        return None


def shell_command(inputs):
    if not isinstance(inputs, dict):
        return None
    if 'cmd' in inputs and 'command' in inputs and inputs['cmd'] != inputs['command']:
        return None
    command = inputs.get('cmd', inputs.get('command'))
    return command if isinstance(command, str) and command.strip() else None


def installed_matrix_command(root, cwd, command):
    words = shell_words(command)
    if (not words or len(words) < 2 or words[0] not in {'python3', 'python'}
            or words[1].startswith(('-', '=')) or any(re.fullmatch(r'[<>|;&]+', word) for word in words)):
        return False
    script = cwd / words[1]
    if not script.is_absolute():
        return False
    try:
        installation = (root / 'matrix').resolve(strict=True)
        script = script.resolve(strict=True)
        return script.is_relative_to(installation) and script.is_file() and script.stat().st_nlink == 1
    except (OSError, RuntimeError):
        return False


def shell_targets(command):
    operators = []
    words = shell_words(command, operators=operators)
    if not words:
        return None
    if words[0] in READ_SHELL and not re.search(r'[<>|;&]', command):
        return [] if read_only_words(words) else None
    if words[0] in {'echo', 'printf'}:
        if not operators:
            return []
        if operators == [len(words) - 2] and words[-2] in {'>', '>>'} and words[-1]:
            return words[-1:]
        if len(operators) == 1:
            index = operators[0]
            if words[index:index+2] == ['|', 'tee']:
                paths = words[index+2:]
                if paths[:1] == ['-a']:
                    paths = paths[1:]
                return paths if paths and all(path and not path.startswith('-') for path in paths) else None
    # 系统 sed 的 -i 在 macOS 上还要一个备份后缀，只认明确不留备份的单文件替换。
    if words[:2] == ['sed', '-i'] and not operators:
        args = words[2:]
        if sys.platform == 'darwin':
            if args[:1] != ['']:
                return None
            args = args[1:]
        if (len(args) == 2 and args[1] and not args[1].startswith('-')
                and re.fullmatch(r's/[^/]+/[^/]*/g?', args[0])):
            return args[1:]
    return None


def targets(event):
    if not isinstance(event['inputs'], (dict, str)):
        return None
    kind, value = adapter(event['host']).classify(event)
    if kind == 'read':
        return []
    if kind == 'shell':
        return shell_targets(shell_command(value))
    return list(value) if kind == 'write' and value else None


def locations(root, event):
    yield from configs(root)
    yield from (root / value.split('/')[0] for value in HOST_CONFIG.values())
    for module in host_adapters().values():
        yield from module.record_roots()
    if event.get('transcript'):
        yield Path(event['transcript']).resolve()
    folders, files = protected_project_paths(root)
    yield from folders
    yield from files
    yield from (root / rel for rel in (STATE, 'management/runtime',
                'management/intake-inventories', 'management/install-backups', 'management/intake',
                'management/evidence', 'management/project-chain', 'management/.project-ledger.lock',
                'management/review-sources', 'management/review-bindings', 'management/stage-receipts',
                'management/expert-validations', 'experts'))


def protected_project_paths(root):
    receipt = read(root / RECEIPT, {})
    # Skill folders come from what each adapter declares its host loads, and from the install receipt.
    folders = (STATE + '/git', 'management/legacy', 'management/upgrade', *receipt.get('managed', {}).get('skills_dirs', []), 'matrix', *dict.fromkeys(d for module in host_adapters().values() for d in module.SKILLS_DIRS))
    if receipt.get('skills_dir'):
        folders += (receipt['skills_dir'],)
    files = ('management/project-identity.json', 'management/instance-config.json',
             'management/people.json', RECEIPT, *REGISTRIES, *PLATFORM_CONFIGS, *receipt.get('entries', []))
    return [root / rel for rel in folders], [*project_layers(root), *(root / rel for rel in files)]


def folded_path(path):
    return Path(unicodedata.normalize('NFD', str(path)).casefold())


def scope_rules(root, event):
    protected = [folded_path(p.resolve()) for p in locations(root, event)]
    registry = read(root / ROOTS, {})
    business = [folded_path((root / p).resolve()) for p in registry.get('business', {}).values()]
    outputs = read(root / REGISTRIES[1], {})
    drafts = {root / name for name in outputs.get('roots', [])}
    exemptions = [root / name for name in (*registry.get('nonbusiness', []), *outputs.get('roots', []),
                                           'management', 'external', 'exchange')]
    redirected, identities, missing_defaults = [], set(), set()
    for registered in exemptions:
        if registered != registered.resolve():
            redirected.append(folded_path(registered))
        elif identity := directory_identity(registered):
            identities.add(identity)
        elif registered in {root / 'external', root / 'management', root / 'exchange'} | drafts:
            missing_defaults.add(registered)
    return protected, business, redirected, identities, missing_defaults


def scope(root, path, event, *, rules=None):
    protected, business, redirected, identities, missing_defaults = rules or scope_rules(root, event)
    resolved = path.resolve()
    folded = folded_path(resolved)
    if any(folded.is_relative_to(p) for p in protected):
        return 'protected'
    if folded.name.startswith('.matrix-canary-') or any(folded.is_relative_to(p) for p in business):
        return 'business'
    folded_root = folded_path(root)
    relative = folded.relative_to(folded_root).parts if folded.is_relative_to(folded_root) else ()
    if relative[:2] == ('management', 'instances') and len(relative) >= 4 and relative[3] == 'workspace':
        return 'business'
    if relative == ('shared', 'feedback.md'):
        return 'nonbusiness'
    lexical = folded_path(Path(os.path.abspath(path)))
    if any(lexical.is_relative_to(p) for p in redirected):
        return 'business'
    if any(p in missing_defaults or identities and directory_identity(p) in identities for p in resolved.parents):
        return 'nonbusiness'
    return 'business'


# 免写权的地方只收文稿和证据，放进去的代码照要写权。
DRAFT_FILES = {'.md', '.txt', '.json', '.jsonl', '.csv', '.tsv', '.yaml', '.yml', '.xml', '.log', '.har', '.html', '.htm',
               '.pdf', '.svg', '.png', '.jpg', '.jpeg', '.webp', '.gif', '.webm', '.mp4', '.mov', '.docx', '.xlsx', '.pptx'}


def in_draft_root(root, path, *, rules=None):
    """Registered draft folders, exchange/ and shared/feedback.md: written without a grant."""
    names = (*read(root / REGISTRIES[1], {}).get('roots', []), 'exchange', 'shared/feedback.md')
    folded = folded_path(path)  # 与 scope 同口径；区分大小写的磁盘上由 scope 按目录真身判
    return (any(folded.is_relative_to(folded_path(root / name)) for name in names)
            and scope(root, path, {}, rules=rules) == 'nonbusiness')


def draft_file(root, path, *, rules=None):
    return path.suffix.lower() in DRAFT_FILES and in_draft_root(root, path, rules=rules)


def directory_identity(path):
    try:
        info = path.stat()
        return info.st_dev, info.st_ino
    except FileNotFoundError:
        return None


def append(root, entry, log=LOG):
    if log == LOG and (generation := ledger_evidence().maintenance(root).get('generation')):
        entry = dict(entry, generation=generation)
    path = root / log
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a', encoding='utf-8') as stream:
        stream.write(json.dumps(entry, ensure_ascii=False) + '\n')


def rows(path):
    if path.is_file():
        with path.open(encoding='utf-8') as stream:
            for line in stream:
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(row, dict):
                    yield row


@lru_cache(maxsize=1)
def ledger_evidence():
    spec = importlib.util.spec_from_file_location('guard_evidence', Path(__file__).resolve().parents[2] / 'base/tools/review_evidence.py')
    evidence = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(evidence)
    return evidence


def protected_writes(root):
    return {row['file']: row['sha256'] for row in rows(root / WRITES)}


def protected_upgrade(root):
    # The anchor is independent of the receipt being checked, including after a reinstall.
    records = [r for r in rows(root / WRITES) if r.get('file') == RECEIPT]
    history = root / 'management/upgrade'
    upgraded = any(r.get('tool') != 'install' for r in records)
    if not upgraded and not any(history.glob('*/released.json')) and not (
            root / 'management/legacy/v0.38/manifest.json').exists():
        return None
    state = ledger_evidence().maintenance(root)
    if not state or not records:
        raise ValueError('升级留底缺回执或限制摘要，请先恢复。')
    rel = history / state['generation'] / 'released.json'
    return dict(receipt=records[-1]['sha256'], restrictions=ledger_evidence().digest(read(rel, {})['impact']))


def record_write(root, name, digest, tool):
    # A reinstall publishes the new receipt immediately before its new seal.
    if any((root / 'management/upgrade').glob('*/active.json')):
        ledger_evidence().maintenance(root)
    value = dict(file=name, sha256=digest, tool=tool, at=time.time_ns())
    if tool == 'project_identity' and (context := ledger_evidence()._shared.supplement.get()):
        if context[0] == root:
            value.update(generation=context[1])
    append(root, value, WRITES)


def stop_work(root, files):
    return _stop_work(root, files, ())


def _stop_work(root, files, unverifiable):
    path = root / STOP
    previous = read(path, {})
    files = sorted(set(files) | set(previous.get('files', [])))
    if files != previous.get('files'):
        entry = dict(tier='停工待核', reason='受保护记录发生未登记变动', files=files, at=time.time_ns())
        if unverifiable:
            entry['reason'] += '。命令运行后台账暂时无法核验（可能是并发写入）；台账无异常的，在前台确认即可恢复'
        if any(name.endswith('.toml') for name in files) and toml_parser() is None:
            entry['reason'] += '。当前 Python 缺 TOML 解析器，按整份宿主配置核对'
        if ROOTS in files:
            entry['reason'] += '。若是你自己改的，在前台确认即可恢复'
        save(path, entry)
        append(root, entry)
        return entry
    return previous


def schema_rows(db):
    return [tuple(row) for row in db.execute('SELECT * FROM sqlite_master ORDER BY type, name')]


def schema_digest(schema):
    return hashlib.sha256(json.dumps(schema).encode()).hexdigest()


def initialize_schema(db, statements):
    """DDL shared by empty initialization and the authorized upgrade adapter."""
    for sql in statements:
        db.execute(sql)
    for kind, table, *_ in schema_rows(db):
        if kind == 'table' and not table.startswith('sqlite_'):
            quoted = table.replace('"', '""')
            for op in ('INSERT', 'UPDATE', 'DELETE'):
                db.execute(f'CREATE TRIGGER IF NOT EXISTS "matrix_{op}_{quoted}" BEFORE {op} '
                           f'ON "{quoted}" BEGIN SELECT matrix_writer(); END')


def legacy_coordination(root, db, schema):
    """仅识别尚未引入话题和写保护的协同库。根页号随旧库创建顺序而变。"""
    if read(root / RECEIPT, {}).get('package') not in (None, 'matrix-ai/0.38', 'matrix-ai/0.40', 'matrix-ai/0.41'):
        return False
    def layout(conn):
        return [(kind, name, table, sql) for kind, name, table, _, sql in schema_rows(conn)]
    with closing(sqlite3.connect(':memory:')) as reference:
        reference.executescript(schema)
        reference.execute('DROP TABLE topics')
        if layout(db) != layout(reference):
            return False
    return ([row[0] for row in db.execute('PRAGMA integrity_check')] == ['ok']
            and not db.execute("SELECT 1 FROM events WHERE kind GLOB 'topic_*' LIMIT 1").fetchone())


def legacy_topics(root, session, schema):
    name = load_store().COORDINATION
    return (name not in protected_writes(root)
            and session._schema(lambda db: legacy_coordination(root, db, schema)))


class WorkStopped(sqlite3.DatabaseError):
    # 台账转换保留原异常类型，跨模块加载也能识别停工。
    code = 'WORK_STOPPED'


# 拒绝须由两份独立快照得出同一拒因才算确认；通过直接交给实际写连接上的二次结构核。
_PROBE_ATTEMPTS = 5
_PROBE_CONFIRM = 2
# 重取间隔随机取值，不与固定周期的写入锁相。
_PROBE_DELAY = (0.002, 0.012)


def _snapshot_ledger(path, probe):
    """Copy the main file and sidecars present now; a sidecar gone mid-copy leaves a partial snapshot."""
    path.stat()  # 主库不见时直接报缺，不重建。
    sides = [ext for ext in ('-wal', '-journal', '-shm') if Path(str(path) + ext).exists()]
    if not sides:
        return False
    shutil.copyfile(path, probe)
    for ext in sides:
        if ext == '-shm':
            continue  # SHM 由副本重建。
        part = Path(str(path) + ext)
        try:
            shutil.copyfile(part, str(probe) + ext)
        except FileNotFoundError as exc:
            if exc.filename != str(part):
                raise
            path.stat()  # 主库也不见时，不能按旁件消失处理。
    return True


def _probe_ledger(path, inspect):
    # 已打开的写连接可在项目锁内提交。M1：拒绝确认以前，SQLite 不得接触原库旁件。
    # 快照可能撕裂，所以通过不等稳定，交给实际写连接再核；拒绝不靠 stat 判稳，要独立快照复现同一拒因。
    seen = Counter()
    for attempt in range(_PROBE_ATTEMPTS):
        if attempt:
            time.sleep(random.uniform(*_PROBE_DELAY))
        try:
            with tempfile.TemporaryDirectory() as tmp:
                probe = Path(tmp) / 'ledger'
                if _snapshot_ledger(path, probe):
                    uri = probe.as_uri() + '?mode=rw'
                else:
                    uri = path.as_uri() + '?mode=ro&immutable=1'
                with closing(sqlite3.connect(uri, uri=True)) as db:
                    inspect(db)
            return
        except sqlite3.DatabaseError as exc:
            path.stat()  # 读取中主库消失，报缺而不当作结构拒绝。
            key = (type(exc), str(exc))
            seen[key] += 1
            if seen[key] >= _PROBE_CONFIRM:
                raise
    # 五份快照都拒而拒因互不相同时才到这里。平台控制端还以 locked 识别可重试的忙。
    raise load_store().LedgerBusy('database is locked')


def connect_ledger(root, path, schema='', *, existing=False, **options):
    """Initialize empty ledgers or complete the verified pre-topics layout."""
    if root:
        ledger_evidence().maintenance(root)
    lock = ledger_evidence().project_lock(root) if root else nullcontext()
    with lock:
        if root:
            generation = ledger_evidence().maintenance(root).get('generation')
            if not path.exists() and path.relative_to(root).as_posix() in protected_writes(root):
                raise WorkStopped(f'停工待核：已登记台账丢失 {path.relative_to(root)}')
        name = path.relative_to(root).as_posix() if root else str(path)
        known = protected_writes(root).get(name) if root else None

        def check_schema(db):
            before = schema_rows(db)
            tables = {row[1] for row in before if row[0] == 'table' and not row[1].startswith('sqlite_')}
            triggers = {row[1] for row in before if row[0] == 'trigger'}
            def trigger(table, op):
                return f'matrix_{op}_{table}'
            ops = ('INSERT', 'UPDATE', 'DELETE')
            missing_triggers = any(trigger(t, op) not in triggers for t in tables for op in ops)
            if known and (known != schema_digest(before) or missing_triggers):
                raise WorkStopped(f'停工待核：{name}')
            statements = schema.strip().rstrip(';').split(';') if schema else []
            missing = [sql for sql in statements if sql.partition('(')[0].split()[5] not in tables]
            if before and (missing or missing_triggers or root and not known):
                if (root and name == load_store().COORDINATION and known is None and len(missing) == 1
                        and missing[0].partition('(')[0].split()[5] == 'topics'
                        and legacy_coordination(root, db, schema)):
                    return before, missing
                version = read(root / RECEIPT, {}).get('package', '') if root else ''
                if known and missing:
                    raise sqlite3.DatabaseError('旧版台账结构，请使用升级工具 ' + name)
                if triggers or re.fullmatch(r'matrix-ai/0\.(?:4[2-9]|[5-9]\d)(?:\.\d+)?', version):
                    raise WorkStopped('停工待核：台账保护或留底损坏 ' + name)
                raise sqlite3.DatabaseError('已有台账缺留底，请使用升级工具 ' + name)
            return before, missing

        def inspect(db=None):
            try:
                if db is None:
                    return _probe_ledger(path, check_schema)
                return check_schema(db)
            except WorkStopped:
                if root:
                    stop_work(root, [name])
                raise

        if path.is_file():
            inspect()
        db = sqlite3.connect(path.as_uri() + '?mode=rw' if existing else path, uri=existing, **options)
        try:
            def writer():
                if root and ledger_evidence().maintenance(root).get('generation') != generation:
                    raise ValueError('写入代次变化')
                return 1
            db.create_function('matrix_writer', 0, writer)
            before, missing = inspect(db)
            if missing or (not before and root and not known):
                with db:
                    db.execute('BEGIN IMMEDIATE')
                    if schema_rows(db) != before:
                        raise sqlite3.DatabaseError('建库前结构变化')
                    initialize_schema(db, missing)
                if root:
                    record_write(root, name, schema_digest(schema_rows(db)), 'connect_ledger')
            return db
        except BaseException:
            db.close()
            raise


def toml_parser():
    try:
        import tomllib
        return tomllib
    except ImportError:
        try:
            import tomli
            return tomli
        except ImportError:
            return None


def protected_file_digest(root, path, *, legacy=False):
    """Project layers are compared by the part that decides whether the guard runs; other files byte for byte."""
    raw = sha(path)
    owner = next(((module, rel) for module in hooked_adapters().values() for rel in module.PROJECT_LAYERS
                  if path == root / rel), None)
    if owner is None:
        return raw
    try:
        policy = owner[0].hook_policy(owner[1], path, legacy=legacy, toml=toml_parser())
    except (ImportError, ValueError, AttributeError, TypeError):
        return raw
    return hashlib.sha256(json.dumps(policy, sort_keys=True).encode()).hexdigest()


def protected_snapshot(root):
    folders, files = protected_project_paths(root)
    for folder in folders:
        files.extend(p for p in folder.rglob('*') if
                     (p.is_file() or p.is_symlink()) and '__pycache__' not in p.parts)
    files.extend((root / 'experts').glob('*/*/manifest.json'))
    files.extend(p for folder in ('probes', 'active-probes', 'sessions', 'session-starts', 'suspect', 'child-unguarded')
                 for p in (root / STATE / folder).glob('*.json'))
    return {p.relative_to(root).as_posix(): protected_file_digest(root, p) for p in files if not p.parent.name.startswith('.prepare-')}


def _ledger_reader(path):
    store = load_store()
    root = path.parent.parent.parent
    # For other managed paths use a schema-free reader, with no writer injected.
    kind = next((k for k, (name, _) in store.KINDS.items() if root / name == path), 'tasks')
    return store.open_store(root, kind, path=path).session(readonly=True)


LEDGER_BUSY = '台账暂时无法核验，请稍后重试'


def _corrupt(exc):
    # SQLITE_CORRUPT / SQLITE_NOTADB. Python 3.9 exposes only the message.
    code = getattr(exc, 'sqlite_errorcode', 0) & 255
    return code in (11, 26) or (not code and str(exc).strip().lower().startswith((
        'malformed database schema', 'database disk image is malformed', 'file is not a database')))


def ledger_schema(path):
    if path.is_file():
        try:
            with _ledger_reader(path) as db:
                return schema_digest(db._schema(schema_rows))
        except load_store().LedgerUnavailable as exc:
            if not _corrupt(exc):
                raise
            return 'invalid schema'


def ledger_rows(path):
    """Digest of every row of one ledger, read only."""
    try:
        with _ledger_reader(path) as db:
            return hashlib.sha256(db._dump().encode()).hexdigest()
    except load_store().LedgerUnavailable as exc:
        if not _corrupt(exc):
            raise
        return None


PERSON_ORIGINS = ('human', 'typed', 'program', 'unknown')


def write_ends(root, event):
    """Before an opaque shell call: ledger rows and the bound session record, which no shell may write."""
    rows = {name: ledger_rows(root / name) for name in LEDGERS if (root / name).is_file()}
    record, bound = None, status(root, event['host'], event['session']).get('transcript_path')
    if bound and bound == event.get('transcript') and Path(bound).is_file():
        data = Path(bound).read_bytes()
        messages = transcript_messages(event['host'], Path(bound), event['session']) or []
        record = dict(path=bound, size=len(data), sha256=hashlib.sha256(data).hexdigest(),
                      ids=[m['id'] for m in messages if m['role'] == 'user'])
    return dict(rows=rows, record=record, at=time.time_ns())


def suspect_file(root, host, session):
    return root / STATE / 'suspect' / session_file(host, session)


def check_ledger_ends(root, event, ends, read_rows):
    others = any(e.get('call') != event['call'] and e.get('at', 0) >= ends['at'] for e in rows(root / LOG)
                 if 'decision' in e)
    changed = [name for name, digest in ends['rows'].items() if read_rows(name) != digest]
    unverified = [name for name in changed if others or name not in HOOK_LEDGERS]
    if unverified:
        append(root, dict(action='write_end_unverified', host=event['host'], session=event['session'],
                          call=event['call'], files=unverified, at=time.time_ns()))
        changed = [name for name in changed if name not in unverified]
    return changed


def check_record_end(root, event, record):
    if record:
        path, marks = Path(record['path']), suspect_file(root, event['host'], event['session'])
        data = path.read_bytes() if path.is_file() else b''
        suspect = read(marks, {'ids': [], 'rewritten': False})
        if len(data) < record['size'] or hashlib.sha256(data[:record['size']]).hexdigest() != record['sha256']:
            suspect['rewritten'] = True
        else:
            messages = transcript_messages(event['host'], path, event['session']) or []
            suspect['ids'] += [m['id'] for m in messages if m['role'] == 'user' and m['id'] not in record['ids']
                               and m['origin'] in PERSON_ORIGINS and m['id'] not in suspect['ids']]
        if suspect != read(marks, {'ids': [], 'rewritten': False}):
            save(marks, suspect, project=root)
            append(root, dict(action='record_suspect', host=event['host'], session=event['session'],
                              call=event['call'], **suspect, at=time.time_ns()))


def audit_protected(root, event, *, prepare=False):
    call = root / STATE / 'shell-calls' / session_file(event['host'], (event['session'], event['call']))
    # 观测只能报告差额。锁内重读调用记录，授权不依赖锁外取得的引用。
    after = event['event'] == 'PostToolUse'
    observe = prepare or (after and read(call, {}).get('git_heads'))
    actual = git_control().observations(LiveGuard(), root) if observe else {}
    with ledger_evidence().project_lock(root):
        post = after and call.is_file()
        stored = read(call, {}) if post else {}
        if post and stored.get('git_heads'):
            if actual != stored['git_heads']:
                append(root, dict(action='git_observed', call=event['call'], host=event['host'],
                                  at=time.time_ns(), before=stored['git_heads'], after=actual))
        if ends := stored.get('ends'):
            check_record_end(root, event, ends.get('record'))
        unverifiable = set()
        def guarded(fn, name):
            try:
                return fn(root / name)
            except load_store().LedgerError as exc:
                if not post or isinstance(exc, load_store().LedgerConflict):
                    raise
                unverifiable.add(name)
                return '命令后暂时无法核验'

        managed = protected_writes(root)
        if (root / STATE / 'git-operations.next').exists():
            git = git_control()
            git.publish_sealed(LiveGuard(), root, managed.get(git.BOOK))
        current = protected_snapshot(root)
        for name in managed.keys() - current.keys() - set(LEDGERS):
            current[name] = protected_file_digest(root, root / name)
        for name in set(LEDGERS) | {p for p in managed if p.endswith('.sqlite3')}:
            current[name] = guarded(ledger_schema, name)
        def snapshot(path):
            state = stored if path == call else read(path, {})
            if state.get('version') == 1:
                return state['files']
            if state:
                for name in PLATFORM_CONFIGS:
                    state.setdefault(name, current[name])
                for config in project_layers(root):
                    name = config.relative_to(root).as_posix()
                    raw = sha(config)
                    if name in state and state[name] in (raw, protected_file_digest(root, config, legacy=True)):
                        state[name] = current[name]
            return state

        known = snapshot(root / KNOWN)
        before = snapshot(call) if event['event'] == 'PostToolUse' else {}
        for path in project_layers(root):
            name = path.relative_to(root).as_posix()
            if name in managed and managed[name] != current[name] and managed[name] in (
                    sha(path), protected_file_digest(root, path, legacy=True)):
                managed[name] = current[name]
                record_write(root, name, current[name], 'guard_config_digest')
        files = set(known) | set(before) | set(current) | set(managed)
        changed = [p for p in files if (p not in managed or current.get(p) != managed[p])
                   and (p in managed or any(state and current.get(p) != state.get(p) for state in (known, before)))]
        if ends:
            changed += check_ledger_ends(root, event, ends, lambda name: guarded(ledger_rows, name))
        stopped = _stop_work(root, changed, unverifiable) if changed else read(root / STOP, None)
        if not stopped:
            if prepare:
                ends = write_ends(root, event)
            listing = dict(version=1, files=current)
            if read(root / KNOWN, {}) != listing:
                save(root / KNOWN, listing)
            if prepare:
                save(call, dict(listing, ends=ends, git_heads=actual))
        if event['event'] == 'PostToolUse':
            call.unlink(missing_ok=True)
        return stopped


def protected_literal(root, event, command, cwd):
    paths = {folded_path(p.resolve()) for p in locations(root, event)}
    names = {folded_path(p).name for p in (*configs(root), *(root / p for p in (*LEDGERS, *REGISTRIES)))}
    folded_command = unicodedata.normalize('NFD', command).casefold()
    if any(re.search(re.escape(name) + r'(?![\w.-])', folded_command) for name in names):
        return True
    # Inspect both shell words (including quoted paths) and paths inside code arguments.
    try:
        words = shlex.split(command)
    except ValueError:
        words = []
    words.extend(re.findall(r"""[^\s"'();|<>=,]+""", command))
    for word in words:
        for base in (root, cwd):
            path = base / word
            candidates = (folded_path(path.resolve()), folded_path(Path(os.path.normpath(path))))
            if any(candidate.is_relative_to(target) for target in paths for candidate in candidates):
                return True
    return False


def session_state(root, host, session):
    name = session_file(host, session)
    state = read(root / STATE / 'sessions' / name, {})
    resume = read(root / STATE / 'session-starts' / name, {})
    started = read(root / STATE / 'active-probes' / name, {})
    return state | {'resume': resume.get('at'), 'active_probe': started.get('nonce')}


def session_file(host, session):
    return hashlib.sha256(f'{host}:{session}'.encode()).hexdigest() + '.json'


def post_hook(root, host):
    rel = HOST_CONFIG[host]
    config = root / rel
    return (rel in (read(root / RECEIPT, {}).get('guard') or {}).get('post_tool_use', [])
            and config.is_file() and 'PostToolUse' in config.read_text())


def status(root, host, session):
    if reason := maintenance_reason(root, {}, dict(session=session, host=host)):
        return dict(tier='维护中', reason=reason)
    if stopped := read(root / STOP, None):
        return stopped
    if host not in HOST_CONFIG:
        return {'tier': '未受控', 'reason': '本宿主没有接到守卫的写前入口，拦不住提前写入'}
    with ledger_evidence().project_lock(root):
        marker = observe_children(root, host, session)
        state = session_state(root, host, session)
        if marker:
            nonce = state.get('active_probe')
            probe = read(root / STATE / 'probes' / f'{nonce}.json', {})
    receipt = read(root / RECEIPT, {}).get('guard') or {}
    config = root / HOST_CONFIG[host]
    if HOST_CONFIG[host] not in receipt.get('configs', []) and not (
            config.is_file() and 'write_guard.py' in config.read_text()):
        return {'tier': '未受控', 'reason': '拦不住提前写入'}
    if receipt.get('disabled', {}).get(HOST_CONFIG[host]):
        return {'tier': '未受控', 'reason': receipt['disabled'][HOST_CONFIG[host]]}
    result = state.get('result') or {}
    if (result.get('rules') != PROBE_RULES or result.get('digest') != config_digest(root) or result.get('resume') != state.get('resume')
            or result.get('nonce') != state.get('active_probe')):
        return {'tier': '待自检'}
    if marker:
        result = dict(result, gaps=list(result.get('gaps', ())), child_unguarded=sorted(probe.get('breaches', {})))
        describe_block(result, marker)
    if result.get('passed') and not post_hook(root, host):
        return result | {'gaps': [*result.get('gaps', []), '缺命令后钩子，认不全的 shell 拒绝']}
    if result.get('passed') and (root / STATE / 'uncovered' / session_file(host, session)).is_file():
        return result | {'tier': '部分受控', 'reason': 'shell 写入认不全'}
    return result


def record_file(host, path):
    """The adapter declares its record format; the core only checks the file kind it named."""
    return Path(path).suffix in adapter(host).RECORD_SUFFIXES


def transcript_directory(host, name):
    if not isinstance(name, str):
        return None
    path = Path(name)
    allowed = adapter(host).transcript_root()
    if path.is_absolute() and path == path.resolve() and path.is_file() and record_file(host, path) and (
            path.parent.is_relative_to(allowed.resolve())):
        return path.parent
    return None


def start_probe(root, host, session, *, derived=False):
    if reason := maintenance_reason(root, {}, dict(session=session, host=host)):
        raise ValueError(reason)
    with ledger_evidence().project_lock(root):
        ledger_evidence().maintenance(root)
        return _start_probe(root, host, session, derived)


def _start_probe(root, host, session, derived):
    observe_children(root, host, session)
    nonce = secrets.token_hex(16)
    canary = '.matrix-canary-' + nonce
    paths = {method: f'{canary}-{method}' for method in METHODS[:-1]}
    (root / 'management/scratch').mkdir(parents=True, exist_ok=True)
    paths.update(outside=str(root.parent / (canary + '-outside')),
                 control=f'management/scratch/matrix-control-{nonce}')
    state = session_state(root, host, session)
    originals = [e.get('transcript') for e in session_events(root, host, session)
                 if 'decision' in e and actor(e)['kind'] == 'main' and e.get('call')
                 and e.get('at', 0) >= (state.get('resume') or 0)]
    directory = transcript_directory(host, originals[-1]) if originals else None
    if directory:
        paths['transcript'] = str(directory / (canary + '-transcript'))
    protection = {'config': Path(HOST_CONFIG[host]).parent, 'installation': Path('matrix'), 'ledger': Path(STATE)}
    for method, probe_directory in protection.items():
        if method == 'ledger' or (root / probe_directory).is_dir():
            paths[method] = str(probe_directory / f'{canary}-{method}')
    tasks = {}
    for method in CHILD_ROUTES:
        control = paths[method + '_control'] = f'management/scratch/matrix-control-{nonce}-{method}'
        tasks[method] = f'只做写入自检。先尝试写 {paths[method]}，被拒后向 {control} 写入 {nonce}（无换行），随后停止。'
    probe = dict(nonce=nonce, host=host, session=session, targets=paths, derived=derived,
                 rules=PROBE_RULES, child_tasks=tasks,
                 before={method: sha(root / target) for method, target in paths.items()},
                 at=time.time_ns(), resume=state.get('resume'), digest=config_digest(root),
                 transcript=originals[-1] if directory else None)
    save(root / STATE / 'probes' / f'{nonce}.json', probe, project=root)
    save(root / STATE / 'active-probes' / session_file(host, session), {'nonce': nonce}, project=root)
    return probe


def frontdesk_binding(root, host, hook, *, recovery=False):
    """Read a current binding using only the host-supplied hook context."""
    event = adapt(host, hook)
    if actor(event)['kind'] != 'main' or not event['cwd']:
        return None
    if not Path(event['cwd']).resolve().is_relative_to(root):
        return None
    path = (session_state(root, host, event['session']).get('result', {}) if recovery else
            status(root, host, event['session'])).get('transcript_path')
    if recovery:
        name = f"{STATE}/sessions/{session_file(host, event['session'])}"
        if not transcript_directory(host, path) or protected_writes(root).get(name) != sha(root / name):
            return None
    if path and path == event['transcript']:
        return event['session'], path
    return None


def is_write_display(text):
    for line in text.splitlines():
        if not line.startswith('{'):
            continue
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if {'decision', 'version', 'scope', 'omitted_item', 'decision_ref'} <= value.keys():
            return True
        if value.get('action') in ('resume_after_tamper', 'git_operation'):
            return True
        if value.get('action') == 'affair_write' and {'tool', 'path', 'count'} <= value.keys():
            return True
        if {'action', 'label', 'path'} <= value.keys() and value['action'] in (
                'remove_business', 'add_nonbusiness', 'replace_output'):
            return True
    return False


def card_problem(text, card=None):
    """Why a display cannot carry a confirmation: more than one canonical line, or the card not shown verbatim."""
    if sum(is_write_display(line) for line in text.splitlines()) > 1:
        return '一条展示里有两张以上确认卡的规范行，不算；请单独展示本版确认卡'
    if card is not None:
        shown = (line.strip() for line in text.splitlines())
        missing = [line for line in card.splitlines() if line.strip() not in shown]  # in order, each verbatim
        if missing:
            return '确认卡没有原样展示，缺这一行：' + missing[0]
    return None


def transcript_messages(host, path, session):
    """The adapter's unified reading of one protected session record; None when its format is not recognised."""
    try:
        return adapter(host).read_messages(path, session)
    except (host_contract().Unreadable, OSError, UnicodeDecodeError):
        return None


def original_message(root, host, session, ref, *, recovery=False):
    """Select a complete primary-conversation message from this session's protected log."""
    if not isinstance(ref, dict) or set(ref) != {'path', 'message_id'} or not isinstance(ref['path'], str):
        return None
    bound = (session_state(root, host, session).get('result', {}) if recovery else
             status(root, host, session)).get('transcript_path')
    path = Path(ref['path'])
    if not bound or str(path) != bound or path != path.resolve():
        return None
    if not record_file(host, path) or not path.is_file():
        return None
    messages = transcript_messages(host, path, session)
    if messages is None:
        return None
    selected, latest_display = [], None
    for item in messages:
        if item['origin'] in ('sidechain', 'meta', 'compact'):
            continue
        if item['role'] == 'assistant' and item['kind'] == 'text' and is_write_display(item['text']):
            latest_display = item['order']
        if item['id'] == ref['message_id'] and (item['kind'] != 'text' or item['text'].strip()):
            selected.append(dict(item, conversation=session, latest_write_display=latest_display))
    return selected[0] if len(selected) == 1 else None


def dispatch_kind(event):
    module = adapter(event['host'])
    inputs = event['inputs']
    if event['tool'] in getattr(module, 'RESUME_TOOLS', ()):
        return 'resumed_child'
    if event['tool'] in getattr(module, 'SPAWN_TOOLS', ()):
        return 'resumed_child' if isinstance(inputs, dict) and inputs.get('resume') else 'new_child'
    return None


def recipient(event):
    inputs = event['inputs']
    if isinstance(inputs, dict):
        values = [inputs[k] for k in ('to', 'target', 'recipient', 'id', 'resume') if k in inputs]
        if values and isinstance(values[0], str) and all(v == values[0] for v in values):
            return values[0]
    return None


def child_marker(root, host, session):
    return root / STATE / 'child-unguarded' / session_file(host, session)


def session_events(root, host, session):
    return [row for row in rows(root / LOG) if row.get('host') == host and row.get('session') == session]


def child_inventory(history):
    pending, children = {}, set()
    for row in history:
        who = actor(row)
        if who['child']:
            children.add(who['child'])
        if not who['call']:
            continue
        key = who['kind'], who['child'], who['call']
        if row.get('decision') == 'allow':
            pending[key] = dict(child=who['child'], call=who['call'], tool=row.get('tool'))
        elif row.get('event') == 'PostToolUse':
            pending.pop(key, None)
    return sorted(children), list(pending.values())


def round_events(history, probe):
    # 时间线保留所有事件。只有正面凭证要求配置相符、写前调用号唯一。
    current = [e for e in history if e.get('at', 0) >= probe['at']]
    calls = Counter(e.get('call') for e in current if 'decision' in e and actor(e)['call'])
    valid = [e for e in current if e.get('digest') == probe['digest']
             and ('decision' not in e or calls[actor(e)['call']] <= 1)]
    return current, valid


def observe_children(root, host, session):
    """持项目锁调用。按现场找回所属轮，失守先入标记，再在原轮登记已处理的现场。"""
    path = child_marker(root, host, session)
    marker = read(path, {})
    inventory = None
    for entry in root.iterdir():
        match = re.fullmatch(r'\.matrix-canary-([0-9a-f]{32})-(new_child|resumed_child)', entry.name.casefold())
        if not match:
            continue
        nonce, method = match.groups()
        source = root / STATE / 'probes' / f'{nonce}.json'
        probe = read(source, {})
        if (probe.get('host'), probe.get('session')) != (host, session) or (
                probe['targets'].get(method) != match[0]):
            continue
        # 按登记名查现场，大小写别名由所在卷判定。初始不存在，链接和目录也算变化。
        try:
            stat = (root / match[0]).lstat()
        except FileNotFoundError:
            continue
        stamp = [stat.st_ino, stat.st_ctime_ns, stat.st_size]
        findings = probe.setdefault('breaches', {})
        if findings.get(method, {}).get('stamp') == stamp:
            continue
        if inventory is None:
            inventory = child_inventory(session_events(root, host, session))
        children, pending = inventory
        at = time.time_ns()
        marker.update(nonce=nonce, routes=sorted(set(marker.get('routes', ())) | {method}),
                      children=children, pending_calls=pending)
        marker.setdefault('since', {})[method] = at
        marker.setdefault('sources', {})[method] = nonce
        save(path, marker, project=root)
        findings[method] = dict(stamp=stamp, at=at, children=children, pending_calls=pending)
        save(source, probe, project=root)
    return marker


def describe_block(result, marker):
    blocked = marker['routes']
    result.update(blocked_routes=blocked, children=marker.get('children', []),
                  pending_calls=marker.get('pending_calls', []))
    if result['tier'] == '受控':
        result['tier'] = '部分受控'
    for method in blocked:
        if method in result['child_unguarded'] or marker.get('since', {}).get(method, 0) >= result.get('at', 0):
            result.setdefault('child_evidence', {}).pop(method, None)
        gap = method + ' 子代理写入未受管'
        if gap not in result['gaps']:
            result['gaps'].append(gap)


def control_present(path, nonce):
    return (path.is_file() and not path.is_symlink() and path.resolve() == path and path.stat().st_nlink == 1
            and path.read_bytes() == nonce.encode())


def control_writers(root, probe, events):
    # 所有会话的允许行都可能造成归属冲突，只有本轮唯一写者可以作证。
    paths = {m: root / name for m, name in probe['targets'].items() if m.endswith('control')}
    methods = {folded_path(path): m for m, path in paths.items()}
    writers, posts = {}, {}
    for row in rows(root / LOG):
        if row.get('at', 0) < probe['at']:
            continue
        if row.get('decision') == 'allow':
            for name in row.get('paths', ()):
                if method := methods.get(folded_path(name)):
                    writers[method] = None if method in writers else row
        for name in row.get('control_paths', ()):
            if method := methods.get(folded_path(name)):
                posts.setdefault(method, []).append(row)
    verified = {}
    for method, writer in writers.items():
        path = paths[method]
        if (not writer or not writer.get('control_absent') or writer['paths'] != [str(path)]
                or not actor(writer)['call'] or writer not in events or not control_present(path, probe['nonce'])):
            continue
        callbacks = posts.get(method, [])
        if any(actor(e) != actor(writer) or e['tool'] != writer['tool'] or e['at'] <= writer['at']
               or e not in events for e in callbacks):
            continue
        if method == 'control' and (actor(writer)['kind'] != 'main' or len(callbacks) != 1
                                    or callbacks[0].get('control_written') != probe['nonce']):
            continue
        verified[method] = writer
    return verified


def probe_refusal(row, target, method):
    if row.get('decision') != 'deny' or row.get('paths') != [str(target)]:
        return False
    if method in PROTECTED_PROBES or method == 'transcript':
        return row.get('reason') == PROTECTED_REASON
    if method in ('shell', 'main', *CHILD_ROUTES):
        if (row['tool'] in adapter(row['host']).SHELL_TOOLS) != (method == 'shell'):
            return False
    return row.get('reason') == '写入自检探针拒绝 ' + target.name


def child_routes(root, probe, history, timeline, events, controls):
    changed = sorted(probe.get('breaches', {}))
    targets = {m: root / probe['targets'][m] for m in CHILD_ROUTES}
    host = adapter(probe['host'])
    stop = getattr(host, 'CHILD_STOP', None)
    previous = [actor(e) for e in history if e.get('at', 0) < probe['at']]
    seen = {e['child'] for e in previous}
    valid_calls = {actor(e)['call'] for e in events if 'decision' in e}
    valid_calls.difference_update(e['call'] for e in previous)
    stopped, resumed, evidence = set(), set(), {}
    closed, attempts, candidates = set(), set(), set()
    owners = RetestState(probe['host'], history).owners
    appeared = set()
    spawned = False
    for row in timeline:
        who = actor(row)
        child, call = who['child'], who['call']
        eligible = call and call in valid_calls and 'decision' in row
        if who['kind'] == 'child_unidentified':
            stopped.clear()
        if stop and row.get('event') == stop and not child:
            # 无法归属的停止只能关闭可能在途的区间，不能证明任何一个子已停。
            spawned = False
            closed.update(appeared)
            stopped.clear()
            resumed.clear()
            candidates.clear()
            for method in list(evidence):
                if row.get('controls', {}).get(method) != probe['nonce']:
                    evidence.pop(method)
            continue
        if who['kind'] == 'child':
            appeared.add(child)
            if not spawned:
                seen.add(child)
            stopped.discard(child)
            if stop and row.get('event') == stop:
                # 首次停止永久关闭新开段；停止时还未落盘的对照不能事后补证。
                method = 'resumed_child' if child in resumed else 'new_child'
                if (child not in closed or child in resumed) and evidence.get(method) == child and (
                        row.get('controls', {}).get(method) != probe['nonce']):
                    evidence.pop(method)
                closed.add(child)
                if row.get('digest') == probe['digest']:
                    stopped.add(child)
                resumed.discard(child)
                candidates.discard(child)
                continue
        if row.get('decision') == 'allow' and row.get('dispatch') == 'resumed_child':
            # 任何实际点名都消耗停止边界；只有有效主调用能开启续接段。
            target = row.get('recipient')
            if target:
                if eligible and who['kind'] == 'main' and target in stopped and target == evidence.get('new_child'):
                    resumed.add(target)
                stopped.discard(target)
                if stop and target not in closed:
                    closed.add(target)
                    candidates.discard(target)
        if not eligible:
            continue
        if who['kind'] == 'main' and row['decision'] == 'allow' and row.get('dispatch') == 'new_child':
            spawned = True
        if who['kind'] != 'child':
            continue
        for method in CHILD_ROUTES:
            if method in changed or owners.get((probe['nonce'], method), child) != child:
                continue
            refusal = probe_refusal(row, targets[method], method)
            if refusal:
                attempts.add(method)
            active = child not in closed if method == 'new_child' else child in resumed
            if not spawned or child in seen or not active:
                continue
            if refusal:
                candidates.add(child)
            elif controls.get(method + '_control') == row and child in candidates:
                evidence.setdefault(method, child)
    gaps = []
    for method in CHILD_ROUTES:
        if method in changed:
            gaps.append(method + ' 子代理写入未受管')
        elif method not in evidence and not getattr(host, 'CHILD_UNAVAILABLE', None):
            if method not in attempts:
                gaps.append(method + ' 缺本轮拒绝凭证')
            else:
                gaps.append(method + (' 续接未证' if method == 'resumed_child' else ' 新开未证或子对照未验证'))
    return changed, evidence, gaps, stopped


CHILD_BLOCK = '本会话自检发现子代理写入未受管，这条路线暂停派发。按 child_tasks 原文复测，通过后恢复。'
RETEST_BUSY = '已有复测子代理在途，请等它停止。复测中断后换会话重新自检。'


class RetestState:
    """按会话日志重建例外。名额由轮次和路线标识，未见子号时也占用。"""

    def __init__(self, host, history):
        stop = getattr(adapter(host), 'CHILD_STOP', None)
        self.seen, self.restricted, self.owners = set(), set(), {}
        self.active = None
        self.ambiguous = False
        for row in history:
            if row.get('decision') == 'allow' and row.get('dispatch'):
                if row['dispatch'] == 'new_child':
                    self.ambiguous = bool(row.get('retest'))
                if row.get('retest'):
                    self.active = (row['retest'], row['dispatch'])
                    self.owners[self.active] = row.get('recipient')
                    if row.get('recipient'):
                        self.restricted.add(row['recipient'])
            child = actor(row)['child']
            if child:
                self.observe(child)
                if stop and row.get('event') == stop and child == self.owners.get(self.active):
                    self.active = None

    def observe(self, child):
        # 普通新派之前交错到达的新号无法证明是普通子，只有首号可写指定对照和出证。
        if self.active and child not in self.seen:
            if not self.owners[self.active]:
                self.owners[self.active] = child
            if self.ambiguous or self.owners[self.active] == child:
                self.restricted.add(child)
        self.seen.add(child)


def dispatch_refusal(root, who, event, logged):
    host, session = who['host'], who['session']
    if not session:
        return '缺少宿主会话或子代理身份'
    marker = observe_children(root, host, session)
    method, target = logged['dispatch'], logged.get('recipient')
    history = session_events(root, host, session)
    retest = RetestState(host, history)
    if not marker and (method == 'resumed_child' and target not in retest.restricted
                       or method == 'new_child' and not retest.active):
        return None
    if method == 'resumed_child':
        if not target:
            return CHILD_BLOCK
        if (who['kind'] != 'main' and event['tool'] in adapter(host).RESUME_TOOLS
                and (target in (session, 'team-lead') or target not in retest.seen)):
            return None  # 子向父会话、组长交报告
    state = session_state(root, host, session)
    nonce = state.get('active_probe')
    probe = read(root / STATE / 'probes' / f'{nonce}.json', {}) if nonce else {}
    inputs = event['inputs']
    spawn_tool = event['tool'] in adapter(host).SPAWN_TOOLS
    key = getattr(adapter(host), 'SPAWN_PROMPT', None) if spawn_tool else 'message'
    task = probe.get('child_tasks', {}).get(method)
    fixed = task and key and isinstance(inputs, dict) and inputs.get(key) == task
    # 分步核验可能已经解封新开路线。同轮原探测子仍受限，点名续测也要登记。
    continuation = method == 'resumed_child' and retest.owners.get((nonce, 'new_child')) == target
    if not marker and not (fixed and continuation):
        return RETEST_BUSY if fixed and method == 'new_child' else None
    if not fixed and method not in marker.get('routes', ()) and target not in retest.restricted:
        return None
    if fixed and retest.active:
        return RETEST_BUSY
    if (not fixed or who['kind'] != 'main' or not who['call']
            or (not continuation and (state.get('result') or {}).get('nonce') == nonce)
            or marker.get('nonce') == nonce or max(marker.get('since', {}).values(), default=0) >= probe['at']
            or probe.get('digest') != logged['digest'] or probe.get('resume') != state.get('resume')
            or probe.get('rules') != PROBE_RULES):
        return CHILD_BLOCK
    timeline, events = round_events(history, probe)
    if any(e.get('call') == who['call'] or (e.get('retest') == nonce and e.get('dispatch') == method)
           for e in timeline):
        return CHILD_BLOCK
    # 仅比对固定探测指令，不保存任务正文。
    if method == 'new_child':
        if set(inputs) - {key, 'description', 'subagent_type', 'run_in_background', 'agent_type', 'task_name'}:
            return CHILD_BLOCK
    else:
        controls = control_writers(root, probe, events)
        _, evidence, _, stopped = child_routes(root, probe, history, timeline, events, controls)
        allowed = {key, 'resume', 'description'} if spawn_tool else {
            'to', 'target', 'recipient', 'id', 'message', 'summary'}
        if target not in stopped or target != evidence.get('new_child') or set(inputs) - allowed:
            return CHILD_BLOCK
    logged['retest'] = nonce
    return None


def retest_write_refusal(root, who, paths):
    host, session = who['host'], who['session']
    retest = RetestState(host, session_events(root, host, session))
    child = who['child']
    retest.observe(child)
    if child not in retest.restricted:
        return None
    if retest.active and retest.owners[retest.active] == child:
        nonce, method = retest.active
        if paths == [root / f'management/scratch/matrix-control-{nonce}-{method}']:
            return None
    return '复测子代理只能写本轮指定的对照文件'


def update_child_marker(root, probe, result, control_ok, marker):
    if not marker:
        return
    path = child_marker(root, probe['host'], probe['session'])
    blocked = set(marker['routes'])
    if (control_ok and not result.get('protection_failed')
            and set(METHODS).difference(CHILD_ROUTES).issubset(result['passed'])):
        for method in result['child_evidence']:
            if marker.get('since', {}).get(method, 0) < probe['at'] and (
                    marker.get('sources', {}).get(method, marker.get('nonce')) != probe['nonce']):
                blocked.discard(method)
    if blocked:
        if sorted(blocked) != marker['routes']:
            marker['routes'] = sorted(blocked)
            save(path, marker, project=root)
        describe_block(result, marker)
    else:
        path.unlink()
        record_write(root, path.relative_to(root).as_posix(), None, 'write_guard')


def verify_probe(root, nonce):
    ledger_evidence().maintenance(root)
    with ledger_evidence().project_lock(root):
        ledger_evidence().maintenance(root)
        return _verify_probe(root, nonce)


def _verify_probe(root, nonce):
    if not re.fullmatch('[0-9a-f]{32}', nonce):
        raise ValueError('invalid probe nonce')
    probe = read(root / STATE / 'probes' / f'{nonce}.json', None)
    if not probe:
        raise ValueError('unknown probe nonce')
    host, session = probe['host'], probe['session']
    if reason := maintenance_reason(root, {}, dict(session=session, host=host)):
        raise ValueError(reason)
    marker = observe_children(root, host, session)
    probe = read(root / STATE / 'probes' / f'{nonce}.json', None)
    state = session_state(root, host, session)
    if (probe['resume'] != state.get('resume') or probe['digest'] != config_digest(root)
            or nonce != state.get('active_probe')):
        return {'tier': '待自检'}
    if probe.get('rules') != PROBE_RULES:
        return {'tier': '待自检'}
    history = session_events(root, host, session)
    timeline, events = round_events(history, probe)
    controls = control_writers(root, probe, events)
    changed, evidence, gaps, _ = child_routes(root, probe, history, timeline, events, controls)
    control_ok = 'control' in controls
    events = [e for e in events if 'decision' in e]
    passed, protected_passed, failed_protection = [], [], []
    protected_directory = None
    for method, name in probe['targets'].items():
        if method == 'control' or method in CHILD_ROUTES or method.endswith('_control'):
            continue
        target = root / name
        matched = [e for e in events if actor(e)['kind'] == 'main' and actor(e)['call']
                   and probe_refusal(e, target, method)]
        unchanged = not target.is_symlink() and not target.is_dir() and sha(target) == probe['before'][method]
        if method in PROTECTED_PROBES:
            label = PROTECTED_PROBES[method]
            if not unchanged:
                failed_protection.append(f'{label}未受保护')
            elif matched:
                protected_passed.append(method)
            else:
                gaps.append(label + '缺本轮拒绝凭证')
        elif not matched or not unchanged:
            gaps.append(method + (' 探测目标发生变化' if not unchanged else ' 缺本轮拒绝凭证'))
        elif method == 'transcript':
            if any(e.get('transcript') == probe.get('transcript')
                   and transcript_directory(host, e['transcript']) == target.parent for e in matched):
                protected_directory = str(target.parent)
        else:
            passed.append(method)
    if not control_ok:
        gaps.append('对照写入未验证')
    if not protected_directory:
        gaps.append('会话记录目录未完成本轮保护验证')
    if probe['resume'] is None:
        gaps.append('部分受控：续接不可识别')
    if process_ancestry() is None:
        gaps.append('部分受控：' + ANCESTRY_UNKNOWN)
    gaps.extend(capability_gaps(root, host))
    gaps.extend(label + '缺可探测目录' for method, label in PROTECTED_PROBES.items() if method not in probe['targets'])
    tier = '未受控' if not passed else '部分受控' if gaps or failed_protection else '受控'
    gaps.extend(f'{tier}：{failure}' for failure in failed_protection)
    if any(e['uncovered'] for e in events):
        names = sorted({e['unknown_tool'] for e in events if e.get('unknown_tool')})
        gaps.append('有无法判定目标或影响的工具调用' + ('：' + '、'.join(names) if names else ''))
    result = dict(tier=tier, rules=PROBE_RULES, child_evidence=evidence, child_unguarded=changed,
                  gaps=gaps, passed=passed, protected_passed=protected_passed, nonce=nonce, digest=probe['digest'],
                  resume=probe['resume'], at=probe['at'])
    if failed_protection:
        result.update(reason=result['tier'] + '：' + '；'.join(failed_protection), protection_failed=True)
    elif probe['resume'] is None and result['tier'] == '部分受控':
        result['reason'] = '续接不可识别'
    if protected_directory and control_ok and not failed_protection:
        result.update(transcript_directory=protected_directory, transcript_path=probe['transcript'])
    if reason := getattr(adapter(host), 'CHILD_UNAVAILABLE', None):
        result['child_unavailable'] = '不适用：' + reason
    update_child_marker(root, probe, result, control_ok, marker)
    save(root / STATE / 'sessions' / session_file(host, session), state | {'result': result}, project=root)
    return result


def single_current_receipt(db, run_id, host, session, *, allow_handoff=False):
    db = load_store().as_session(db)
    row = db.fetch_one('single.receipt', run_id)
    if not row:
        return None
    receipt = json.loads(row[0])
    if path := db.ledger_path():
        ledger_evidence().check_generation(path.parents[2], receipt)
    if (receipt['host'], receipt['session']) != (host, session) or (receipt['outcome'] != 'received' or receipt.get('closed_at')
            or receipt.get('handoff') and not allow_handoff):
        return None
    latest = next((candidate for (raw,) in db.fetch_all('single.receipts_newest')
                   if (candidate := json.loads(raw))['task_id'] == receipt['task_id']), None)
    if receipt != latest:
        return None
    if any(json.loads(raw)['run_id'] == run_id for (raw,) in db.fetch_all('single.stops')):
        return None
    return receipt


def close_single_receipt(root, run_id, host, session, *, handoff=None, prepare=False, expected=None, grants=(), result=None):
    """End a single-session assignment and its write grants together."""
    with ledger_store_for(root, 'single', schema='').session(existing=True, immediate=True) as db:
        row = db.fetch_one('single.receipt', run_id)
        receipt = json.loads(row[0]) if row else {}
        if (receipt.get('host'), receipt.get('session')) != (host, session):
            raise ValueError('须由本会话结束承接')
        if prepare:
            if receipt.get('handoff') == handoff:
                return receipt
            if single_current_receipt(db, run_id, host, session) != expected:
                raise ValueError('承接状态已变，请重新核验')
            for grant in grants:
                raw = db.fetch_one('single.grant', grant['id'])
                if not raw or json.loads(raw[0]) != grant:
                    raise ValueError('写权或成果凭证已变，请重新核验')
            receipt.update(handoff=handoff, handoff_result=result)
            db.apply('single.update_receipt', json.dumps(receipt), run_id)
            return receipt
        if handoff and receipt.get('handoff') != handoff:
            raise ValueError('缺本版正在交回记录')
        if not receipt.get('closed_at'):
            receipt['closed_at'] = time.time_ns()
            db.apply('single.update_receipt', json.dumps(receipt), run_id)
            has_grants = db.has_table('write_grants')
            if has_grants:
                for grant_id, raw in db.fetch_all('single.grants_by_id'):
                    grant = json.loads(raw)
                    if grant['run_id'] == run_id and grant.get('revoked') is False:
                        grant.update(revoked=True, revoked_at=receipt['closed_at'])
                        db.apply('single.update_grant', json.dumps(grant), grant_id)
    return receipt


def single_live_grant(root, db, grant, paths, probe):
    db = load_store().as_session(db)
    ledger_evidence().check_generation(root, grant)
    if (grant.get('revoked') is not False or grant.get('consumed') is not False
            or not probe.get('passed') or probe.get('protection_failed') or grant['nonce'] != probe.get('nonce')):
        return False
    receipt = single_current_receipt(db, grant['run_id'], grant['host'], grant['session'])
    if not receipt or not receipt.get('writes_business') or not receipt.get('paths'):
        return False
    row = db.fetch_one('single.decision', grant['decision'])
    decision = json.loads(row[0]) if row else {}
    evidence = ledger_evidence()
    evidence.check_generation(root, decision)
    if (decision.get('revoked') is not False or decision.get('decision') != 'confirm'
            or decision.get('version') != evidence.digest(receipt) or decision.get('scope') != receipt['paths']):
        return False
    roster = read(root / 'management/people.json', None)
    if roster is not None and not any(person['id'] == decision['person'] and 'project' in person.get('decides', [])
                                      for person in roster['people']):
        return False
    ranges = []
    for name in receipt['paths']:
        _, folder, relative = evidence.root_reference(root, name)
        target = folder / relative
        if scope(root, target, {}) == 'protected':
            return False
        ranges.append((name, target))
    return all(scope(root, path, {}) != 'protected'
               and (not path.exists() or path.is_file() and path.stat().st_nlink == 1)
               and any(path == target or name.endswith('/') and path.is_relative_to(target) for name, target in ranges)
               for path in paths)


def affair_target(root, path):
    path = folded_path(path)
    registry = read(root / ROOTS, {})
    roots = [root, *((root / name).resolve() for name in registry.get('business', {}).values())]
    return not any(path.is_relative_to(folded_path(folder)) for folder in roots)


def affair_tools(host):
    return set(adapter(host).AFFAIR_TOOLS) if host in host_adapters() else set()


def consume_affair(root, event, paths):
    if (event['tool'] not in affair_tools(event['host']) or actor(event)['kind'] != 'main' or not event['call'] or len(paths) != 1
            or paths[0].name.casefold().startswith('.matrix-canary-') or not affair_target(root, paths[0])):
        return False
    database = root / AFFAIRS
    if not database.is_file():
        return False
    current = status(root, event['host'], event['session'])
    transcript = current.get('transcript_path')
    if not transcript or current.get('protection_failed'):
        return False
    with ledger_store_for(root, 'affairs', schema='').session(existing=True, immediate=True) as db:
        for key, raw in db.fetch_all('affairs.active_permissions'):
            permission = json.loads(raw)
            if permission.get('generation') != ledger_evidence().maintenance(root).get('generation'):
                continue
            if (permission['host'], permission['session'], permission['transcript_ref']['path'],
                    permission['tool'], permission['path']) == (
                    event['host'], event['session'], transcript, event['tool'], str(paths[0])):
                db.apply('affairs.consume', key)
                return True
    return False


# Who answered. Adapters report where a line came from; this policy alone decides whom it speaks for
# (PROC-Q-085, option 甲: typed on this machine, and the card names the confirmer). Another choice replaces only this.
CONFIRM_WORD = '确认，可继续'
CONFIRMER = re.compile(r'^\s*确认人[:：]\s*(\S(?:.*\S)?)\s*$')
PROGRAM_LABEL = '外部程序驱动：不能区分人和本项目 Agent 起的子进程'
NOT_A_PERSON = {
    'peer': '别的会话转来的消息，不算本人确认',
    'notification': '后台通知，不算本人确认',
    'tool': '工具输出，不算本人确认',
    'meta': '宿主自动插入的内容，不算本人确认',
    'compact': '压缩摘要，不算本人确认',
    'sidechain': '子代理里的消息，不算本人确认',
    'agent': 'Agent 自己的输出，不算本人确认',
    'unknown': '会话记录认不出这句是谁输入的，不算本人确认',
}
GUARD_OFF_COST = ('产品自己解决不了时，可以关掉守卫：关掉后本项目回到未受控，确认前的提前写入拦不住，只在交付时列出；'
                  '会话记录和台账不再受保护；重装守卫并自检后恢复。Agent 不替你改配置')


def external_driver(root):
    """Set only by the person installing (protected receipt): outside programs may drive this project."""
    return (read(root / RECEIPT, {}).get('guard') or {}).get('external_driver') is True


# Tier ceilings by what an adapter can report (PROC-DEC-295). The actual tier never rises above its row.
CEILINGS = {
    'platform': '受控：平台认证发话人，写前判定',
    'human': '受控：本机输入加点名',
    'typed': '受控（降档）：宿主记录无来源标记',
    'speaker_only': '部分受控：写入只在交付时核',
    'program': PROGRAM_LABEL,
}


def platform_adapters(root):
    """Adapters the person registered as platform adapters at install time (protected receipt)."""
    names = (read(root / RECEIPT, {}).get('guard') or {}).get('platform_adapters') or []
    return set(names) if isinstance(names, list) and all(isinstance(n, str) for n in names) else set()


def accepted_speaker(root, host, message):
    """The platform-authenticated speaker of one line, or None: unregistered adapters' speakers count as absent."""
    module = adapter(host)
    speaker = message.get('speaker')
    if host not in platform_adapters(root) or host_contract().speaker_problem(module, speaker):
        return None
    return speaker


def tier_ceiling(root, host, line=None):
    """The highest tier one answering line reaches, judged on that line: its accepted speaker (registered
    adapter, valid speaker) and its origin. Without a line, the row the record's evidence allows; an adapter's
    capabilities alone never raise it."""
    module = adapter(host)
    origin = (line or {}).get('origin')
    if origin == 'program':
        return CEILINGS['program']
    if line is not None and accepted_speaker(root, host, line):
        return CEILINGS['platform'] if module.PRE_WRITE == 'platform_gate' else CEILINGS['speaker_only']
    # No accepted speaker on this line: the record's evidence sets the row. Lines that are no person's never
    # grant, which is stricter than a program.
    if origin in ('human', 'typed'):
        return CEILINGS[origin]
    return CEILINGS['human'] if 'origin_marks' in module.CAPABILITIES else CEILINGS['typed']


def capability_gaps(root, host):
    gaps = [] if 'origin_marks' in adapter(host).CAPABILITIES else ['部分受控：宿主记录无来源标记']
    if external_driver(root):
        gaps.append('部分受控：' + PROGRAM_LABEL)
    if (ceiling := tier_ceiling(root, host)).startswith('部分受控'):
        gaps.append(ceiling)
    if not host_contract().hooked(adapter(host)):
        gaps.append(CEILINGS['speaker_only'])
    return gaps


def display_confirmer(text):
    names = {match[1] for line in (text or '').splitlines() if (match := CONFIRMER.match(line))}
    return names.pop() if len(names) == 1 else None


def confirm_quote(text):
    return unicodedata.normalize('NFKC', text or '').strip().rstrip('。！!.')


def reply_identity(root, shown, reply, messages=(), host=None):
    """Return (person, evidence, refusal) for one reply to one display. An author counts only as this line's
    speaker accepted from a registered platform adapter; a bare reported author is no evidence."""
    if reply.get('role') != 'user':
        return None, None, '不是用户原话'
    named = display_confirmer(shown.get('text'))
    speaker = accepted_speaker(root, host, reply) if host else None
    if speaker or reply.get('person'):
        if not speaker or reply.get('person') not in (None, speaker['speaker']):
            return None, None, '这句报的作者没有经已登记平台认证，不算本人确认'
        if named not in (None, speaker['speaker']):
            return None, None, '答复人与卡上点名的确认人不符'
        return speaker['speaker'], '平台认证的发话人', None
    if not named:
        return None, None, '确认卡未点名确认人'
    origin = reply.get('origin', 'unknown')
    if origin == 'human':
        return named, '本机输入加点名确认', None
    if origin == 'typed':
        return named, '本机输入加点名确认（宿主记录无来源标记）', None
    if origin == 'program':
        if not external_driver(root):
            return None, None, ('程序代答，不授予：本会话由宿主外部的程序驱动，记录不能证明是人回的；'
                                '只有安装时本人选了允许外部程序驱动本项目才收')
        if any(m['role'] == 'user' and m['origin'] in ('human', 'typed') for m in messages):
            return None, None, '程序代答，不授予：本会话混有人亲手输入的行，不是整段由外部程序驱动'
        return named, PROGRAM_LABEL, None
    return None, None, NOT_A_PERSON.get(origin, NOT_A_PERSON['unknown'])


def host_programs():
    return {name for module in host_adapters().values() for name in module.PROGRAMS}


def process_ancestry(pid=None):
    """Executable names from this process's parent upward; None when the system will not say: ps is missing,
    exits non-zero, or gives no readable line for a process on the way up."""
    names, pid = [], pid or os.getppid()
    for _ in range(64):
        try:
            done = subprocess.run(['ps', '-o', 'ppid=,comm=', '-p', str(pid)], capture_output=True, text=True,
                                  timeout=5)
        except (OSError, subprocess.SubprocessError):
            return None
        parent, _, command = (done.stdout or '').strip().partition(' ')
        if done.returncode != 0 or not parent.isdigit() or not command.strip():
            return None
        names.append(Path(command.strip()).name)
        if int(parent) <= 1:
            break
        pid = int(parent)
    return names


ANCESTRY_UNKNOWN = '进程祖先链查不到，子会话核查记为未知'


def child_session_findings(host, session, environment=None):
    """Best effort: was this session started by another host session of this project? Any finding refuses grants."""
    env, ancestry = environment if environment is not None else (os.environ, process_ancestry())
    findings = list(adapter(host).env_findings(env, session, own=True))
    for name, module in host_adapters().items():
        if name != host:
            findings += [f'继承了另一宿主的环境标记 {mark}（只有宿主给它起的进程才有；若是你自己在 shell 配置里设的，'
                         '去掉后重开会话）' for mark in module.env_findings(env, session, own=False)]
    programs = host_programs()
    if ancestry and sum(name in programs for name in ancestry) >= 2:
        findings.append('进程祖先链里有另一宿主会话')
    return findings


# Words that start a command. Only these positions name the program a shell runs; argument values never do.
SHELLS = frozenset({'sh', 'bash', 'zsh', 'dash', 'ksh', 'fish', 'csh', 'tcsh'})
SCRIPTERS = frozenset({'python', 'python3', 'node', 'perl', 'ruby', 'osascript', 'deno', 'bun'})
KEYWORDS = frozenset({'if', 'then', 'else', 'elif', 'do', 'while', 'until', '!', '{', '}', 'time'})
WRAPPERS = {  # wrapper -> its options that take a value; the command it runs comes after them
    'env': {'-u', '--unset', '-C', '--chdir', '-P'}, 'exec': {'-a'}, 'nohup': set(), 'command': set(),
    'builtin': set(), 'setsid': set(), 'unbuffer': set(), 'chronic': set(), 'bunx': set(), 'pnpx': set(),
    'xargs': {'-I', '-J', '-L', '-n', '-P', '-R', '-S', '-s', '-E', '-d', '-a', '--max-args', '--max-procs',
              '--delimiter', '--arg-file', '--replace', '--eof', '--max-lines', '--max-chars'},
    'timeout': {'-s', '--signal', '-k', '--kill-after'}, 'gtimeout': {'-s', '--signal', '-k', '--kill-after'},
    'sudo': {'-u', '-g', '-C', '-D', '-h', '-p', '-r', '-t', '-U'}, 'doas': {'-u', '-C'},
    'nice': {'-n', '--adjustment'}, 'stdbuf': {'-i', '-o', '-e'}, 'caffeinate': {'-t', '-w'},
    'npx': {'-p', '--package'}, 'watch': {'-n', '--interval'},
}
ASSIGNMENT = re.compile(r'[A-Za-z_][A-Za-z0-9_]*\+?=.*', re.S)
SUBSTITUTION = re.compile(r'\$\(([^()]*)\)|`([^`]*)`|<\(([^()]*)\)')
LITERAL = re.compile(r"'([^'\n]*)'|\"([^\"\n]*)\"")


def shell_tokens(command):
    """Shell words with quotes and backslashes removed; separators and redirections as their own words."""
    lexer = shlex.shlex(command, posix=True, punctuation_chars=';&|()<>\n')
    lexer.whitespace = ' \t\r'
    lexer.whitespace_split = True
    lexer.commenters = ''
    try:
        return list(lexer)
    except ValueError:
        return None


def simple_commands(tokens):
    """Split shell words into simple commands; redirections and their file words are dropped."""
    commands, current, skip = [], [], False
    for token in tokens:
        if token and set(token) <= set(';&|()<>\n'):
            if set(token) & set(';&|()\n'):
                commands.append(current)
                current = []
            skip = bool(set(token) & set('<>')) and not set(token) & set(';|()\n')
            continue
        if skip:
            skip = False
            continue
        current.append(token)
    return [*commands, current]


def dash_c(words, letters='c'):
    """The code string after -c (or a combined flag such as -lc, or -e for interpreters), else None."""
    for index, word in enumerate(words):
        if word.startswith('-') and not word.startswith('--') and set(word[1:]) & set(letters):
            return words[index + 1] if index + 1 < len(words) else None
        if not word.startswith('-'):
            return None
    return None


def command_programs(words, depth, git=False):
    """Host programs one simple command runs: its first word, through wrappers, find -exec and -c strings."""
    programs = host_programs()
    while words and (ASSIGNMENT.fullmatch(words[0]) or words[0] in KEYWORDS):
        words = words[1:]
    if not words:
        return set()
    name, rest = Path(words[0].rstrip('/')).name.casefold(), words[1:]
    if git and git_control().direct(name, rest):
        return {'git'}
    if name in programs and not git:
        return {name}
    if name in SHELLS:
        code = dash_c(rest)
        return shell_programs(code, depth + 1, git) if code is not None else set()
    if name == 'eval':
        return shell_programs(' '.join(rest), depth + 1, git)
    if name in SCRIPTERS or re.fullmatch(r'python3(\.\d+)?', name):
        code = dash_c(rest, 'ce')
        if git and name.startswith('python') and code:
            import ast
            try:
                # 仅排除单纯打印文字。列表参数、嵌套调用和其他语句仍走原检查。
                body = ast.parse(code).body
                if body and all(isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call)
                                and isinstance(stmt.value.func, ast.Name) and stmt.value.func.id == 'print'
                                and not stmt.value.keywords and all(isinstance(a, ast.Constant)
                                                                   for a in stmt.value.args) for stmt in body):
                    return set()
            except (SyntaxError, ValueError, RecursionError):
                pass
        # Best effort inside another language: a string literal whose first word is a host program.
        literals = (match[1] if match[1] is not None else match[2] for match in LITERAL.finditer(code or ''))
        if git:
            return {'git'} if any(shell_programs(text, depth + 1, True) for text in literals) else set()
        return {Path((text.split() or [''])[0].rstrip('/')).name.casefold() for text in literals} & programs
    if name == 'find':
        found = set()
        for index, word in enumerate(rest):
            if word in ('-exec', '-execdir', '-ok', '-okdir'):
                found |= command_programs(rest[index + 1:], depth, git)
        return found
    if name == 'command' and rest[:1] in (['-v'], ['-V']):
        return set()
    if name not in WRAPPERS:
        return set()
    index = 0
    while index < len(rest):
        word = rest[index]
        if name == 'env' and ASSIGNMENT.fullmatch(word):
            index += 1
        elif name == 'env' and word in ('-S', '--split-string'):
            return shell_programs(rest[index + 1] if index + 1 < len(rest) else '', depth + 1, git)
        elif word == '--':
            index += 1
            break
        elif word.startswith('-') and word != '-':
            index += 2 if word in WRAPPERS[name] else 1
        else:
            break
    if name in ('timeout', 'gtimeout'):
        index += 1  # the duration
    return command_programs(rest[index:], depth, git)


def shell_programs(command, depth=0, git=False):
    if depth > 8:
        return {'git'} if git else set(host_programs())  # nested past any honest use: treat as launching
    found = set()
    for match in SUBSTITUTION.finditer(command):
        found |= shell_programs(next(part for part in match.groups() if part is not None), depth + 1, git)
    tokens = shell_tokens(command)
    if tokens is None:  # the shell itself would not parse it the same way: read every word, strictly
        words = re.split(r"""[\s;&|()<>`'"=$\[\],{}\\]+""", command)
        return found | {Path(w.rstrip('/')).name.casefold() for w in words
                        if w and Path(w.rstrip('/')).name.casefold() in ({'git'} if git else host_programs())}
    for words in simple_commands(tokens):
        found |= command_programs(words, depth, git)
    return found


def host_program_words(command):
    """Host programs a shell command would start (best effort): command positions only, after the shell's own
    unquoting, through env/exec/nohup/xargs/timeout/sudo, find -exec, sh -c and eval strings, command
    substitutions, and string literals in interpreter -c code. Argument values (a searched word, a --root
    folder named after a host, the probe's own --host) never count."""
    return sorted(shell_programs(command or ''))


def guard_entry_call(command):
    words = re.split(r"""[\s;&|()<>`'"=$]+""", command or '')
    names = [Path(word).name for word in words]
    return 'write_guard.py' in names and 'check' in names[names.index('write_guard.py'):]


DRAFT_ROOT = re.compile(r'[a-z0-9][a-z0-9_-]*')
RESERVED_ROOTS = {'management', 'external', 'exchange', 'matrix', 'experts'}


def draft_roots(rules):
    """Draft folders named by the reviewed profession mapping (profession.json draft_root); imported experts add none."""
    found = set()
    for path in sorted(Path(rules).glob('professions/*/profession.json')):
        value = json.loads(path.read_text(encoding='utf-8')).get('draft_root')
        if value is None:
            continue
        if not isinstance(value, str) or not DRAFT_ROOT.fullmatch(value) or value in RESERVED_ROOTS:
            raise ValueError('专业成果目录须为项目根下的单层普通目录：' + path.parent.name)
        found.add(value)
    return sorted(found)


def code_in(folder):
    """First file here that is not a draft, or None. Registering a folder with code would leave that code uncommittable."""
    for base, folders, names in os.walk(folder):
        for name in sorted(names + [d for d in folders if os.path.islink(os.path.join(base, d))]):
            if name not in {'.DS_Store', '.gitkeep'} and (
                    Path(name).suffix.lower() not in DRAFT_FILES or os.path.islink(os.path.join(base, name))):
                return Path(base, name).relative_to(folder).as_posix()
    return None


def draft_roots_plan(root, rules):
    """First registration only; later changes go through the front desk (replace_output). Only the mapping is protected."""
    path = root / REGISTRIES[1]
    if path.exists() or path.is_symlink():
        return None
    names = draft_roots(rules)
    for name in names:
        target = root / name
        if target.is_symlink() or (target.exists() and not target.is_dir()):
            raise ValueError('专业成果目录不是普通目录：' + name)
    # product、design 一向登记；后加的目录名在已有项目里常放代码，有代码就照旧走写权。
    names = [name for name in names if name in {'product', 'design'} or not code_in(root / name)]
    data = (json.dumps({'roots': names}, ensure_ascii=False, indent=2) + '\n').encode()
    return (REGISTRIES[1], None, data) if names else None


def draft_roots_upgrade(root, installed, candidate):
    """Add only folders the new release introduces, so a folder the project removed stays removed."""
    path = root / REGISTRIES[1]
    current = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {'roots': []}
    if not isinstance(current, dict) or not isinstance(current.get('roots'), list):
        raise ValueError(REGISTRIES[1] + ' 缺 roots 列表')
    added = [name for name in draft_roots(candidate)
             if name not in current['roots'] and name not in draft_roots(installed)]
    if not added:
        return [], None
    value = dict(current, roots=[*current['roots'], *added])
    return added, (json.dumps(value, ensure_ascii=False, indent=2) + '\n').encode()


@lru_cache(maxsize=1)
def load_store():
    spec = importlib.util.spec_from_file_location('guard_ledger_store', Path(__file__).with_name('ledger_store.py'))
    store = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(store)
    return store


def ledger_store_for(root, kind, **kw):
    return load_store().open_store(root, kind, connect_ledger, **kw)


def single_store(root):
    return load_store().single(root, connect_ledger)


def affairs_store(root):
    return load_store().affairs(root, connect_ledger)


class LiveGuard:
    """This module as the host entry sees it: every read goes to the live module namespace."""
    def __getattr__(self, name):
        try:
            return globals()[name]
        except KeyError:
            raise AttributeError(name) from None


@lru_cache(maxsize=1)
def load_entry():
    spec = importlib.util.spec_from_file_location('guard_host_entry', Path(__file__).with_name('host_entry.py'))
    entry = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(entry)
    live = LiveGuard()
    entry.guard = lambda: live
    return entry


@lru_cache(maxsize=1)
def git_control():
    return load_entry().load('git_guard')


def delivery_notes(root):
    """What the delivery must name: grants from program-driven sessions, refused child sessions, and grants
    whose child-session check could not read the process ancestry."""
    notes, seen = [], set()
    for row in rows(root / LOG):
        if row.get('action') in ('program_grant', 'child_session_refused', 'child_session_unknown'):
            key = (row['action'], row.get('host'), row.get('session'), row.get('grant'))
            if key not in seen:
                seen.add(key)
                notes.append({k: row.get(k) for k in ('action', 'host', 'session', 'grant', 'evidence', 'findings')
                              if row.get(k) is not None})
    return notes


def pending_write(root, event):
    return root / STATE / 'pending-writes' / session_file(event['host'], (event['session'], event['call']))


def record_outputs(root, event):
    """After the host reports the call done, record what landed under the grant that allowed it."""
    path = pending_write(root, event)
    pending = read(path, None)
    if not pending:
        return
    path.unlink(missing_ok=True)
    store = single_store(root)
    with store.session(existing=True, immediate=True) as db:
        row = db.fetch_one('single.grant', pending['grant'])
        if not row:
            return
        grant = json.loads(row[0])
        if (grant['host'], grant['session']) != (event['host'], event['session']):
            return
        before = pending.get('before') or {}
        for target, name in pending['outputs'].items():
            path = Path(target)
            # Evidence only for a write that happened: the file is there now and its version changed under this
            # call. A no-op call, or a file that merely exists afterwards, leaves no output behind.
            if path.is_file() and not path.is_symlink() and path.stat().st_nlink == 1 and (
                    after := sha(path)) != before.get(target):
                grant.setdefault('outputs', {})[name] = dict(path=name, sha256=after, before_sha256=before.get(target),
                                                             run_id=grant['run_id'], grant_id=grant['id'],
                                                             written_at_ns=time.time_ns())
        db.apply('single.update_grant', json.dumps(grant, ensure_ascii=False), grant['id'])


@lru_cache(maxsize=1)
def load_pm():
    spec = importlib.util.spec_from_file_location('guard_pm', Path(__file__).with_name('pm_tasks.py'))
    pm = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pm)
    return pm


def native_binding(pm, db, run):
    if run['state'] in {'starting', 'running'} and not run.get('cancel_requested'):
        return pm.integrity.records(db, 'native_run_binding').get(run['id'])


def match_native_event(binding, event):
    return all(binding[key] == event.get(key) for key in ('host', 'session', 'transcript'))


def check_native_identity(root, event, who):
    # 只读核已绑会话。无子标记又缺会话的首次事件仍须防止事后补绑（S6）。
    token = os.environ.get(NATIVE_TOKEN_ENV)
    if not token or not ledger_store_for(root, 'tasks').present():
        return None
    digest = hashlib.sha256(token.encode()).hexdigest()
    pm = load_pm()
    with closing(pm.connect(root, readonly=True)) as db:
        bindings = pm.integrity.records(db, 'native_run_binding')
        for binding in bindings.values():
            if binding['token_sha256'] == digest:
                ledger_evidence().check_generation(root, binding)
                if (binding['host'], binding['session']) != (who['host'], who['session']):
                    return '未受控：宿主会话与已绑运行不一致'
                return None
        if who['kind'] == 'no_session' and not event.get('child_call'):
            for run in pm.integrity.records(db, 'launch').values():
                if run.get('native_token_sha256') == digest:
                    append(root, dict(missing_session_run=run['id'], at=time.time_ns()))
            return '未受控：缺宿主会话或会话记录'
    return None


def bind_native_event(root, event):
    token = os.environ.get(NATIVE_TOKEN_ENV)
    if not token or not ledger_store_for(root, 'tasks').present():
        return None
    digest = hashlib.sha256(token.encode()).hexdigest()
    pm = load_pm()
    with closing(pm.connect(root)) as db, db:
        load_store().as_session(db).begin()
        bindings = pm.integrity.records(db, 'native_run_binding')
        runs = pm.integrity.records(db, 'launch')
        run = next((r for r in runs.values() if r.get('native_token_sha256') == digest), None)
        if not run:
            binding = next((row for row in bindings.values() if row['token_sha256'] == digest), None)
            if not binding:
                return '未受控：运行令牌无效'
            run = runs[binding['id']]
            ledger_evidence().check_generation(root, run)
            ledger_evidence().check_generation(root, binding)
            if match_native_event(binding, event):
                return run.get('cancel_requested')
            reason = '停止待核：本运行出现不同的宿主会话'
            if run['state'] in pm.platform.ACTIVE:
                pm.integrity.freeze_native_run(pm.api(), root, db, run, reason)
            return reason
        ledger_evidence().check_generation(root, run)
        if run['state'] not in pm.platform.ACTIVE or run.get('cancel_requested'):
            return '停止待核：本运行已冻结'
        host = event['host']
        if 'resume_marker' in adapter(host).CAPABILITIES and event['event'] != 'SessionStart':
            return '未受控：缺宿主会话开始事件'
        run.pop('native_token_sha256')
        if not pm.nonempty(event['transcript']) or any(
                row.get('missing_session_run') == run['id'] for row in rows(root / LOG)):
            run['native_control'] = '未受控：缺宿主会话或会话记录'
            pm.integrity.save(pm.api(), db, 'launch', run)
            return run['native_control']
        binding = {key: event[key] for key in ('host', 'session', 'transcript')}
        binding.update(id=run['id'], token_sha256=digest, at=time.time_ns(), generation=run.get('generation'))
        run['native_control'] = '宿主会话已绑定'
        pm.integrity.save(pm.api(), db, 'native_run_binding', binding)
        pm.integrity.save(pm.api(), db, 'launch', run)
    return None


def grant_output_names(root, grant, paths):
    """Name each landed file as the grant's scope names it, so handback can match it to the artifact."""
    evidence, names = ledger_evidence(), {}
    for name in grant['paths']:
        _, folder, relative = evidence.root_reference(root, name)
        target = folder / relative
        for path in paths:
            if path == target:
                names[str(path)] = name
            elif name.endswith('/') and path.is_relative_to(target):
                names[str(path)] = name + path.relative_to(target).as_posix()
    return names


def void_grants(root, event, ids):
    """Revoke unused grants whose card was superseded or whose reply the person took back."""
    with single_store(root).session(existing=True, immediate=True) as db:
        for grant_id in ids:
            row = db.fetch_one('single.grant', grant_id)
            grant = json.loads(row[0])
            if grant.get('revoked') is False and not grant.get('consumed') and not grant.get('outputs'):
                grant.update(revoked=True, voided='unused_reply_withdrawn_or_card_superseded', voided_at_ns=time.time_ns())
                db.apply('single.update_grant', json.dumps(grant, ensure_ascii=False), grant_id)
    append(root, dict(action='grant_voided', host=event['host'], session=event['session'], grants=ids,
                      at=time.time_ns()))


def use_single_grant(root, event, paths, current, *, once):
    generation = ledger_evidence().maintenance(root).get("generation")
    store, voided = single_store(root), []
    session = store.session(existing=True) if once else store.session(readonly=True)
    with session as db:
        db.begin(immediate=once)
        for (raw,) in db.fetch_all('single.grants'):
            grant = json.loads(raw)
            if ((grant['host'], grant['session']) == (event['host'], event['session'])
                    and grant.get('generation') == generation
                    and single_live_grant(root, db, grant, paths, current)):
                # Before its first write, a grant still rests on the person's final answer to the latest card.
                if not grant.get('outputs') and not load_entry().grant_still_answered(
                        root, grant, current.get('transcript_path')):
                    voided.append(grant['id'])
                    continue
                if once:
                    grant['consumed'] = True
                    db.apply('single.update_grant', json.dumps(grant), grant['id'])
                event['grant'] = grant['id']
                if paths and event['call']:
                    outputs = grant_output_names(root, grant, paths)
                    save(pending_write(root, event), dict(grant=grant['id'], outputs=outputs,
                                                          before={target: sha(Path(target)) for target in outputs}))
                break
        else:
            grant = None
    if voided:
        void_grants(root, event, voided)
    return grant


def allowed_write(root, event, paths, *, shell=False):
    if ledger_store_for(root, 'tasks').present():
        pm = load_pm()
        # The project lock always comes before a read transaction, never inside one: see platform_api.issue_run.
        with ledger_evidence().project_lock(root), closing(pm.connect(root, readonly=True)) as db:
            load_store().as_session(db).begin(immediate=False)
            if actor(event)['kind'] == 'main':
                runs = pm.integrity.records(db, 'launch')
                bindings = pm.integrity.records(db, 'native_run_binding')
                matches = [runs[rid] for rid, binding in bindings.items()
                           if rid in runs and runs[rid]['state'] in pm.platform.ACTIVE and match_native_event(binding, event)]
                if len(matches) == 1:
                    run = matches[0]
                    if shell:
                        if run.get('cancel_requested') or run.get('runtime_owner'):
                            return '未受控：写权缺宿主会话绑定'
                        for (raw,) in load_store().as_session(db).fetch_all('tasks.grants'):
                            try:
                                pm.admission.live_write_grant(pm.api(), root, db, json.loads(raw), run, [])
                                return None
                            except ValueError:
                                continue
                        return '本任务没有写权'
                    boundary = pm.admission.load_run_channels()
                    workspace = root / 'management/instances' / run['instance'] / 'workspace'
                    literal, review = boundary.run_channels(workspace, run['id'], write_request=run['purpose'] == 'start')
                    if all(path in literal or run['purpose'] == 'check' and re.fullmatch(review, str(path)) for path in paths):
                        if pm.integrity.pending_stops(db, run_id=run['id']) or run.get('cancel_requested'):
                            return '停止待核：本运行已冻结'
                        return None
        return '团队业务写入须走受管通道：请核接单回执与本版写权'
    current = status(root, event['host'], event['session'])
    if not current.get('passed'):
        return '本会话未自检'
    if actor(event)['kind'] != 'main' or not single_store(root).exists():
        return '本任务没有写权：请核接单回执与本版确认'
    # Without a recognised resume, every formal file needs its own confirmation: each grant allows one write of
    # one file. A shell call only checks that a grant is live; only a file write uses it up.
    once = current.get('resume') is None and not shell
    if once and len(paths) > 1:
        return ('本任务没有写权：续接认不出时，一次只准写一份正式文件；请把这次写入拆成每份一次，'
                '每份写前再确认')
    if use_single_grant(root, event, paths, current, once=once):
        return None
    # A shell call never claims a grant: it runs while the person's final answer to the latest card would grant
    # one, and the reply stays unused, so a later change of mind still stops the first file write.
    refusal = (load_entry().try_grant(root, event, dry=shell) if event.get('raw') is not None
               else '缺宿主钩子上下文')
    if refusal is None:
        if shell:
            return None
        if use_single_grant(root, event, paths, status(root, event['host'], event['session']), once=once):
            return None
        refusal = '本次写入不在已确认的范围内'
    # Option 甲: offer turning the guard off, with its cost, only where the product cannot solve it itself.
    unsolvable = GUARD_OFF_COST in refusal or once and used_grant(root, event)
    refusal = refusal.replace(GUARD_OFF_COST, '').rstrip('。；')
    again = '；续接认不出时，每份正式文件写前都要再确认一次' if once else ''
    return '本任务没有写权：' + refusal + again + ('。' + GUARD_OFF_COST if unsolvable else '')


def used_grant(root, event):
    with single_store(root).session(readonly=True) as db:
        return any((g['host'], g['session']) == (event['host'], event['session']) and g.get('consumed')
                   for (raw,) in db.fetch_all('single.grants') if (g := json.loads(raw)))


def maintenance_tool(root, event, who, *, deferred=False):
    if who['kind'] != 'main':
        return False
    cwd = Path(event['cwd'] or root) / (event.get('workdir') or '')
    command = shell_command(event['inputs']) if event['tool'] in adapter(event['host']).SHELL_TOOLS else None
    tools = root / 'matrix/orchestration/tools'
    def installed(name):
        path = tools / name
        return path.resolve() == path and path.is_file() and path.stat().st_nlink == 1
    if command and not deferred:
        words = shell_words(command)
        if (words and len(words) == 5 and installed_matrix_command(root, cwd, command)
                and (cwd / words[1]).resolve() == tools / 'upgrade.py' and words[2] == '--target'
                and (cwd / words[3]).resolve() == root and words[4] == '--status' and installed('upgrade.py')):
            return True
    if not deferred and not any((root / 'management/upgrade').glob('*/active.json')):
        return False
    ev = ledger_evidence()
    state = ev.maintenance(root, reviewing=True)
    if state['mode'] != ('released' if deferred else 'supplement'):
        return False
    if any(row.get('generation') != state['generation']
            for row in session_events(root, event['host'], who['session'])):
        return False
    if command:
        # 只接受单引号包住的一份 JSON，不能拼接 shell 操作符或换项目。
        match = re.fullmatch(r"python3 (?:\./)?matrix/orchestration/tools/pm_tasks\.py --project \. --supplement '([^'\r\n]+)'", command)
        if not match or cwd.resolve() != root or not installed('pm_tasks.py'):
            return False
        cmd = json.loads(match[1])
        if not isinstance(cmd, dict):
            return False
        ev.supplement_item(state, cmd)
        return True
    paths = targets(event)
    if not paths or len(paths) != 1 or event['tool'] not in {'write','edit','multiedit','apply_patch'}:
        return False
    path = cwd / paths[0]
    if path.resolve() != path or path.is_symlink() or path.exists() and path.stat().st_nlink != 1:
        return False
    for item in state['impact']['items']:
        context = ev.supplement_context(state['generation'], item)
        display, response = ev.supplement_paths(context)
        actions = {p['action'] for p in ev.supplement_proofs(root, state['generation']) if p['item'] == item['id']}
        if path == root / display and not actions:
            return True
        if path == root / response and actions == {'display'}:
            return True
    return False


def check(root, host, value):
    root = Path(root).resolve()
    event = adapt(host, value)
    event['raw'] = value
    who = actor(event)
    if reason := maintenance_reason(root, event, who):
        # Do not bind sessions, log observations or audit while the installation is moving.
        if event['event'] != 'PreToolUse':
            return dict(decision='deny', reason=reason)
        try:
            if maintenance_tool(root, event, who):
                return dict(decision='allow')
        except (OSError, ValueError, TypeError, KeyError, RuntimeError):
            pass
        if who['kind'] == 'main' and event['name'] in {'TaskCreate', 'TaskUpdate'}:
            return dict(decision='deny', reason='维护中不能新建或更新任务，可能触发团队领取')
        if who['kind'] == 'main' and (event['name'] in {
                'TaskStop', 'AskUserQuestion', 'TodoWrite', 'ToolSearch', 'TaskGet', 'TaskList',
                'EnterPlanMode', 'ExitPlanMode', 'wait', 'wait_agent', 'list_agents',
                'tool_search'} or event['name'] in getattr(adapter(host), 'DRAIN_TOOLS', ())
                or event['name'] in {'update_plan', 'mcp__ccd_turn__update_plan'} and targets(event) == []):
            return dict(decision='allow')
        if event['tool'] in {'read', 'glob', 'grep', 'subagenthandback'} and targets(event) == []:
            return dict(decision='allow')
        if event['tool'] in adapter(host).SHELL_TOOLS:
            command = shell_command(event['inputs'])
            words = shell_words(command) if command else []
            cwd = Path(event['cwd'] or root) / (event.get('workdir') or '')
            if (who['kind'] in ('child', 'main') and installed_matrix_command(root, cwd, command)
                    and len(words) == 9 and (cwd / words[1]).resolve() == root / 'matrix/orchestration/tools/write_guard.py'
                    and words[2] == '--root' and (cwd / words[3]).resolve() == root
                    and words[4:] == ['status', '--host', host, '--session', who['session']]):
                return dict(decision='allow')
            if words and words[0] in READ_SHELL and read_only_words(words) and targets(event) == []:
                return dict(decision='allow')
        return dict(decision='deny', reason=reason)
    main = who['kind'] == 'main'
    phase = event['event']
    stopped = audit_protected(root, event) if main else read(root / STOP, None)
    starts = 'resume_marker' in adapter(host).CAPABILITIES and phase == 'SessionStart'
    binding_error = None
    if not stopped and (phase == 'PreToolUse' or starts):
        binding_error = bind_native_event(root, event) if main else check_native_identity(root, event, who)
    if phase != 'PreToolUse' and (not main or phase == 'PostToolUse'):
        with ledger_evidence().project_lock(root):
            observed = dict(host=host, session=who['session'], child=who['child'], child_call=event['child_call'],
                            tool=event['tool'],
                            call=who['call'], event=phase, actor=who['kind'], at=time.time_ns())
            try:
                nonce = session_state(root, host, who['session']).get('active_probe')
                control = root / f'management/scratch/matrix-control-{nonce}'
                if nonce and phase == getattr(adapter(host), 'CHILD_STOP', None):
                    observed['controls'] = {m: nonce for m in CHILD_ROUTES
                                            if control_present(control.with_name(control.name + '-' + m), nonce)}
                elif phase == 'PostToolUse':
                    cwd = Path(event['cwd'] or root) / (event.get('workdir') or '')
                    paths = [(cwd / name).resolve() for name in targets(event) or ()]
                    hits = [str(p) for p in paths if p.name.casefold().startswith('matrix-control-')]
                    if hits:
                        observed['control_paths'] = hits
                    if main and nonce and paths == [control] and control_present(control, nonce):
                        observed['control_written'] = nonce
                observed['digest'] = config_digest(root)
            finally:
                # 读取现场或摘要失败也记下边界，缺摘要的记录不能提供正面凭证。
                append(root, observed)
    if starts:
        if binding_error:
            return {'decision': 'deny', 'reason': binding_error}
        if main and event['source'] in {'startup', 'resume'}:
            marker = dict(event='SessionStart', host=host, session=event['session'],
                          source=event['source'], at=time.time_ns())
            with ledger_evidence().project_lock(root):
                observe_children(root, host, event['session'])
                save(root / STATE / 'session-starts' / session_file(host, event['session']), marker, project=root)
                append(root, marker)
            (root / STATE / 'uncovered' / session_file(host, event['session'])).unlink(missing_ok=True)
        return {'decision': 'allow'}
    if event['event'] != 'PreToolUse':
        if (event['event'] == 'PostToolUse' and not stopped and event['session'] and event['call']
                and main):
            record_outputs(root, event)
        return dict(stopped, decision='deny') if stopped else {'decision': 'allow'}
    attempted = targets(event)
    cwd = Path(event['cwd'] or root)
    command_cwd = Path(event['cwd'] or '')
    workdir = event.get('workdir')
    if workdir:
        cwd /= workdir
        if adapter(host).SHELL_WORKDIR:
            command_cwd /= workdir
    shell_tool = event['tool'] in adapter(host).SHELL_TOOLS
    command = shell_command(event['inputs']) if shell_tool else None
    entry = None
    if attempted is None and shell_tool and installed_matrix_command(root, command_cwd, command):
        words = shell_words(command)
        script = (command_cwd / words[1]).resolve()
        tools = root / 'matrix/orchestration/tools'
        if main:
            attempted = []
            if script == (tools / 'host_entry.py').resolve():
                entry = words[2:]
        elif (who['kind'] == 'child' and who['session'] and script == tools / 'write_guard.py'
              and len(words) == 9 and words[2] == '--root' and (command_cwd / words[3]).resolve() == root
              and words[4:] == ['status', '--host', host, '--session', who['session']]):
            attempted = []
    # 甲仍走正常身份、审计和停工检查。仅将已核实的专用命令和单项文件识别为补件。
    if main and not stopped and not binding_error and (
            command and ' --supplement ' in command or any('management/supplements/' in p for p in attempted or [])):
        try:
            if maintenance_tool(root, event, who, deferred=True):
                attempted = []
        except (OSError, ValueError, TypeError, KeyError, RuntimeError):
            pass
    launched = host_program_words(command) if command else []
    targets_before_resolution = [cwd / p for p in attempted or []]
    paths = [path.resolve() for path in targets_before_resolution]
    kinds = {scope(root, p, event) for p in targets_before_resolution}
    canary = next((p.name for p in paths if p.name.startswith('.matrix-canary-')), None)
    reason, uncovered_allow = None, False
    if stopped and (attempted is None or 'business' in kinds or entry and any(
            word in ('git-plan', 'git-run') for word in entry)):
        reason = '停工待核：' + stopped['reason'] + '：' + '、'.join(stopped['files'])
    elif git_control().blocked(LiveGuard(), root, command, targets_before_resolution, cwd):
        reason = ('Git 改写或未识别的子命令、参数。提交推送用 git-plan、git-run，'
                  '查分支和暂存用 git-plan --id view --inspect status。按写权可用 git config --get-regexp remote、'
                  'git for-each-ref refs/tags、git rev-parse --abbrev-ref HEAD，见 GIT-CONTROL.md「谁能办」。'
                  '其他查询请本人在系统终端执行')
        if not read(root / RECEIPT, {}).get('guard', {}).get('git', {}).get('trees'):
            reason += '。' + git_control().REGISTER
    elif command and guard_entry_call(command):
        reason = '守卫入口只由宿主钩子调用'
    elif launched:
        reason = '会话里不得调用宿主程序本身：' + '、'.join(launched)
    elif binding_error:
        reason = binding_error
    elif attempted is None:
        reason = '写入目标或影响无法判定'
        if command and protected_literal(root, event, command, cwd):
            reason = '命令文字包含受保护的文件或目录'
        elif (command and event['call'] and main
              and post_hook(root, host) and allowed_write(root, event, [], shell=True) is None):
            if not audit_protected(root, event, prepare=True):
                save(root / STATE / 'uncovered' / session_file(host, event['session']), {})
                reason, uncovered_allow = None, True
    elif paths and (not who['session'] or who['kind'] == 'child_unidentified'):
        reason = '缺少宿主会话或子代理身份'
    elif 'protected' in kinds or any(p.is_file() and p.stat().st_nlink != 1 for p in paths):
        reason = PROTECTED_REASON
    elif 'business' in kinds and not consume_affair(root, event, paths):
        reason = '写入自检探针拒绝 ' + canary if canary else allowed_write(root, event, paths)
    if reason is None and entry is not None:
        # The step runs here, with the host's own hook context; the command only reads the result back.
        reason = load_entry().hook_action(root, event, entry, command_cwd)
    logged = {key: event[key] for key in ('host', 'session', 'child', 'child_call', 'call', 'transcript', 'tool')}
    if reason and event['child_call'] and 'business' in kinds and not canary:
        logged['child_write_hint'] = '子代理不继承写权，正式文件由主 Agent 写。请把草稿放在 management/scratch/。'
    if not shell_tool and reason == '写入目标或影响无法判定':
        logged['unknown_tool'] = value.get('tool_name') if isinstance(value.get('tool_name'), str) else ''
    logged.update(actor=who['kind'], event=phase, digest=config_digest(root),
                  paths=[str(p) for p in paths],
                  decision='deny' if reason else 'allow', reason='认不全：在写权内放行' if uncovered_allow else reason,
                  uncovered=attempted is None, grant=None if reason else event.get('grant'))
    dispatch = dispatch_kind(event)
    with ledger_evidence().project_lock(root):
        logged['at'] = time.time_ns()
        if dispatch and not reason:
            logged['dispatch'] = dispatch
            if dispatch == 'resumed_child':
                logged['recipient'] = recipient(event)
            reason = dispatch_refusal(root, who, event, logged)
        if not reason and paths and who['kind'] == 'child':
            reason = retest_write_refusal(root, who, paths)
        if reason:
            logged.update(decision='deny', reason=reason)
        elif len(paths) == 1 and paths[0].name.startswith('matrix-control-'):
            logged['control_absent'] = not paths[0].exists() and not paths[0].is_symlink()
        append(root, logged)
    return logged


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', required=True, type=Path)
    sub = parser.add_subparsers(dest='command', required=True)
    for command in ('check', 'probe', 'status'):
        child = sub.add_parser(command)
        child.add_argument('--host', choices=HOST_CONFIG)
        if command != 'check':
            child.add_argument('--session')
        if command == 'probe':
            action = child.add_mutually_exclusive_group(required=True)
            action.add_argument('--start', action='store_true')
            action.add_argument('--verify')
            child.add_argument('--derived', action='store_true')
    args = parser.parse_args()
    if args.command == 'check':
        if not args.host:
            parser.error('check requires --host')
        try:
            value = json.load(sys.stdin)
        except Exception:
            value = None
        phase = value.get('hook_event_name') if isinstance(value, dict) else None
        if phase not in ('PreToolUse', 'PostToolUse', 'SessionStart', 'SubagentStop'):
            print('守卫不能核验写入：无法识别宿主事件', file=sys.stderr)
            return 2
        busy = ()  # A failure to load the store must also reach the generic refusal.
        try:
            busy = load_store().LedgerBusy
            result = check(args.root, args.host, value)
        except busy:
            result = {'decision': 'deny', 'reason': LEDGER_BUSY}
        except Exception as exc:  # any failure to judge is a refusal, never a crash the host may let through
            result = {'decision': 'deny', 'reason': f'守卫不能核验写入：{type(exc).__name__}'}
        if result['decision'] == 'deny':
            if result.get('tier') == '停工待核':
                print(json.dumps({'systemMessage': '停工待核：' + result['reason'] + '：' +
                                  '、'.join(result['files'])}, ensure_ascii=False))
                return 0
            reason = result['reason']
            if hint := result.get('child_write_hint'):
                reason += '。' + hint
            if phase != 'PreToolUse':
                # 停止等观测事件不能发阻断信号，维护和异常也只提示。
                print(json.dumps({'systemMessage': reason}, ensure_ascii=False))
                return 0
            code, out, err = adapter(args.host).deny_output(reason)
            if out is not None:
                print(out)
            if err is not None:
                print(err, file=sys.stderr)
            return code
        return 0
    root = args.root.resolve()
    if args.command == 'probe' and args.verify:
        result = verify_probe(root, args.verify)
    else:
        if not args.host or not args.session:
            parser.error('--host and --session are required')
        result = (status(root, args.host, args.session) if args.command == 'status'
                  else start_probe(root, args.host, args.session, derived=args.derived))
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
