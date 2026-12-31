"""Workspace inventory for a recorded engineering refusal. CLI only."""
from fnmatch import fnmatchcase
from functools import lru_cache
import importlib.util
import errno
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import stat
import time

ENGINEERING = {'engineering', 'solution', 'build', 'release'}
INVENTORIES = 'management/intake-inventories'
INTAKES = 'management/intake'


def inventory_name(ev, scope):
    return INVENTORIES + '/' + ev.digest(sorted(scope)) + '.json'


def records(root, ev):
    directory = root / INTAKES
    if directory.is_symlink():
        raise ValueError('unsafe intake directory')
    if directory.exists():
        for path in sorted(directory.iterdir()):
            if path.suffix != '.json' or len(path.stem) != 64:
                continue
            name = path.relative_to(root).as_posix()
            data = json.loads(ev.file(root, name).read_text(encoding='utf-8'))
            if data.get('schema') != 'matrix-intake/1' or ev.digest(data) != path.stem:
                raise ValueError('invalid intake record: ' + name)
            yield name, data


def same_refusal(record, scope):
    req = record['request']
    return (record['allowed'] is False and req['role'] in ENGINEERING
            and sorted(req['scope']) == sorted(scope))


MAX_ENTRIES = 200_000
MAX_BYTES = 2 * 1024 ** 3
MAX_SECONDS = 60
BLOCK_BYTES = 1024 ** 2


class ScanLimit(Exception):
    pass


def ledger_names():
    return {name + suffix for name in write_guard().LEDGERS
            for suffix in ('', '-journal', '-wal', '-shm')}


def ledger_identity(path, previous=None):
    try:
        if previous is None:
            info = os.lstat(path)
            link = stat.S_ISLNK(info.st_mode)
            if link:
                info = os.stat(path)
        else:
            info = os.stat(path)
            link = stat.S_ISLNK(os.lstat(path).st_mode)
        if stat.S_ISREG(info.st_mode):
            return identity(info), link
    except OSError as error:
        if error.errno not in (errno.ENOENT, errno.ELOOP, errno.ENOTDIR):
            if previous is None:
                raise
            return previous  # Uncertain at recheck: never risk closing a ledger descriptor.


def identity(info):
    return info.st_dev, info.st_ino


def scan(root, *, skip_git=False, skip_file=None, skip_dir=None, project_root=None):
    # Closing an ordinary descriptor can drop this process's SQLite locks.
    # A registered tree may itself be a ledger's parent directory.
    project = root if project_root is None else project_root
    ledgers = {project / name: name for name in ledger_names()}
    try:
        identities = {}
        for name in sorted(ledgers.values(), key=lambda n: (n not in write_guard().LEDGERS, n)):
            candidate = ledger_identity(project / name)
            if candidate:
                key, link = candidate
                identities.setdefault(key, []).append((name, link))
    except OSError as error:
        stopped = f'台账身份不可核：{error}'
        return {}, [stopped], set(), [], stopped, []
    files, errors, directories, scripts, unknown = {}, [], {}, set(), set()
    directory_errors = []
    deadline = time.monotonic() + MAX_SECONDS
    entries = consumed = 0
    stopped = None

    def check_time():
        if time.monotonic() >= deadline:
            raise ScanLimit('用时上限')

    def read_entry(path, rel, before):
        nonlocal consumed
        if stat.S_ISLNK(before.st_mode):
            return 'link:' + hashlib.sha256(os.fsencode(os.readlink(path))).hexdigest()
        if not stat.S_ISREG(before.st_mode):
            return 'special:' + str(stat.S_IFMT(before.st_mode))
        if before.st_size > MAX_BYTES - consumed:
            raise ScanLimit('总字节上限')
        fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
        with os.fdopen(fd, 'rb') as stream:
            if not os.path.samestat(before, os.fstat(fd)) or path.resolve() != path:
                raise ValueError('file changed during scan')
            digest = hashlib.sha256()
            remaining = before.st_size
            while remaining:
                check_time()
                block = stream.read(min(BLOCK_BYTES, remaining))
                if not block:
                    raise ValueError('file changed during scan')
                if remaining == before.st_size and not path.suffix and block.startswith(b'#!'):
                    scripts.add(rel)
                digest.update(block)
                consumed += len(block)
                remaining -= len(block)
        return digest.hexdigest()

    def failed(path, error):
        rel = path.relative_to(root).as_posix()
        unknown.add(rel)
        errors.append(rel + ': ' + str(error))

    pending = [root]
    try:
        while pending:
            folder = path = pending.pop()
            check_time()
            try:
                before = folder.lstat()
                if not stat.S_ISDIR(before.st_mode) or folder.resolve() != folder:
                    raise ValueError('unsafe directory')
                directories[folder] = before
                with os.scandir(folder) as children:
                    for child in children:
                        if skip_git and child.name == '.git':
                            continue
                        path = Path(child.path)
                        if path in ledgers:
                            continue
                        check_time()
                        entries += 1
                        if entries > MAX_ENTRIES:
                            raise ScanLimit('条目数上限')
                        try:
                            stamp = path.lstat()
                            if stat.S_ISDIR(stamp.st_mode):
                                if skip_dir is None or not skip_dir(path):
                                    pending.append(path)
                                continue
                            rel = path.relative_to(root).as_posix()
                            if skip_file is not None and skip_file(path):
                                continue
                            if stat.S_ISREG(stamp.st_mode):
                                key = identity(stamp)
                                # A deleted journal's inode may already have been reused.
                                matches = []
                                for name, link in identities.get(key, ()):
                                    current = ledger_identity(project / name, (key, link))
                                    if current and current[0] == key:
                                        matches.append((current[1], name))
                                if matches:
                                    link, name = min(matches, key=lambda match: match[0])
                                    kind = 'ledger-link' if link else 'ledger'
                                    files[rel] = f'{kind}:{name}:{stamp.st_size}:{stamp.st_mtime_ns}:{stamp.st_ctime_ns}'
                                    continue
                            value = read_entry(path, rel, stamp)
                            after = path.lstat()
                            if not os.path.samestat(stamp, after) or stamp.st_ctime_ns != after.st_ctime_ns:
                                raise ValueError('file changed during scan')
                            files[rel] = value
                        except (OSError, ValueError, RuntimeError) as error:
                            failed(path, error)
            except (OSError, ValueError, RuntimeError) as error:
                failed(folder, error)
        for path, before in directories.items():
            check_time()
            try:
                after = path.lstat()
                if not os.path.samestat(before, after) or after.st_mtime_ns != before.st_mtime_ns:
                    directory_errors.append(f'{path.relative_to(root)}: directory changed during scan')
            except OSError as error:
                failed(path, error)
    except ScanLimit as limit:
        stopped = f'{limit}，停在 {path.relative_to(root).as_posix()}；请把大目录移出项目后重试'
        errors.append(stopped)
    return files, errors, scripts, sorted(unknown), stopped, directory_errors



WRITE_BASELINE = INVENTORIES + '/write-baseline.json'
WRITE_ROOTS = 'management/write-roots.json'
DISPOSITIONS = INVENTORIES + '/write-dispositions'
DISPOSITION_VALUES = ('纳入重审', '登记弃用', '待处置')


def record_disposition(root, ev, observation, action, reason):
    ev.maintenance(root)
    ev.require(action in DISPOSITION_VALUES and isinstance(reason, str) and reason.strip(), '须填写处置及理由')
    with ev.project_lock(root):
        report = write_audit(root, ev)
        ev.require(any(row['observation'] == observation for row in report['卡外写入']), '卡外写入已变或不可核')
        ev.require(isinstance(observation, str) and len(observation) == 64, 'invalid observation')
        value = dict(observation=observation, disposition=action, reason=reason, recorded_at_ns=time.time_ns())
        ev.publish_immutable(root, f"{DISPOSITIONS}/{observation}/{value['recorded_at_ns']:020d}.json",
                             json.dumps(value, ensure_ascii=False))
    return value


@lru_cache(maxsize=1)
def write_guard():
    path = Path(__file__).resolve().parents[2] / 'orchestration/tools/write_guard.py'
    spec = importlib.util.spec_from_file_location('intake_write_guard', path)
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)
    return guard


def write_snapshot(root, ev):
    registry = json.loads(ev.file(root, WRITE_ROOTS).read_text()) if (root / WRITE_ROOTS).exists() else {}
    roots = registry.get('business', {})
    ev.require(isinstance(roots, dict) and 'project' not in roots, 'invalid write root mapping')
    roots = {'project': '.', **roots}
    paths, errors, tree_paths = {}, [], {}
    for label, name in roots.items():
        folder = root / name
        if not folder.is_dir() or folder.is_symlink() or folder.resolve() in map(Path, tree_paths.values()):
            errors.append(f'{label} 缺少可读且独立的工作树')
            continue
        folder = folder.resolve()
        tree_paths[label] = str(folder)
    guard = write_guard()
    rules = guard.scope_rules(root, {})

    def tree_scope(path):
        try:
            return guard.scope(root, path, {}, rules=rules)
        except (RuntimeError, OSError) as error:
            if (isinstance(error, OSError) and error.errno != errno.ELOOP) or not path.is_symlink():
                raise
            parent = guard.scope(root, path.parent, {}, rules=rules)
            return 'protected' if parent == 'protected' else 'business'

    for label, tree in tree_paths.items():
        folder = Path(tree)
        nested = [Path(other) for key, other in tree_paths.items()
                  if key != label and Path(other).is_relative_to(folder)]

        def skip_file(path):
            return (any(path.is_relative_to(other) for other in nested)
                    or tree_scope(path) != 'business')

        def skip_dir(path):
            return any(path.is_relative_to(other) for other in nested) or tree_scope(path) == 'protected'

        files, problems, _, _, _, changed = scan(folder, skip_git=True, skip_file=skip_file,
                                                skip_dir=skip_dir, project_root=root.resolve())
        errors += [f'{label}: {problem}' for problem in problems + changed]
        paths[label] = files
    for label, files in paths.items():
        folder = Path(tree_paths[label])
        nested = [Path(other) for key, other in tree_paths.items()
                  if key != label and Path(other).is_relative_to(folder)]
        for name in list(files):
            absolute = folder / name
            if any(absolute.is_relative_to(other) for other in nested) or tree_scope(absolute) != 'business':
                del files[name]
    return dict(roots=tree_paths, files=paths, errors=errors)


def capture_write_baseline(root, ev, *, early=True):
    ev.maintenance(root)
    root = Path(root).resolve()
    with ev.project_lock(root):
        if not (root / WRITE_BASELINE).exists():
            snapshot = write_snapshot(root, ev)
            snapshot['early'] = early
            ev.publish_immutable(root, WRITE_BASELINE,
                                 json.dumps(dict(payload=snapshot, sha256=ev.digest(snapshot)), ensure_ascii=False))


@lru_cache(maxsize=1)
def _ledger_store():
    path = Path(__file__).resolve().parents[2] / 'orchestration/tools/ledger_store.py'
    spec = importlib.util.spec_from_file_location('intake_changes_ledger_store', path)
    store = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(store)
    return store


def current_single_assignment(root, ev):
    name = _ledger_store().SINGLE
    single = root / name
    if single.is_file():
        ev.root_reference(root, name)
        with _ledger_store().open_store(root, 'single', path=single).session(readonly=True) as db:
            row = db.fetch_one('single.latest_receipt')
        if row:
            receipt = json.loads(row[0])
            if receipt.get('generation') == ev.maintenance(root).get('generation'):
                return receipt


def delivery_binding(receipt):
    return {key: receipt.get(key) for key in ('run_id', 'task_id', 'work_revision', 'input_sha256')} if receipt else None


def current_single_refs(root, ev):
    latest = current_single_assignment(root, ev)
    if latest and latest.get('closed_at'):
        return ()
    if (root / DELIVERY_ATTEMPT).is_file():
        attempt = json.loads(ev.file(root, DELIVERY_ATTEMPT).read_text())
        if isinstance(attempt, dict) and attempt['assignment'] == delivery_binding(latest):
            return attempt['refs']
        if not latest and isinstance(attempt, list):
            return attempt
    return request_paths([*latest['inputs'], *latest.get('paths', [])]) if latest else ()


def write_audit(root, ev, refs=None, authorized=None):
    root = Path(root).resolve()
    report = audit_business_changes(root, ev, refs, authorized)
    if (root / 'management/install-receipt.json').is_file():
        try:
            guard = write_guard()
            notes = guard.git_control().delivery(guard, root)
            if notes:
                report.setdefault('守卫点名', []).extend(notes)
        except (OSError, ValueError, KeyError, TypeError):
            report['未核全'].append('Git 回执或引用不可核')
    return report


def audit_business_changes(root, ev, refs=None, authorized=None):
    root = Path(root).resolve()
    report = {'卡外写入': [], '未核全': []}
    try:
        refs = tuple(current_single_refs(root, ev) if refs is None else refs)
    except (OSError, ValueError, TypeError, KeyError, _ledger_store().LedgerError) as error:
        refs = ()
        report['未核全'].append('本次承接或交付请求不可核：' + str(error))
    scratch = ev.scratch_references(root, refs)
    if scratch:
        report['scratch 引用'] = scratch
    authorized = authorized or {}
    try:
        baseline = json.loads(ev.file(root, WRITE_BASELINE).read_text())
        old = baseline['payload']
        ev.require(ev.digest(old) == baseline['sha256'], '首次留底摘要不符')
        current = write_snapshot(root, ev)
        guard = write_guard()
        rules = guard.scope_rules(root, {})
        report['未核全'].extend(old['errors'] + current['errors'])
        for label, files in current['files'].items():
            for path, value in sorted(files.items()):
                if value.startswith('ledger:'):
                    report['未核全'].append(f'与台账是同一文件，未读取：{label}/{path}')
                elif value.startswith('ledger-link:'):
                    report['未核全'].append(f'台账路径是指向此文件的符号链接，未读取内容，只比对大小和时间：{label}/{path}')
        if not old['early']:
            report['未核全'].append('首次留底晚于可能写入的时点')
        for ref in refs:
            try:
                label, _, _ = ev.root_reference(root, ref)
                ev.require(label in current['roots'], 'unavailable write root')
            except (OSError, ValueError):
                report['未核全'].append('任务引用的工作树未登记或不可核：' + ref)
        for label in sorted(current['roots'].keys() | old['roots'].keys()):
            if label not in current['roots'] or old['roots'].get(label) != current['roots'][label]:
                report['未核全'].append('工作树缺失或无本位置留底：' + label)
                continue
            before, after = old['files'][label], current['files'][label]
            for path in sorted(before.keys() | after.keys()):
                if before.get(path) == after.get(path):
                    continue
                if any(error.startswith(label + ':') for error in old['errors'] + current['errors']) and (
                        path not in before or path not in after):
                    continue
                absolute = Path(current['roots'][label]) / path
                # 留底之后才免写权的（登记的成果目录、exchange、反馈记录），现况里不再列它，不是删除。
                if path not in after and guard.in_draft_root(root, absolute, rules=rules):
                    continue
                if after.get(path) and authorized.get(
                        ev.relative_reference(label, Path(current['roots'][label]), absolute), {}).get('sha256') == after[path]:
                    continue
                change = '改写' if path in before and path in after else '新增' if path in after else '删除'
                observation = ev.digest([label, current['roots'][label], path, before.get(path), after.get(path)])
                row = dict(root=label, path=path, change=change, disposition='待处置', observation=observation)
                record = max((root / DISPOSITIONS / observation).glob('*.json'), default=None)
                if record:
                    value = json.loads(ev.file(root, record.relative_to(root).as_posix()).read_text())
                    ev.require(value['observation'] == observation and value['disposition'] in DISPOSITION_VALUES,
                               '卡外写入处置记录不符')
                    row.update(disposition=value['disposition'], reason=value['reason'])
                report['卡外写入'].append(row)
    except (OSError, ValueError, KeyError, TypeError) as error:
        report['未核全'].append('首次留底或工作树不可核：' + str(error))
    try:
        named = [guard_note(note) for note in write_guard().delivery_notes(root)]
    except (OSError, ValueError, KeyError, TypeError) as error:
        named = []
        report['未核全'].append('守卫日志不可核：' + str(error))
    if named:
        report['守卫点名'] = named
    return report


def guard_note(note):
    """Program-driven grants, refused child sessions and unknown child checks are named at delivery."""
    if note['action'] == 'program_grant':
        return f"外部程序驱动的授予：会话 {note.get('session')}，写权 {note.get('grant')}（{note.get('evidence')}）"
    if note['action'] == 'child_session_unknown':
        return f"子会话核查未知：会话 {note.get('session')}（{'；'.join(note.get('findings') or [])}）"
    return f"疑似本项目宿主会话起的子会话，已拒授予：会话 {note.get('session')}（{'；'.join(note.get('findings') or [])}）"

DELIVERY_DISPLAYS = 'management/intake/delivery-displays'
DELIVERY_ATTEMPT = 'management/intake/current-delivery-refs.json'


def request_paths(values):
    return [name for item in values
            if isinstance(name := item.get('path') if isinstance(item, dict) else item, str)]


def prepare_delivery(root, ev, display, artifacts, *, inputs=()):
    ev.maintenance(root)
    """Capture the current disposition once for the front desk's actual display."""
    root = Path(root).resolve()
    with ev.project_lock(root):
        shown = ev.ref(root, display)
        ev.require(ev.verify_ref(root, shown).read_text().strip(), '交付展示稿为空')
        ev.require(isinstance(artifacts, list) and all(isinstance(item, dict) for item in artifacts),
                   '请列出展示成果的版本引用')
        refs = request_paths([*artifacts, *inputs])
        guard = write_guard()
        if not _ledger_store().open_store(root, 'tasks').present():
            ev.root_reference(root, DELIVERY_ATTEMPT)
            guard.save(root / DELIVERY_ATTEMPT,
                       dict(assignment=delivery_binding(current_single_assignment(root, ev)), refs=refs), project=root)
        scratch = ev.scratch_references(root, [*artifacts, *inputs])
        ev.require(not scratch, '交付成果或输入引用 scratch：' + '、'.join(scratch))
        authorized, authority_gaps = {}, []
        if _ledger_store().open_store(root, 'tasks').present():
            try:
                with ev.authority_session(root) as db:
                    authorized = {key: json.loads(raw) for key, raw in db.fetch_all('tasks.authorized_outputs')}
            except (_ledger_store().LedgerError, ValueError, OSError) as error:
                authority_gaps.append('受管写入台账不可核：' + str(error))
        for item in artifacts:
            ev.require(isinstance(item.get('path'), str) and isinstance(item.get('sha256'), str),
                       '展示成果须有路径和版本摘要')
            try:
                ev.verify_ref(root, item)
            except (OSError, ValueError) as error:
                authority_gaps.append('展示成果不可核：' + str(error))
        report = write_audit(root, ev, refs, authorized)
        report['未核全'].extend(authority_gaps)
        value = dict(format='matrix-delivery-display/1', display=shown, artifacts=artifacts, report=report)
        if inputs:
            value['inputs'] = list(inputs)
        ref = ev.publish_immutable(root, f'{DELIVERY_DISPLAYS}/{ev.digest(value)}.json',
                                   json.dumps(value, ensure_ascii=False, sort_keys=True))
    return dict(ref=ref, report=report)


def delivery_reference(root, ev, reference, *, display=None, artifacts=(), inputs=(), authority=None, historical=False):
    path = ev.verify_ref(authority or root, reference)
    value = json.loads(path.read_text())
    ev.require(value.get('format') == 'matrix-delivery-display/1'
               and reference['path'] == f'{DELIVERY_DISPLAYS}/{ev.digest(value)}.json', '交付展示记录不符')
    if not historical:
        scratch = ev.scratch_references(authority or root, [
            *artifacts, *inputs, *value['artifacts'], *value.get('inputs', [])])
        ev.require(not scratch, '交付成果或输入引用 scratch：' + '、'.join(scratch))
    if display is not None:
        ev.require(value['display'] == display, '交付展示稿已变')
    shown = {(row['path'], row['sha256']) for row in value['artifacts']}
    ev.require(all((row['path'], row['sha256']) in shown for row in artifacts), '交付展示记录未覆盖本版成果')
    return reference


def intervals(root, ev, scope, registered):
    """Follow immutable admissions. A prepared admission only closes once its record exists."""
    name = inventory_name(ev, scope)
    while (root / name).is_file():
        body = load_inventory(root, ev, scope, name)
        directory = root / (name + '.admissions')
        closed = None
        if directory.exists():
            ev.require(not directory.is_symlink(), 'unsafe disposition directory')
            for marker in sorted(directory.glob('*.json')):
                entry = json.loads(ev.file(root, marker.relative_to(root).as_posix()).read_text(encoding='utf-8'))
                ev.require(marker.stem == ev.digest(entry) and entry['inventory'] == ev.digest(body),
                           'invalid admission disposition')
                ref = entry['admission']
                if ref in registered:
                    row = registered[ref]
                    ev.require(row['allowed'] is True and row['request']['role'] in ENGINEERING
                               and set(row['request']['scope']).intersection(scope), 'invalid closing admission')
                    closed = entry
                    break
        yield name, body, closed
        if closed is None:
            return
        name = next_inventory(ev, name, closed)


def refusals_without_inventory(refused, history):
    covered = set()
    for _, body, closed in history:
        covered.add(body['refusal'])
        if closed:
            covered.update(closed['refusals'])
    return sorted(refused - covered)


def next_inventory(ev, previous, closed):
    return INVENTORIES + '/' + ev.digest([previous, closed['admission']]) + '.json'


def remember(root, ev, result):
    scope = result['request']['scope']
    registered = dict(records(root, ev))
    history = list(intervals(root, ev, scope, registered))
    name = inventory_name(ev, scope)
    if history:
        previous, last, closed = history[-1]
        if closed is None:
            if last['refusal'] not in registered:
                pending = last['record']
                path = INTAKES + '/' + ev.digest(pending) + '.json'
                ev.require(path == last['refusal'] and same_refusal(pending, scope),
                           'invalid pending refusal')
                ev.publish_immutable(root, path, json.dumps(pending, ensure_ascii=False, sort_keys=True) + '\n')
            return
        if refusals_without_inventory({n for n, r in registered.items() if same_refusal(r, scope)}, history):
            return
        name = next_inventory(ev, previous, closed)
    elif any(same_refusal(row, scope) for row in registered.values()):
        return  # An old refusal without its inventory cannot be reconstructed.
    project = ev.project_identity(root, True)['project_id']
    files, errors, scripts, unknown, stopped, directory_errors = scan(root)
    try:
        install_error = None
        installed = installed_files(root, ev)
    except (ValueError, OSError, KeyError, TypeError, AttributeError) as error:
        install_error = str(error)
        installed = {}
    payload = dict(project=project, scope=sorted(scope), refusal=INTAKES + '/' + ev.digest(result) + '.json',
                   record=result, files=files, scripts=sorted(scripts), unknown=unknown, stopped=stopped,
                   directory_errors=directory_errors, install_error=install_error,
                   installed={p: h for p, h in installed.items() if files.get(p) == h}, errors=errors)
    ev.publish_immutable(root, name, json.dumps(dict(payload=payload, sha256=ev.digest(payload)), ensure_ascii=False))


SOURCE = frozenset('.py .pyw .js .mjs .cjs .jsx .ts .tsx .vue .svelte .go .rs .java .kt .kts .swift .m .mm .c .cc .cpp .cs .rb .php .sh .sql .dart .scala .lua .ex .exs .fs .csproj .wasm'.split())
PAGES = {'.html', '.htm', '.css'}
REVIEW_DIRS = {'design', 'product'}
WIRING = {'Dockerfile', 'Procfile', 'package.json', 'Cargo.toml', 'go.mod', 'compose.yaml',
          'compose.yml', 'requirements.txt', 'pyproject.toml', 'Makefile'}
WIRING_PATTERNS = ('docker-compose.*', '.env*')


def installed_files(root, ev):
    """Only a separate distribution manifest can authenticate installed bytes."""
    package = Path(__file__).resolve().parents[3]
    manifest = package / 'MANIFEST.json'
    receipt_name = 'management/install-receipt.json'
    if package.is_relative_to(root) or not manifest.is_file() or not (root / receipt_name).is_file():
        return {}
    receipt = json.loads(ev.file(root, receipt_name).read_text(encoding='utf-8'))
    data = json.loads(manifest.read_text(encoding='utf-8'))
    if receipt.get('package') != data.get('package') or receipt.get('installed') is not True:
        return {}
    skills = receipt.get('skills_dir')
    installed = {p: h for p, h in data['files'].items() if p.startswith('matrix/')}
    if skills in {'.agents/skills', '.claude/skills'}:
        installed.update((skills + '/' + p[len('.agents/skills/'):], h)
                         for p, h in data['files'].items() if p.startswith('.agents/skills/'))
    return installed


def implementation(name, scripts):
    path = Path(name)
    if path.suffix.lower() in SOURCE:
        return True
    if path.parts[0] in REVIEW_DIRS:
        return False
    return (path.suffix.lower() in PAGES or path.name in WIRING or name in scripts
            or any(fnmatchcase(path.name, pattern) for pattern in WIRING_PATTERNS))


def load_inventory(root, ev, scope, name):
    envelope = json.loads(ev.file(root, name).read_text(encoding='utf-8'))
    body = envelope['payload']
    ev.require(ev.digest(body) == envelope['sha256'] and body['scope'] == sorted(scope)
               and body['project'] == ev.project_identity(root)['project_id'], 'invalid refusal inventory')
    return body


def audit(root, gate, scope, requested=None, *, by_scope=None):
    # project_chain/identity share this lock. Never create a lock from a read-only audit.
    root = root.resolve()
    guard = root / 'management/.project-ledger.lock'
    if not guard.exists():
        if requested is None and not (root / INTAKES).exists() and not (root / INVENTORIES).exists():
            return None
        return {'未核全': ['缺少项目记录锁']}
    try:
        with gate.evidence.project_lock(root, existing_only=True), gate.evidence.command_context():
            registered = dict(records(root, gate.evidence))
            if requested:
                return audit_locked(root, gate, scope, requested, registered, {})
            scopes = {tuple(sorted(scope))}
            for row in registered.values():
                req = row['request']
                if not row['allowed'] and req['role'] in ENGINEERING and set(scope).intersection(req['scope']):
                    scopes.add(tuple(sorted(req['scope'])))
            reports = {} if by_scope is None else by_scope
            snapshot = {}
            for key in sorted(scopes):
                report = audit_locked(root, gate, key, None, registered, snapshot)
                if report is not None:
                    reports[key] = report
            if not reports:
                return None
            if len(reports) == 1:
                return next(iter(reports.values()))
            combined = {}
            for category in ('已归属', '未归属', '提前写入的实现', '未核全'):
                rows = {}
                for report in reports.values():
                    for row in report[category]:
                        rows[row if isinstance(row, str) else row['path']] = row
                combined[category] = list(rows.values())
            uncertain = sorted({p for report in reports.values() for p in report.get('拒绝前未知', [])})
            if uncertain:
                combined['拒绝前未知'] = uncertain
            unresolved = {row['path'] for row in combined['未归属']}
            combined['已归属'] = [row for row in combined['已归属'] if row['path'] not in unresolved]
            return combined
    except (OSError, ValueError, KeyError, TypeError) as error:
        return {'已归属': [], '未归属': [], '提前写入的实现': [], '未核全': [str(error)]}


def audit_locked(root, gate, scope, requested, registered, snapshot):
    ev = gate.evidence
    result = {'已归属': [], '未归属': [], '提前写入的实现': [], '未核全': []}
    try:
        refused = {name for name, row in registered.items() if same_refusal(row, scope)}
        name = inventory_name(ev, scope)
        if not refused and requested is None and not (root / name).exists():
            return None
        history = list(intervals(root, ev, scope, registered))
        ev.require(history, '缺少拒绝清单：' + name)
        name, body, closed = history[-1]
        if requested is not None:
            ev.require(requested in refused, 'expected a registered refusal')
            for previous in reversed(history):
                if previous[1]['refusal'] == requested or previous[2] and requested in previous[2]['refusals']:
                    name, body, closed = previous
                    break
        ev.require(body['refusal'] in refused, 'refusal does not match inventory')
        if closed and (requested is None or requested not in closed['refusals']):
            unseen = refusals_without_inventory(refused, history)
            if unseen and (requested is None or requested in unseen):
                result['未核全'].append('缺少拒绝清单：' + '、'.join(unseen))
                return result
        if closed is not None:
            return dict(closed['report'], admission=closed['admission']) if requested else None
        before = body['files']
        if 'scan' not in snapshot:
            snapshot['scan'] = scan(root)
        now, errors, scripts, unreadable, stopped, directory_errors = snapshot['scan']
        if body.get('install_error'):
            result['未核全'].append(body['install_error'])
        if body.get('stopped'):
            result['未核全'].append(body['stopped'])
        result['未核全'].extend(errors)
        result['未核全'].extend(body.get('directory_errors', []))
        result['未核全'].extend(directory_errors)
        unknown = set(body.get('unknown', []))
        unreadable = set(unreadable)
        known_scripts = scripts.union(body.get('scripts', []))
        if body.get('unknown') and not body.get('incomplete'):
            result['拒绝前未知'] = body['unknown']
        if 'unknown' not in body or body.get('incomplete'):
            result['未核全'].extend(body['errors'])
        def under(path, paths):
            return any(parent.as_posix() in paths for parent in (Path(path), *Path(path).parents))
        installed = installed_files(root, ev)
        internal = {name, *registered, *ledger_names()}
        owned = set()
        engineering_owned = set()
        for record_name, row in registered.items():
            if record_name in before or not row['allowed']:
                continue
            req = row['request']
            try:
                if gate.evaluate(root, req) != row:
                    continue
            except (ValueError, OSError, KeyError, TypeError):
                continue  # A stale or self-reported intake cannot establish current ownership.
            bindings = engineering_owned if req['role'] in ENGINEERING else owned
            for ref in req.get('outputs', []) + req.get('inputs', []):
                path = gate.disk_name(root, ref['path'])
                if ref['path'].endswith('/'):
                    members = {p: h for p, h in now.items() if p.startswith(path + '/')}
                    if ev.digest(members) == ref['sha256']:
                        bindings.update(members.items())
                else:
                    bindings.add((path, ref['sha256']))
        for row in ev.project_chain(root):
            ref = row['ref']
            if row['kind'] in {'bundle', 'stage_receipt'}:
                internal.add(ref['path'])
            internal.add('management/project-chain/%06d.json' % row['seq'])
            if row['kind'] == 'bundle':
                view, manifest = ev.verify_bundle(root, ref)
                if manifest['context'].get('format') == gate.items.BASELINE:
                    try:
                        _, approved = gate.items.historical_source(root, ref)
                    except ValueError:
                        pass  # Superseded or incomplete coverage cannot establish ownership.
                    else:
                        owned.update(approved.items())
                internal.update((view / r['logical_path']).relative_to(root).as_posix() for r in manifest['files'])
            if row['kind'] == 'stage_receipt' and ref['path'] not in before:
                receipt = json.loads(ev.verify_ref(root, ref).read_text(encoding='utf-8'))
                view, manifest = ev.stage_receipt(root, receipt['bundle'])
                state = json.loads(ev.file(view, manifest['context']['state_path']).read_text(encoding='utf-8'))
                bindings = engineering_owned if state['role'] in ENGINEERING else owned
                bindings.update((r['path'], r['sha256']) for r in state['artifacts'])
        for path in sorted(now.keys() | before.keys() | unreadable):
            old, current = before.get(path), now.get(path)
            if path in internal or under(path, unknown):
                continue
            if current is None and under(path, unreadable):
                change = dict(path=path, change='本次没读成', sha256=None)
                result['未归属'].append(change)
                if implementation(path, known_scripts):
                    result['提前写入的实现'].append(change)
                continue
            if (stopped and current is None) or (body.get('stopped') and old is None):
                continue
            if old == current:
                continue
            if (current is not None and installed.get(path) == current
                    or current is None and path in body['installed']):
                continue
            p = Path(path)
            if p.name.startswith('.') and p.name.endswith('.publish.lock') and (
                    p.with_name(p.name[1:-13]).as_posix() in internal and current == hashlib.sha256(b'').hexdigest()):
                continue
            change = dict(path=path, change='删除' if current is None else '新增' if old is None else '改写',
                          sha256=current)
            is_implementation = current and ':' not in current and implementation(path, scripts)
            if (path, current) in engineering_owned or (not is_implementation and (path, current) in owned):
                result['已归属'].append(change)
            else:
                result['未归属'].append(change)
                if is_implementation:
                    result['提前写入的实现'].append(change)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, _ledger_store().LedgerError) as error:
        result['未核全'].append(str(error))
    return result


def prepare_admission(root, gate, result, report, by_scope):
    ev = gate.evidence
    request = result['request']

    flagged = {(r['path'], r['sha256']) for r in report['提前写入的实现']}
    inputs = {(gate.disk_name(root, r['path']), r['sha256']) for r in request.get('inputs', [])}
    outputs = {gate.disk_name(root, r['path']) for r in request.get('outputs', [])}
    unused = request.get('discarded', [])
    ev.require(isinstance(unused, list), 'discarded requires individual file references')
    discarded = set()
    for ref in unused:
        path = gate.disk_name(root, ref['path'])
        # 旧弃用清单接受显式 Windows 相对写法。真实同名文件优先，勿改答复或输入身份。
        if path.startswith('.\\') and not (root / path).exists():
            path = gate.disk_name(root, PureWindowsPath(path).as_posix())
        ev.verify_ref(root, dict(ref, path=path))
        item = (path, ref['sha256'])
        included = any(r['path'].endswith('/') and path.startswith(gate.disk_name(root, r['path']) + '/')
                       for r in request.get('inputs', []))
        ev.require(item not in inputs and not included and path not in outputs,
                   '弃用与输入或产出冲突：' + ref['path'])
        ev.require(item in flagged, '弃用须引用本次提前写入的版本：' + ref['path'])
        discarded.add(item)
    missing = sorted(path for path, sha in flagged if (path, sha) not in inputs | discarded or path in outputs)
    ev.require(not missing, '提前写入的实现须列入待审 inputs 或 discarded，不能当作本次产出：' + '、'.join(missing))

    if not by_scope and report['未核全']:
        note_incomplete(root, ev, result, request['scope'], report)
    for scope, scoped_report in by_scope.items():
        close_interval(root, ev, result, scope, scoped_report, inputs, discarded)


def note_incomplete(root, ev, result, scope, report):
    # Keep an independent disposition when the original history itself cannot be read.
    entry = dict(scope=sorted(scope), admission=INTAKES + '/' + ev.digest(result) + '.json', report=report)
    name = INVENTORIES + '/incomplete-admissions/' + ev.digest(entry) + '.json'
    ev.publish_immutable(root, name, json.dumps(entry, ensure_ascii=False))


def close_interval(root, ev, result, scope, report, inputs, discarded):
    flagged = {(r['path'], r['sha256']) for r in report['提前写入的实现']}
    try:
        registered = dict(records(root, ev))
        history = list(intervals(root, ev, scope, registered))
    except (OSError, ValueError, KeyError, TypeError):
        if not report['未核全']:
            raise
        note_incomplete(root, ev, result, scope, report)
        return
    missing = None
    if not history or history[-1][2]:
        # Preserve the absence of a baseline. Never reconstruct it from present-day files.
        missing = refusals_without_inventory({n for n, r in registered.items() if same_refusal(r, scope)}, history)
        if not missing:
            note_incomplete(root, ev, result, scope, report)
            return
        refusal = missing[0]
        row = registered[refusal]
        name = next_inventory(ev, history[-1][0], history[-1][2]) if history else inventory_name(ev, scope)
        body = dict(project=ev.project_identity(root, True)['project_id'], scope=sorted(scope),
                    refusal=refusal, record=row, files={}, installed={}, unknown=['.'],
                    errors=report['未核全'], incomplete=True)
        ev.publish_immutable(root, name, json.dumps(dict(payload=body, sha256=ev.digest(body)), ensure_ascii=False))
    else:
        name, body, _ = history[-1]
    accepted = [r for r in report['提前写入的实现'] if (r['path'], r['sha256']) in inputs]
    resolved = dict(report, 已归属=report['已归属'] + accepted, 提前写入的实现=[],
                    未归属=[r for r in report['未归属'] if (r['path'], r['sha256']) not in flagged],
                    已弃用=[r for r in report['提前写入的实现'] if (r['path'], r['sha256']) in discarded])
    refusals = sorted(path for path, row in registered.items() if same_refusal(row, scope)
                      and (path not in body['files'] or path == body['refusal']))
    if missing is not None:
        refusals = missing
    entry = dict(inventory=ev.digest(body), refusals=refusals, admission=INTAKES + '/' + ev.digest(result) + '.json', report=resolved)
    ev.publish_immutable(root, name + '.admissions/' + ev.digest(entry) + '.json',
                         json.dumps(entry, ensure_ascii=False))
