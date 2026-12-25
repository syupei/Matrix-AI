"""Known pre-guard ledgers and identity-free evidence. Only trusted distribution code runs here."""
from contextlib import closing
import hashlib
import importlib.util
import json
import re
from pathlib import Path
import sqlite3
import tempfile


def sibling(name):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(name + '.py'))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


U = sibling('upgrade_precheck')
store = sibling('ledger_store')
guard = sibling('write_guard')
VERSIONS = U.LEGACY
ARCHIVE = 'management/legacy/v0.38/'
INDEX = U.ARCHIVE_INDEX
IDENTITY = 'management/project-identity.json'


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def target_schema(kind, scratch):
    require(scratch is not None, '缺项目外临时目录')
    # Ask the trusted writer for its exact DDL on a fresh, disposable ledger.
    # No SQL from a project or a journal is executed.
    with tempfile.TemporaryDirectory(dir=scratch) as temp:
        root = Path(temp).resolve()
        path = root / store.KINDS[kind][0]
        path.parent.mkdir(parents=True)
        if kind == 'tasks':
            db = sibling('pm_tasks').connect(root)
        elif kind == 'coordination':
            sibling('coordination').execute(root, dict(op='init', config=dict(
                protocol='professional-collaboration/0.1', authorization='upgrade', frontdoor_id='upgrade')))
            db = sqlite3.connect(path)
        elif kind == 'credentials':
            db = guard.connect_ledger(None, path, sibling('tool_gateway').SCHEMA)
        else:
            raise ValueError('未知迁移库')
        with closing(db):
            return U.schema(db)


def additions(expected):
    return [(typ, name, sql) for typ, name, table, sql in expected
            if typ == 'trigger' or (typ == 'table' and name == 'write_grants')]


def inspect_db(db, kind, expected=None, supplement_rows=(), incident_baseline=None):
    actual = U.normalized(U.schema(db))
    if expected is None:
        location = db.execute('PRAGMA database_list').fetchone()[2]
        require(location, '缺台账位置')
        with U.scratch(Path(location).resolve().parents[2]) as temp:
            expected = target_schema(kind, temp)
    protected = actual == U.normalized(expected)
    require(protected or actual == U.normalized(expected, True), '迁移结构不符：' + kind)
    require(db.execute('PRAGMA integrity_check').fetchall() == [('ok',)], '台账完整性异常：' + kind)
    schema = guard.schema_rows(db)
    prior = [r for r in schema if r[0] != 'trigger' and r[2] != 'write_grants']
    rows = U.fingerprint(db, supplement_rows if kind == 'tasks' else (), incident_baseline)
    if protected and kind == 'tasks':
        require(rows.pop('write_grants')['count'] == 0, '已有写授权，不可退回')
    return dict(protected=protected, schema=guard.schema_digest(schema), original=guard.schema_digest(prior),
                fingerprint=U.digest(rows))


def credentials(root, installed):
    result = sibling('tool_gateway').review_ledger(root)
    seal = guard.protected_writes(root).get(store.CREDENTIALS)
    if installed in VERSIONS:
        require(not result['protected'] and not seal, '凭据库与原版不符')
    else:
        require(result['protected'] and seal == result['schema'], '凭据库保护或留底不符')
    return dict(result, matched=True)


def check_db(db, kind, before, expected=None, supplement_rows=()):
    current = inspect_db(db, kind, expected, supplement_rows, before.get('incident_baseline'))
    fingerprint = before['fingerprint'] if kind == 'credentials' else U.digest(before['rows'])
    require(current['original'] == before.get('original', before['schema']) and current['fingerprint'] == fingerprint,
            '原结构、业务行或序列发生变化：' + kind)
    if before.get('protected'):
        require(current['protected'] and current['schema'] == before['schema'], '凭据库保护结构变化')
    return current


def change(root, kind, before, reverse=False, resume=False, scratch=None):
    ledger = store.open_store(root, kind)
    require(not store.missing(ledger) and callable(getattr(ledger, '_migration', None)), '缺迁移能力')
    if scratch is None:
        with U.scratch(root) as temp:
            expected = target_schema(kind, temp)
    else:
        expected = target_schema(kind, scratch)
    with ledger._migration() as db:
        current = check_db(db, kind, before, expected)
        objects = additions(expected)
        if current['protected'] == reverse:
            if reverse:
                for typ, name, sql in reversed(objects):
                    db.execute(f'DROP {typ} "{name}"')
            else:
                guard.initialize_schema(db, [sql for typ, _, sql in objects if typ == 'table'])
        else:
            require(resume, '结构变化没有对应日志：' + kind)
        result = check_db(db, kind, before, expected)
        require(result['protected'] != reverse, '迁移后结构不符')
    return dict(result, objects=[name for _, name, _ in objects])


def migrate_copy(root, ledgers):
    for kind, before in ledgers.items():
        if before['state'] == 'migrate':
            require(kind in ('tasks', 'coordination'), '禁止迁移此副本')
            change(root, kind, before, scratch=root.parent)


def migrate(transaction, kind, state, permit, reverse):
    require(permit is not None and permit.authorize(transaction, kind, reverse) is True, '缺本次迁移许可')
    doc = U.transaction_plan(transaction)
    require(doc['transaction'] == transaction.name and doc['plan']['category'] == 'large'
            and doc['plan']['installed'] in VERSIONS and needs(doc).get(kind) == state, '迁移计划不符')
    root = Path(doc['plan']['target'])
    if kind == 'archive':
        require(not any((root / 'management/project-chain').glob('*')), '新链有记录，不可撤身份')
        return state
    try:
        return change(root, kind, state, reverse, resume=True, scratch=transaction.parent)
    except (OSError, sqlite3.Error, ValueError):
        if kind == 'credentials':
            raise ValueError('凭据库迁移未通过') from None
        raise


def registrations(project):
    """Collect the exact, content-addressed closure, including per-review source roots."""
    root = project.root
    names = {p for p in project.meta if project.file(p)}
    require(not any(p.startswith(('management/project-chain/', 'management/legacy/')) or p == IDENTITY
                    for p in names), '旧版混入身份、登记链或封存件')
    roots = {''}
    for name in names:
        if name.startswith('management/review-sources/') and '/management/' in name:
            roots.add(name.split('/management/', 1)[0] + '/')
    files, deny, bundles = {}, {}, {}
    ev = U.load(Path(__file__).resolve().parents[2] / 'base/tools/review_evidence.py')

    def deny_source(source, message):
        require(U.safe(source), '旧答复路径不符')
        identity = dict(source=source, response_id=message)
        deny[U.digest(identity)] = identity

    # 已录未绑也有独立答复包。以请求记录交叉核对来源、消息号和实际成员。
    for item in project.jobs.values():
        if item['identity']['purpose'] != 'human_attention':
            continue
        row = item['data']
        ref = row['response_bundle']
        require(ref['path'] in project.copied and U.sha(root / ref['path']) == ref['sha256'], '旧答复包引用不符')
        manifest = U.read(root / ref['path'])
        source, message = row['response'], row.get('response_id')
        require(manifest['context'] == row['response_identity'] == dict(source=source, response_id=message)
                and row['response_ref']['path'] == source
                and dict(logical_path=source, sha256=row['response_ref']['sha256']) in manifest['files'],
                '旧答复包与请求不符')
        deny_source(source, message)
        deny_source(str(Path(ref['path']).parent / 'files' / source), message)
    for prefix in sorted(roots):
        base = prefix + 'management/'
        records = {p for p in names if p.startswith((base + 'stage-receipts/', base + 'review-bindings/'))
                   and not Path(p).name.endswith('.publish.lock')}
        found = set()
        require(not any(p.startswith((base + 'project-chain/', base + 'project-identity.json')) for p in names),
                '旧登记混入新链')
        for path in sorted(names):
            if not path.startswith(base + 'evidence/') or path.count('/') != base.count('/') + 2:
                continue
            if not path.endswith('/manifest.json'):
                continue
            manifest = U.read(root / path)
            context = manifest['context']
            require('project_id' not in context, '证据混入新链')
            if 'source' in context and 'response_id' in context:
                deny_source(context['source'], context['response_id'])
            if 'state_path' not in context and context.get('format') != 'matrix-review-binding/1':
                continue
            sha = U.sha(root / path)
            directory = base + 'evidence/' + U.digest(manifest) + '/'
            require(path == directory + 'manifest.json', '旧证据位置不符')
            members = {path: sha}
            for member in manifest['files']:
                logical = member['logical_path']
                require(U.safe(logical), '非法旧证据路径')
                name = directory + 'files/' + logical
                project.fetch(name)
                require(name not in members and name in project.copied and U.sha(root / name) == member['sha256'],
                        '旧证据丢失或变化')
                members[name] = member['sha256']
            require(set(members) == {n for n in names if n.startswith(directory)}, '旧证据成员不符')
            if 'state_path' in context:
                record = base + 'stage-receipts/' + sha + '.json'
                state = context['state_path']
                require(directory + 'files/' + state in members, '缺阶段状态')
                body = U.read(root / (directory + 'files/' + state))
                require(state == 'management/stage-reviews/' + U.digest(body) + '/state.json'
                        and body['role'] == context['role'] and body['current'] == context['stage']
                        and body['scope'] == context['scope'] and body.get('tone_contract') == context.get('tone_contract'),
                        '阶段状态不符')
            else:
                response = context['response']
                require(U.safe(response['path']), '答复路径不符')
                identity = dict(source=response['path'], response_id=response.get('response_id'))
                key = U.digest(identity)
                record = base + 'review-bindings/' + key + '.json'
                for source in (response['path'], prefix + response['path'],
                               'management/review-sources/' + context['request_id'] + '/' + response['path']):
                    deny_source(source, identity['response_id'])
                for ref in (context['display'], response):
                    require(members[directory + 'files/' + ref['path']] == ref['sha256'], '展示或答复引用不符')
            require(record in records and record in project.copied, '缺旧登记')
            files[record] = U.sha(root / record)
            found.add(record)
            bundles[directory] = members
        require(records == found, '旧登记缺证据或文件名不符')
    # 同一来源还可能被其他包或多层快照收录。只传播原消息号，不按原话封禁。
    origins = {}
    for identity in list(deny.values()):
        for logical in ev.response_origins(identity['source']):
            deny_source(logical, identity['response_id'])
            origins.setdefault(U.alias(logical), []).append(identity['response_id'])
    for name in names:
        for logical in ev.response_origins(name):
            if logical != name:
                for message in origins.get(U.alias(logical), ()):
                    deny_source(name, message)
    if files or deny or project.store.TASKS in names:
        return dict(records=files, bundles=bundles, denied=deny)


def verify_original(root, ev):
    """Run only in the restricted original-version process."""
    for base in [root, *(p.parent for p in (root / 'management/review-sources').rglob('management') if p.is_dir())]:
        for file in (base / 'management/stage-receipts').glob('*.json'):
            ref = U.read(file)['bundle']
            view, manifest = ev.stage_receipt(base, ref)
            # The old stage gate intentionally keeps immutable references outside
            # the captured view. Resolve them against the original authority.
            for member in manifest['files']:
                name = member['logical_path']
                path = ev.file(view, name)
                if name.startswith('management/review-bindings/'):
                    ev.verify_ref(base, dict(path=name, sha256=member['sha256']))
                if path.suffix not in ('.json', '.md'):
                    continue
                source = path.read_text(encoding='utf-8')
                block = re.search(r'^```tone-contract\s*\n(.*?)^```\s*$', source, re.M | re.S)
                if not block and path.suffix != '.json':
                    continue
                try:
                    body = json.loads(block[1] if block else source)
                except json.JSONDecodeError:
                    continue
                for item in U.references(body):
                    if item['path'].startswith(('management/evidence/', 'management/stage-receipts/')):
                        ev.verify_ref(base, item)
            require(file.stem == ref['sha256'], '旧回执文件名错误')
        for path in (base / 'management/evidence').glob('*/manifest.json'):
            ref = dict(path=path.relative_to(base).as_posix(), sha256=U.sha(path))
            view, manifest = ev.verify_bundle(base, ref)
            binding = manifest['context']
            if binding.get('format') == 'matrix-review-binding/1':
                ev.check_review_binding(binding)
                ev.verify_response_registration(base, binding)
                response = binding['response']
                require(ev.response_message(view, response['path'], response.get('response_id')) == binding['quote'].strip(),
                        '旧答复原文不符')


def archive_steps(tx, plan, saved, add):
    data = plan['archive']
    records, bundles = data['records'], data['bundles']
    members = {p: h for group in bundles.values() for p, h in group.items()}
    files = records | members
    # A retained bundle can in turn reference another. Compute the transitive
    # set before removing anything. Search the complete non-private backup.
    shared = set()
    keys = {d: (Path(d).name.encode(), items[d + 'manifest.json'].encode()) for d, items in bundles.items()}
    def scan(names):
        for name in names:
            if len(shared) == len(keys):
                break
            with U.transaction_stream(tx, 'backup/' + name) as stream:
                tail = b''
                while chunk := stream.read(1024 * 1024):
                    raw = tail + chunk
                    shared.update(d for d, tokens in keys.items() if any(k in raw for k in tokens))
                    tail = raw[-63:]
    scan(saved['files'].keys() - files.keys())
    scanned = set()
    while shared - scanned:
        directory = next(iter(shared - scanned))
        scanned.add(directory)
        scan(bundles[directory])
    retained = {p for d in shared for p in bundles[d]}
    for name, sha in sorted(files.items()):
        require(saved['files'].get(name) == sha, '封存前原件变化')
        add(ARCHIVE + name, U.transaction_bytes(tx, 'backup/' + name), 'archive', mode=0o400)
    index = dict(transaction=tx.name, files=files, retained=sorted(retained), denied=data['denied'])
    raw = json.dumps(index, ensure_ascii=False, sort_keys=True).encode()
    add(INDEX, raw, 'archive', mode=0o400)
    for name in sorted(files.keys() - retained):
        add(name, None, 'archive')
    # Generate once inside the transaction. The journal pins these exact bytes
    # before publishing them. No live identity is regenerated on recovery.
    with tempfile.TemporaryDirectory(dir=tx.parent) as tmp:
        root = Path(tmp)
        (root / 'management').mkdir()
        (root / U.RECEIPT).write_text(json.dumps(dict(package=plan['candidate'])))
        ev = U.load(Path(__file__).resolve().parents[2] / 'base/tools/review_evidence.py')
        ev.project_identity(root, create=True)
        add(IDENTITY, (root / IDENTITY).read_bytes(), 'archive')
    return hashlib.sha256(raw).hexdigest()


def needs(doc):
    plan = doc['plan']
    result = {k: v for k, v in plan['ledgers'].items() if v['state'] == 'migrate'}
    if plan.get('trusted_review_required') and plan['installed'] in VERSIONS:
        result['credentials'] = doc['stopped']['credentials']
    if plan.get('archive'):
        result['archive'] = {s['path']: s['after'] for s in doc['steps'] if s['path'] in (INDEX, IDENTITY)}
    return result


def boundary(root, copy, doc, rows, reverse, final, supplement_rows=()):
    """Allow two structures only between a matching intent and its completion."""
    path = root / store.CREDENTIALS
    require((path.exists() or path.is_symlink()) == bool(doc['plan'].get('trusted_review_required')),
            '凭据库存在状态已变')
    if doc['plan'].get('trusted_review_required'):
        proof = doc['stopped'].get('credentials')
        require(proof and proof.get('matched') and not proof['active'] and not proof['pending'], '缺凭据复核证明')
        if doc['plan']['installed'] not in VERSIONS:
            require(credentials(root, doc['plan']['installed']) == proof, '凭据库留底或业务行发生变化')
    elif any(p.exists() or p.is_symlink() for p in (Path(str(path) + suffix) for suffix in U.SIDECARS)):
        raise ValueError('凭据库旁件出现')
    for kind, state in needs(doc).items():
        if kind == 'archive':
            if reverse:
                require(not any((root / 'management/project-chain').glob('*')), '新链有记录，不可退回')
            continue
        if kind == 'credentials':
            current = sibling('tool_gateway').review_ledger(root, before=state)
            require(not current['active'] and not current['pending'], '凭据仍在使用')
        else:
            path = copy / state['path']
            with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
                db.execute('PRAGMA trusted_schema=OFF')
                current = check_db(db, kind, state, target_schema(kind, copy.parent), supplement_rows)
        allowed = {False}
        for row in rows:
            if row.get('kind') != kind:
                continue
            if row['event'] == 'migrating':
                allowed.add(not row['reverse'])
            if row['event'] == 'migrated':
                allowed = {not row['reverse']}
                if current['protected'] in allowed:
                    require(current['schema'] == row['after']['schema'], '迁移留痕不符')
        require(current['protected'] in allowed and (not final or current['protected'] != reverse),
                '台账结构与迁移日志不符：' + kind)
