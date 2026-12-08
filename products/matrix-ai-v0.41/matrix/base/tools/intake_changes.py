"""Workspace inventory for a recorded engineering refusal. CLI only."""
from fnmatch import fnmatchcase
import hashlib
import json
import os
import sqlite3
from pathlib import Path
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


def scan(root):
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
                        path = Path(child.path)
                        check_time()
                        entries += 1
                        if entries > MAX_ENTRIES:
                            raise ScanLimit('条目数上限')
                        try:
                            stamp = path.lstat()
                            if stat.S_ISDIR(stamp.st_mode):
                                pending.append(path)
                                continue
                            rel = path.relative_to(root).as_posix()
                            value = read_entry(path, rel, stamp)
                            after = path.lstat()
                            if not os.path.samestat(stamp, after) or stamp.st_ctime_ns != after.st_ctime_ns:
                                raise ValueError('file changed during scan')
                            files[rel] = value
                        except (OSError, ValueError) as error:
                            failed(path, error)
            except (OSError, ValueError) as error:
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
        internal = {name, *registered}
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
                if ref['path'].endswith(('/', '\\')):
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
                        _, approved = gate.items.source(root, ref)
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
    except (OSError, ValueError, KeyError, TypeError, AttributeError, sqlite3.Error) as error:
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
        ev.verify_ref(root, dict(ref, path=path))
        item = (path, ref['sha256'])
        included = any(r['path'].endswith(('/', '\\')) and path.startswith(gate.disk_name(root, r['path']) + '/')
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
