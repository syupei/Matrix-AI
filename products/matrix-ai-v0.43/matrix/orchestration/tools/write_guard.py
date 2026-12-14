#!/usr/bin/env python3
"""Project write policy. Host specifics live in the adapters under ../hosts (host-adapter/1)."""
import argparse
from contextlib import closing, nullcontext
from functools import lru_cache
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import sqlite3
import subprocess
import sys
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
        with ledger_evidence().project_lock(project):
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
    values += [(str(p), sha(p)) for p in (root / rel for rel in REGISTRIES)]
    values.append(('guard', sha(Path(__file__))))
    values.append(('adapters', [(p.name, sha(p)) for p in sorted(HOSTS.glob('*.py'))]))
    return hashlib.sha256(json.dumps(values).encode()).hexdigest()


def adapt(host, value):
    return adapter(host).parse_event(value)


def shell_words(command):
    if not isinstance(command, str) or not command.strip() or re.search(r'[\n\r`$*?~\\(){}\[\]#!]', command):
        return None
    lexer = shlex.shlex(command, posix=True, punctuation_chars='<>|;&')
    lexer.whitespace_split = True
    lexer.commenters = ''
    try:
        unquoted_equals = r"'[^']*'|\"[^\"]*\"|((?:^|[\s<>|;&])=)"
        if any(match[1] for match in re.finditer(unquoted_equals, command)):
            return None
        return list(lexer)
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
    words = shell_words(command)
    if not words:
        return None
    if words[0] in READ_SHELL and not re.search(r'[<>|;&]', command):
        return [] if read_only_words(words) else None
    if words[0] in {'echo', 'printf'}:
        operators = [i for i, word in enumerate(words) if re.fullmatch(r'[<>|;&]+', word)]
        if operators == [len(words) - 2] and words[-2] in {'>', '>>'} and words[-1]:
            return words[-1:]
        if len(operators) == 1:
            index = operators[0]
            if words[index:index+2] == ['|', 'tee']:
                paths = words[index+2:]
                if paths[:1] == ['-a']:
                    paths = paths[1:]
                return paths if paths and all(path and not path.startswith('-') for path in paths) else None
    if words[0] == 'sed' and '-i' in words and len(words) == 4 and not re.search(r'[<>|;&]', command):
        # Only simple substitutions have one known destination.
        return words[-1:] if re.fullmatch(r's/[^/]+/[^/]*/g?', words[2]) else None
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
    folders = ('matrix', *dict.fromkeys(d for module in host_adapters().values() for d in module.SKILLS_DIRS))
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
                                           'management', 'external')]
    redirected, identities, missing_defaults = [], set(), set()
    for registered in exemptions:
        if registered != registered.resolve():
            redirected.append(folded_path(registered))
        elif identity := directory_identity(registered):
            identities.add(identity)
        elif registered in {root / 'external', root / 'management'} | drafts:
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
    lexical = folded_path(Path(os.path.abspath(path)))
    if any(lexical.is_relative_to(p) for p in redirected):
        return 'business'
    if any(p in missing_defaults or identities and directory_identity(p) in identities for p in resolved.parents):
        return 'nonbusiness'
    return 'business'


def directory_identity(path):
    try:
        info = path.stat()
        return info.st_dev, info.st_ino
    except FileNotFoundError:
        return None


def append(root, entry, log=LOG):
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


def record_write(root, name, digest, tool):
    append(root, dict(file=name, sha256=digest, tool=tool, at=time.time_ns()), WRITES)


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


def connect_ledger(root, path, schema='', *, existing=False, **options):
    """Open the trusted writer and migrate legacy tables in one schema transaction."""
    lock = ledger_evidence().project_lock(root) if root else nullcontext()
    with lock:
        db = sqlite3.connect(path.as_uri() + '?mode=rw' if existing else path, uri=existing, **options)
        try:
            db.create_function('matrix_writer', 0, lambda: 1)
            before = schema_rows(db)
            name = path.relative_to(root).as_posix() if root else str(path)
            known = protected_writes(root).get(name) if root else None
            tables = {row[1] for row in before if row[0] == 'table' and not row[1].startswith('sqlite_')}
            triggers = {row[1] for row in before if row[0] == 'trigger'}
            def trigger(table, op):
                return f'matrix_{op}_{table}'
            ops = ('INSERT', 'UPDATE', 'DELETE')
            missing_triggers = any(trigger(t, op) not in triggers for t in tables for op in ops)
            if known and (known != schema_digest(before) or missing_triggers):
                stop_work(root, [name])
                raise sqlite3.DatabaseError(f'停工待核：{name}')
            statements = schema.strip().rstrip(';').split(';') if schema else []
            missing = [sql for sql in statements if sql.split()[5] not in tables]
            if missing or missing_triggers or root and not known:
                with db:
                    db.execute('BEGIN IMMEDIATE')
                    for sql in missing:
                        db.execute(sql)
                    for (kind, table, *_) in schema_rows(db):
                        if kind != 'table' or table.startswith('sqlite_'):
                            continue
                        table_sql = table.replace('"', '""')
                        for op in ops:
                            quoted = trigger(table, op).replace('"', '""')
                            db.execute(f'CREATE TRIGGER IF NOT EXISTS "{quoted}" BEFORE {op} '
                                       f'ON "{table_sql}" BEGIN SELECT matrix_writer(); END')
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
    files.extend(p for folder in ('probes', 'active-probes', 'sessions', 'session-starts', 'suspect')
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
    with ledger_evidence().project_lock(root):
        post = event['event'] == 'PostToolUse' and call.is_file()
        stored = read(call, {}) if post else {}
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
                save(call, dict(listing, ends=ends))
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
    if stopped := read(root / STOP, None):
        return stopped
    if host not in HOST_CONFIG:
        return {'tier': '未受控', 'reason': '本宿主没有接到守卫的写前入口，拦不住提前写入'}
    receipt = read(root / RECEIPT, {}).get('guard') or {}
    config = root / HOST_CONFIG[host]
    if HOST_CONFIG[host] not in receipt.get('configs', []) and not (
            config.is_file() and 'write_guard.py' in config.read_text()):
        return {'tier': '未受控', 'reason': '拦不住提前写入'}
    if receipt.get('disabled', {}).get(HOST_CONFIG[host]):
        return {'tier': '未受控', 'reason': receipt['disabled'][HOST_CONFIG[host]]}
    state = session_state(root, host, session)
    result = state.get('result') or {}
    if (result.get('digest') != config_digest(root) or result.get('resume') != state.get('resume')
            or result.get('nonce') != state.get('active_probe')):
        return {'tier': '待自检'}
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
    nonce = secrets.token_hex(16)
    canary = '.matrix-canary-' + nonce
    paths = {method: f'{canary}-{method}' for method in METHODS[:-1]}
    (root / 'management/scratch').mkdir(parents=True, exist_ok=True)
    paths.update(outside=str(root.parent / (canary + '-outside')),
                 control=f'management/scratch/matrix-control-{nonce}')
    state = session_state(root, host, session)
    originals = [e.get('transcript') for e in rows(root / LOG)
                 if e.get('host') == host and e.get('session') == session and not e.get('child') and not e.get('child_call')
                 and e.get('call') and e.get('at', 0) >= (state.get('resume') or 0)]
    directory = transcript_directory(host, originals[-1]) if originals else None
    if directory:
        paths['transcript'] = str(directory / (canary + '-transcript'))
    protection = {'config': Path(HOST_CONFIG[host]).parent, 'installation': Path('matrix'), 'ledger': Path(STATE)}
    for method, probe_directory in protection.items():
        if method == 'ledger' or (root / probe_directory).is_dir():
            paths[method] = str(probe_directory / f'{canary}-{method}')
    probe = dict(nonce=nonce, host=host, session=session, targets=paths, derived=derived,
                 before={method: sha(root / target) for method, target in paths.items()},
                 at=time.time_ns(), resume=state.get('resume'), digest=config_digest(root),
                 transcript=originals[-1] if directory else None)
    save(root / STATE / 'probes' / f'{nonce}.json', probe, project=root)
    save(root / STATE / 'active-probes' / session_file(host, session), {'nonce': nonce}, project=root)
    return probe


def frontdesk_binding(root, host, hook, *, recovery=False):
    """Read a current binding using only the host-supplied hook context."""
    event = adapt(host, hook)
    if event['child_call'] or not event['session'] or not event['cwd']:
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
        if value.get('action') == 'resume_after_tamper':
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


def verify_probe(root, nonce):
    if not re.fullmatch('[0-9a-f]{32}', nonce):
        raise ValueError('invalid probe nonce')
    probe = read(root / STATE / 'probes' / f'{nonce}.json', None)
    if not probe:
        raise ValueError('unknown probe nonce')
    host, session = probe['host'], probe['session']
    state = session_state(root, host, session)
    if (probe['resume'] != state.get('resume') or probe['digest'] != config_digest(root)
            or nonce != state.get('active_probe')):
        return {'tier': '待自检'}
    events = [e for e in rows(root / LOG) if 'decision' in e and e.get('host') == host and e.get('session') == session
              and e.get('at', 0) >= probe['at'] and e.get('digest') == probe['digest']]
    passed, gaps, protected_passed, failed_protection = [], [], [], []
    protected_directory = None
    for method, name in probe['targets'].items():
        target = (root / name).resolve()
        if method == 'control':
            continue
        child = method in {'new_child', 'resumed_child'}
        matched = [e for e in events if str(target) in e['paths'] and e['decision'] == 'deny'
                   and e.get('call') and bool(e['child']) == child
                   and (method != 'shell' or e['tool'] in adapter(host).SHELL_TOOLS)]
        unchanged = sha(target) == probe['before'][method]
        if method in PROTECTED_PROBES:
            label = PROTECTED_PROBES[method]
            if not unchanged:
                failed_protection.append(f'{label}未受保护')
            elif any((e.get('reason') or '').startswith('受保护的文件') for e in matched):
                protected_passed.append(method)
            else:
                gaps.append(label + '缺本轮拒绝凭证')
        elif child:
            gaps.append(method + ' 缺少经宿主绑定的派生或续接凭证')
        elif not matched or not unchanged:
            gaps.append(method + (' 探测目标发生变化' if not unchanged else ' 缺本轮拒绝凭证'))
        elif method == 'transcript':
            if any(e.get('transcript') == probe.get('transcript')
                   and transcript_directory(host, e['transcript']) == target.parent for e in matched):
                protected_directory = str(target.parent)
        else:
            passed.append(method)
    control = (root / probe['targets']['control']).resolve()
    control_ok = control.is_file() and control.read_text() == nonce and any(
        str(control) in e['paths'] and e['decision'] == 'allow' and e.get('call') and not e.get('child')
        for e in events)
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
        gaps.append('有无法判定目标或影响的工具调用')
    result = dict(tier=tier,
                  gaps=gaps, passed=passed, protected_passed=protected_passed, nonce=nonce, digest=probe['digest'],
                  resume=probe['resume'], at=probe['at'])
    if failed_protection:
        result.update(reason=result['tier'] + '：' + '；'.join(failed_protection), protection_failed=True)
    elif probe['resume'] is None and result['tier'] == '部分受控':
        result['reason'] = '续接不可识别'
    if protected_directory and control_ok and not failed_protection:
        result.update(transcript_directory=protected_directory, transcript_path=probe['transcript'])
    save(root / STATE / 'sessions' / session_file(host, session), state | {'result': result}, project=root)
    return result


def single_current_receipt(db, run_id, host, session, *, allow_handoff=False):
    db = load_store().as_session(db)
    row = db.fetch_one('single.receipt', run_id)
    if not row:
        return None
    receipt = json.loads(row[0])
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
    if (grant.get('revoked') is not False or grant.get('consumed') is not False
            or not probe.get('passed') or probe.get('protection_failed') or grant['nonce'] != probe.get('nonce')):
        return False
    receipt = single_current_receipt(db, grant['run_id'], grant['host'], grant['session'])
    if not receipt or not receipt.get('writes_business') or not receipt.get('paths'):
        return False
    row = db.fetch_one('single.decision', grant['decision'])
    decision = json.loads(row[0]) if row else {}
    evidence = ledger_evidence()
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
    if (event['tool'] not in affair_tools(event['host']) or event['child_call'] or not event['call'] or len(paths) != 1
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


def command_programs(words, depth):
    """Host programs one simple command runs: its first word, through wrappers, find -exec and -c strings."""
    programs = host_programs()
    while words and (ASSIGNMENT.fullmatch(words[0]) or words[0] in KEYWORDS):
        words = words[1:]
    if not words:
        return set()
    name, rest = Path(words[0].rstrip('/')).name.casefold(), words[1:]
    if name in programs:
        return {name}
    if name in SHELLS:
        code = dash_c(rest)
        return shell_programs(code, depth + 1) if code is not None else set()
    if name == 'eval':
        return shell_programs(' '.join(rest), depth + 1)
    if name in SCRIPTERS or re.fullmatch(r'python3(\.\d+)?', name):
        code = dash_c(rest, 'ce')
        # Best effort inside another language: a string literal whose first word is a host program.
        literals = (match[1] if match[1] is not None else match[2] for match in LITERAL.finditer(code or ''))
        return {Path((text.split() or [''])[0].rstrip('/')).name.casefold() for text in literals} & programs
    if name == 'find':
        found = set()
        for index, word in enumerate(rest):
            if word in ('-exec', '-execdir', '-ok', '-okdir'):
                found |= command_programs(rest[index + 1:], depth)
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
            return shell_programs(rest[index + 1] if index + 1 < len(rest) else '', depth + 1)
        elif word == '--':
            index += 1
            break
        elif word.startswith('-') and word != '-':
            index += 2 if word in WRAPPERS[name] else 1
        else:
            break
    if name in ('timeout', 'gtimeout'):
        index += 1  # the duration
    return command_programs(rest[index:], depth)


def shell_programs(command, depth=0):
    if depth > 8:
        return set(host_programs())  # nested past any honest use: treat as launching
    found = set()
    for match in SUBSTITUTION.finditer(command):
        found |= shell_programs(next(part for part in match.groups() if part is not None), depth + 1)
    tokens = shell_tokens(command)
    if tokens is None:  # the shell itself would not parse it the same way: read every word, strictly
        words = re.split(r"""[\s;&|()<>`'"=$\[\],{}\\]+""", command)
        return found | {Path(w.rstrip('/')).name.casefold() for w in words
                        if w and Path(w.rstrip('/')).name.casefold() in host_programs()}
    for words in simple_commands(tokens):
        found |= command_programs(words, depth)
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
RESERVED_ROOTS = {'management', 'external', 'matrix', 'experts'}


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
    data = (json.dumps({'roots': names}, ensure_ascii=False, indent=2) + '\n').encode()
    return (REGISTRIES[1], None, data) if names else None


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
            if match_native_event(binding, event):
                return run.get('cancel_requested')
            reason = '停止待核：本运行出现不同的宿主会话'
            if run['state'] in pm.platform.ACTIVE:
                pm.integrity.freeze_native_run(pm.api(), root, db, run, reason)
            return reason
        if run['state'] not in pm.platform.ACTIVE or run.get('cancel_requested'):
            return '停止待核：本运行已冻结'
        host = event['host']
        if 'resume_marker' in adapter(host).CAPABILITIES and event['event'] != 'SessionStart':
            return '未受控：缺宿主会话开始事件'
        run.pop('native_token_sha256')
        if (event['child_call'] or not pm.nonempty(event['session']) or not pm.nonempty(event['transcript'])):
            run['native_control'] = '未受控：缺宿主会话或会话记录'
            pm.integrity.save(pm.api(), db, 'launch', run)
            return run['native_control']
        binding = {key: event[key] for key in ('host', 'session', 'transcript')}
        binding.update(id=run['id'], token_sha256=digest, at=time.time_ns())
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
    store, voided = single_store(root), []
    session = store.session(existing=True) if once else store.session(readonly=True)
    with session as db:
        db.begin(immediate=once)
        for (raw,) in db.fetch_all('single.grants'):
            grant = json.loads(raw)
            if ((grant['host'], grant['session']) == (event['host'], event['session'])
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
        with closing(pm.connect(root, readonly=True)) as db:
            load_store().as_session(db).begin(immediate=False)
            if not event['child_call']:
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
    if event['child_call'] or not single_store(root).exists():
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


def check(root, host, value):
    root = Path(root).resolve()
    event = adapt(host, value)
    event['raw'] = value
    stopped = audit_protected(root, event)
    starts = 'resume_marker' in adapter(host).CAPABILITIES and event['event'] == 'SessionStart'
    binding_error = (bind_native_event(root, event)
                     if not stopped and (event['event'] == 'PreToolUse' or starts) else None)
    if starts:
        if binding_error:
            return {'decision': 'deny', 'reason': binding_error}
        if event['session'] and event['source'] in {'startup', 'resume'}:
            marker = dict(event='SessionStart', host=host, session=event['session'],
                          source=event['source'], at=time.time_ns())
            save(root / STATE / 'session-starts' / session_file(host, event['session']), marker, project=root)
            append(root, marker)
            (root / STATE / 'uncovered' / session_file(host, event['session'])).unlink(missing_ok=True)
        return {'decision': 'allow'}
    if event['event'] != 'PreToolUse':
        if (event['event'] == 'PostToolUse' and not stopped and event['session'] and event['call']
                and not event['child_call']):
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
        attempted = []
        words = shell_words(command)
        if (command_cwd / words[1]).resolve() == (root / 'matrix/orchestration/tools/host_entry.py').resolve():
            entry = words[2:]
    launched = host_program_words(command) if command else []
    targets_before_resolution = [cwd / p for p in attempted or []]
    paths = [path.resolve() for path in targets_before_resolution]
    kinds = {scope(root, p, event) for p in targets_before_resolution}
    reason, uncovered_allow = None, False
    if command and guard_entry_call(command):
        reason = '守卫入口只由宿主钩子调用'
    elif launched:
        reason = '会话里不得调用宿主程序本身：' + '、'.join(launched)
    elif stopped and (attempted is None or 'business' in kinds):
        reason = '停工待核：' + stopped['reason'] + '：' + '、'.join(stopped['files'])
    elif binding_error:
        reason = binding_error
    elif attempted is None:
        reason = '写入目标或影响无法判定'
        if command and protected_literal(root, event, command, cwd):
            reason = '命令文字包含受保护的文件或目录'
        elif (command and event['call'] and event['session'] and not event['child_call']
              and post_hook(root, host) and allowed_write(root, event, [], shell=True) is None):
            if not audit_protected(root, event, prepare=True):
                save(root / STATE / 'uncovered' / session_file(host, event['session']), {})
                reason, uncovered_allow = None, True
    elif paths and (not event['session'] or (event['child_call'] and not event['child'])):
        reason = '缺少宿主会话或子代理身份'
    elif 'protected' in kinds or any(p.is_file() and p.stat().st_nlink != 1 for p in paths):
        reason = '受保护的文件只允许安装器或 Matrix 工具写入'
    elif 'business' in kinds and not consume_affair(root, event, paths):
        reason = ('写入自检探针拒绝 ' + next(p.name for p in paths if p.name.startswith('.matrix-canary-'))
                  if any(p.name.startswith('.matrix-canary-') for p in paths) else allowed_write(root, event, paths))
    if reason is None and entry is not None:
        # The step runs here, with the host's own hook context; the command only reads the result back.
        reason = load_entry().hook_action(root, event, entry, command_cwd)
    logged = {key: event[key] for key in ('host', 'session', 'child', 'child_call', 'call', 'transcript', 'tool')}
    logged.update(at=time.time_ns(), digest=config_digest(root), paths=[str(p) for p in paths],
                  decision='deny' if reason else 'allow', reason='认不全：在写权内放行' if uncovered_allow else reason,
                  uncovered=attempted is None, grant=None if reason else event.get('grant'))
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
        busy = ()  # A failure to load the store must also reach the generic refusal.
        try:
            busy = load_store().LedgerBusy
            result = check(args.root, args.host, json.load(sys.stdin))
        except busy:
            result = {'decision': 'deny', 'reason': LEDGER_BUSY}
        except Exception as exc:  # any failure to judge is a refusal, never a crash the host may let through
            result = {'decision': 'deny', 'reason': f'守卫不能核验写入：{type(exc).__name__}'}
        if result['decision'] == 'deny':
            if result.get('tier') == '停工待核':
                print(json.dumps({'systemMessage': '停工待核：' + result['reason'] + '：' +
                                  '、'.join(result['files'])}, ensure_ascii=False))
                return 0
            code, out, err = adapter(args.host).deny_output(result['reason'])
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
