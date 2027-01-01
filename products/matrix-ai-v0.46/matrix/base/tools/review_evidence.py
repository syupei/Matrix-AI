"""Immutable evidence bundles and display/response bindings shared by consumer tools.

These checks bind bytes and scope; host authentication still establishes who acted.
"""
import base64
import hashlib
import copy
from functools import lru_cache
import importlib.util
import secrets
import shutil
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import struct
import tempfile
import unicodedata
import os
try:
    import fcntl
except ImportError:
    fcntl = None
import zlib
import contextvars
import contextlib
import sys
from types import ModuleType

# Several consumer tools load this helper by file path. Share read tracking across those
# module instances so a nested gate cannot silently escape its caller's snapshot.
_shared = sys.modules.setdefault('_matrix_evidence_reads', ModuleType('_matrix_evidence_reads'))
if not hasattr(_shared, 'collectors'):
    _shared.collectors = contextvars.ContextVar('matrix_evidence_reads', default=())
if not hasattr(_shared, 'project_locks'):
    _shared.project_locks = contextvars.ContextVar('matrix_project_locks', default=())


if not hasattr(_shared, 'chain_memo'):
    _shared.chain_memo = contextvars.ContextVar('matrix_chain_memo', default=None)
if not hasattr(_shared, 'tone_modules'):
    _shared.tone_modules = {}


if not hasattr(_shared, 'pm_batch'):
    _shared.pm_batch = contextvars.ContextVar('matrix_pm_batch', default=None)


@contextlib.contextmanager
def staged_batch(root):
    """Keep command-visible evidence private until its SQLite transaction commits."""
    with tempfile.TemporaryDirectory(prefix='matrix-pm-batch-') as directory:
        batch = dict(root=root, staging=Path(directory).resolve(), files={}, refs=[], bundles=[])
        token = _shared.pm_batch.set(batch)
        try:
            yield batch
        finally:
            _shared.pm_batch.reset(token)


def active_batch(root):
    batch = _shared.pm_batch.get()
    return batch if batch and batch['root'] == Path(root).resolve() else None


def staged_path(root, name):
    batch = active_batch(root)
    if batch and name in batch['files']:
        return batch['staging'] / name
    return Path(root) / name


def batch_file(root, name, payload, *, mutable=False):
    maintenance(root)
    payload = payload.encode() if isinstance(payload, str) else payload
    batch = active_batch(root)
    if not batch:
        return publish_immutable(root, name, payload)
    rel = Path(name)
    require(not rel.is_absolute() and '..' not in rel.parts, 'unsafe staged destination')
    if not mutable and staged_path(root, name).exists():
        require(file(root, name).read_bytes() == payload, 'immutable file differs: ' + name)
    target = batch['staging'] / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(payload)
    batch['files'][name] = mutable
    return ref(root, name)


def batch_payload(batch):
    for name in batch['bundles']:
        manifest = name + '/manifest.json'
        verify_bundle(batch['staging'], ref(batch['staging'], manifest))
    return dict(files=[(name, mutable, base64.b64encode((batch['staging'] / name).read_bytes()).decode('ascii'))
                       for name, mutable in batch['files'].items()], refs=batch['refs'], bundles=batch['bundles'])


@contextlib.contextmanager
def command_context():
    """Share verified chains across nested tools, never across PM commands."""
    if _shared.chain_memo.get() is not None:
        yield
        return
    token = _shared.chain_memo.set({})
    try:
        yield
    finally:
        _shared.chain_memo.reset(token)


def invalidate_chain_memo():
    memo = _shared.chain_memo.get()
    if memo is not None:
        memo.clear()


def tone_module():
    """One execution of this exact helper file across importlib evidence copies."""
    path = str(Path(__file__).with_name('tone_contract.py').resolve())
    if path not in _shared.tone_modules:
        spec = importlib.util.spec_from_file_location('evidence_tone', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _shared.tone_modules[path] = module
    return _shared.tone_modules[path]


def chain_dependency_paths(root, paths):
    # Include ancestors: a new parent symlink can alias an unchanged target inode.
    names = set()
    for path in paths:
        while path != root:
            names.add(str(path))
            path = path.parent
    return sorted(names)


def chain_fingerprint(paths):
    try:
        return tuple((path, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns,
                      st.st_ctime_ns, st.st_mode, st.st_nlink)
                     for path in paths for st in (os.lstat(path),))
    except (OSError, ValueError):
        return None  # Replay the original validator and its original error.


@contextlib.contextmanager
def track_reads():
    reads = {}
    token = _shared.collectors.set((*_shared.collectors.get(), reads))
    try:
        yield reads
    finally:
        _shared.collectors.reset(token)


def note_read(path):
    path = Path(path).resolve()
    for collector in _shared.collectors.get():
        sha = hashlib.sha256(path.read_bytes()).hexdigest()
        old = collector.setdefault(path, sha)
        require(old == sha, 'evidence changed while the gate was reading it: ' + str(path))


def require(ok, message):
    if not ok:
        raise ValueError(message)


def digest(data):
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def root_reference(root, name):
    """Resolve a root-labelled reference. Unlabelled references use the project root."""
    root = Path(root).resolve()
    require(isinstance(name, str) and name.strip(), 'project file path required')
    label, separator, tail = name.partition(':')
    if not separator or '/' in label:
        label, tail = 'project', name
    require(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]*', label), 'invalid write root label')
    rel = Path(tail)
    require(not rel.is_absolute() and '..' not in rel.parts,
            'project-relative path required: ' + name)
    folder = root
    if label != 'project':
        registry = root / 'management/write-roots.json'
        require(registry.is_file(), 'unregistered write root: ' + label)
        mapping = json.loads(file(root, 'management/write-roots.json').read_text()).get('business', {})
        require(isinstance(mapping.get(label), str), 'unregistered write root: ' + label)
        registered = root / mapping[label]
        folder = Path(os.path.abspath(registered))
        require(folder.is_dir() and folder == registered.resolve(), 'unsafe write root: ' + label)
    path = folder / rel
    require(path.resolve().is_relative_to(folder)
            and not any(p.is_symlink() for p in [path, *path.parents] if folder in p.parents),
            'missing or unsafe project file: ' + name)
    return label, folder, rel


def scratch_references(root, references):
    root = Path(root).resolve()
    names = set()
    for item in references:
        name = item.get('path') if isinstance(item, dict) else item
        if not isinstance(name, str):
            continue
        lexical = Path(name.removeprefix('project:')).as_posix()
        try:
            _, folder, relative = root_reference(root, name)
            path = folder / relative
            if path.is_relative_to(root):
                lexical = path.relative_to(root).as_posix()
        except (OSError, ValueError):
            pass
        while frozen := re.fullmatch(r'management/evidence/[0-9a-f]{64}/files/(.+)', lexical, re.IGNORECASE):
            lexical = frozen[1]
        if tuple(part.casefold() for part in Path(lexical).parts[:2]) == ('management', 'scratch'):
            names.add(name)
    return sorted(names)


def relative_reference(label, folder, path):
    relative = path.relative_to(folder).as_posix()
    return relative if label == 'project' else label + ':' + relative


def file(root, name):
    root = Path(root).resolve()
    label, folder, rel = root_reference(root, name)
    path = staged_path(root, rel.as_posix()) if label == 'project' else folder / rel
    require(path.is_file() and path.stat().st_nlink == 1, 'missing or unsafe project file: ' + name)
    note_read(path)
    return path


def ref(root, name):
    return {'path': name, 'sha256': hashlib.sha256(file(root, name).read_bytes()).hexdigest()}


@contextlib.contextmanager
def publication_lock(guard, *, readonly=False):
    """Keep publication serialized on POSIX and Windows; never fall back to no lock."""
    if fcntl is not None:
        fcntl.flock(guard.fileno(), fcntl.LOCK_SH if readonly else fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(guard.fileno(), fcntl.LOCK_UN)
    else:
        try:
            import msvcrt
        except ImportError as error:
            raise ValueError('immutable publication requires a supported file-lock backend') from error
        # Windows byte-range locks may extend beyond EOF. Always lock the same byte,
        # including for a newly created empty guard. LK_LOCK fails after its bounded
        # retries; a timeout must not turn into an unprotected publication.
        guard.seek(0)
        msvcrt.locking(guard.fileno(), msvcrt.LK_RLCK if readonly else msvcrt.LK_LOCK, 1)
        try:
            yield
        finally:
            guard.seek(0)
            msvcrt.locking(guard.fileno(), msvcrt.LK_UNLCK, 1)


def publish_immutable(root, name, payload):
    maintenance(root)
    """Atomically publish complete bytes; concurrent same-byte publishers never rewrite."""
    root=Path(root).resolve()
    require(isinstance(name,str) and name.strip(),'project file path required')
    rel=Path(name)
    require(not rel.is_absolute() and '..' not in rel.parts,'project-relative path required: '+name)
    require(isinstance(payload,(bytes,str)),'immutable publication needs bytes or text')
    payload=payload.encode('utf-8') if isinstance(payload,str) else payload
    target=root/rel;parent=target.parent
    require(parent.resolve().is_relative_to(root) and not any(p.is_symlink() for p in [parent,*parent.parents]
            if p!=root and root in p.parents),'unsafe immutable publication directory')
    parent.mkdir(parents=True,exist_ok=True)
    lock=parent/('.'+target.name+'.publish.lock')
    descriptor=os.open(lock,os.O_CREAT|os.O_RDWR|getattr(os,'O_NOFOLLOW',0),0o600)
    with os.fdopen(descriptor,'r+b') as guard:
        require(os.fstat(guard.fileno()).st_nlink==1,'unsafe immutable publication lock')
        with publication_lock(guard):
            if target.exists() or target.is_symlink():
                require(file(root,name).read_bytes()==payload,'immutable file differs: '+name)
                return ref(root,name)
            temporary=None
            try:
                with tempfile.NamedTemporaryFile(prefix='.'+target.name+'-',suffix='.publish',dir=parent,delete=False) as stream:
                    temporary=Path(stream.name)
                    stream.write(payload);stream.flush();os.fsync(stream.fileno())
                # The stable per-destination lock serializes all framework publishers.
                # The target becomes visible only after its complete temporary file exists.
                invalidate_chain_memo()
                os.replace(temporary,target)
                temporary=None
                if name == IDENTITY_PATH:
                    from importlib.util import module_from_spec, spec_from_file_location
                    source = Path(__file__).resolve().parents[2] / 'orchestration/tools/write_guard.py'
                    spec = spec_from_file_location('identity_write_guard', source)
                    guard = module_from_spec(spec)
                    spec.loader.exec_module(guard)
                    guard.record_write(root, name, guard.sha(target), 'project_identity')
            finally:
                if temporary is not None:temporary.unlink(missing_ok=True)
    return ref(root,name)



IDENTITY_PATH = 'management/project-identity.json'


def utc_now():
    return datetime.now(timezone.utc).isoformat()


@contextlib.contextmanager
def project_lock(root, *, existing_only=False):
    """Serialize identity, bundle and chain publication across tools and processes."""
    root = Path(root).resolve()
    key = str(root)
    if key in _shared.project_locks.get():
        yield
        return
    parent = root / 'management'
    require(parent.resolve().is_relative_to(root) and not parent.is_symlink(), 'unsafe project ledger directory')
    if not existing_only:
        parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_RDONLY if existing_only else os.O_CREAT | os.O_RDWR
    fd = os.open(parent / '.project-ledger.lock', flags | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    with os.fdopen(fd, 'rb' if existing_only else 'r+b') as guard:
        require(os.fstat(guard.fileno()).st_nlink == 1, 'unsafe project ledger lock')
        with publication_lock(guard, readonly=existing_only):
            token = _shared.project_locks.set((*_shared.project_locks.get(), key))
            try:
                yield
            finally:
                _shared.project_locks.reset(token)


if not hasattr(_shared, 'EvidenceIntegrityError'):
    class EvidenceIntegrityError(ValueError):
        pass
    _shared.EvidenceIntegrityError = EvidenceIntegrityError
else:
    EvidenceIntegrityError = _shared.EvidenceIntegrityError


if not hasattr(_shared, 'supplement'):
    _shared.supplement = contextvars.ContextVar('matrix_supplement', default=None)


def supplement_context(generation, item):
    key = 'upgrade-' + digest([generation, item['id']])[:32]
    return dict(transaction=generation, item=item['id'], task_id=item['task'], attention_id=key,
                **{k: item[k] for k in ('purpose', 'authority', 'scope', 'object', 'difference')})


def supplement_paths(context):
    base = 'management/supplements/' + context['attention_id'] + '/'
    return base + 'display.json', base + 'response.json'


RESTORE_REVIEW = '补件用途已失效，请恢复原件和原任务依据后重试原复核请求。新版本须另行接入和审阅'


def restriction_reason(state, blocked):
    for key in state.get('reviewed', ()):
        if key not in state['references'] and blocked.intersection(state['impact']['by_item'][key]):
            return RESTORE_REVIEW
    return '升级后需先补件并复核该任务或上游。先看 management/upgrade/ 里本次升级的清单：列在清单里的旧确认不能沿用，要先做补件展示，再请原决定人答'


def supplement_item(state, command):
    item = next((i for i in state['impact']['items'] if i['id'] == command.get('item')), None)
    op = command.get('op')
    require(item and command.get('transaction') == state['generation']
            and command.get('task_id') == item['task'] and command.get('purpose') == item['purpose']
            and op in ('human_attention', 'human_review', 'upgrade_evidence', 'upgrade_review'), '维护补件不在白名单')
    if state.get('resolved') or item['id'] in state.get('reviewed', ()):
        require(item['id'] in state.get('references', {}), RESTORE_REVIEW)
        require(op in ('upgrade_review', 'human_review'), '请用原复核请求重试，不能替换已封存的答复')
    context = supplement_context(state['generation'], item)
    key = context['attention_id']
    display, response = supplement_paths(context)
    if op.startswith('human_'):
        require(command.get('scope') == item['scope'], '补件范围不符')
        if op == 'human_attention':
            require(command.get('id') == key and command.get('kind') == 'confirmation'
                    and (command.get('response') == response if 'response' in command else command.get('display') == display)
                    and not set(command).intersection(('inputs','delivery_display','intake_id','resume_page','review_purpose')),
                    '必须只展示本次补件')
        else:
            require(command.get('attention_id') == key and command.get('person') == item['authority']
                    and command.get('outcome') == 'approved', '须引用本次补件展示和真实答复')
    return item, context


def check_display(root, context):
    display, response = supplement_paths(context)
    require(json.loads(file(root, display).read_bytes()) == context, '须展示本事务的对象、用途和缺项差额')
    current = ref(root, display)
    if any(row['item'] == context['item'] and row['action'] == 'display'
           for row in supplement_proofs(root, context['transaction'])):
        require(current == verified_display(root, context), '补件展示重试须与首次封存逐字节一致')
    else:
        require(not (Path(root) / response).exists(), '先展示再取得新答复')
    return current


def check_answer(root, context, binding):
    check_review_binding(binding, person=context['authority'], scope=context['scope'])
    require(binding['request_id'] == context['attention_id'] and binding.get('purpose') == context['purpose'],
            '答复须绑定本次补件和用途')
    display, source = supplement_paths(context)
    response = binding['response']
    require(binding['display'] == ref(root, display) and response['path'] == source
            and json.loads(file(root, display).read_bytes()) == context, '补件展示或答复来源不符')
    message = response_row(verify_ref(root, response).read_text(), response.get('response_id'))
    require(message.get('person') == context['authority'] and message.get('request_id') == context['attention_id']
            and message.get('display_sha256') == binding['display']['sha256']
            and message['text'].strip() == binding['quote']
            and reply_words(binding['quote']) in {reply_words(w) for w in (*CONFIRM_WORDS, '同意', '批准')},
            '原消息答复人、展示或确认原话不符')


def supplement_proofs(root, generation):
    path = Path(root) / 'management/write-control/protected-writes.jsonl'
    for line in path.read_bytes().splitlines():
        if b'"upgrade_supplement"' in line:
            row = json.loads(line)
            require(isinstance(row, dict), '补件留底格式损坏')
            if row.get('tool') == 'upgrade_supplement' and row.get('generation') == generation:
                require(all(isinstance(row.get(k), str) and row[k] for k in ('file','sha256','item','action'))
                        and row['action'] in ('display','answer','submitted','review')
                        and isinstance(row.get('records'), list)
                        and all(isinstance(record, list) and len(record) == 3 and
                                all(isinstance(field, str) for field in record) for record in row['records']),
                        '补件留底缺项或格式错误')
                yield row


def proof_ref(row):
    return dict(path=row['file'], sha256=row['sha256'])


def verified_display(root, context):
    for row in supplement_proofs(root, context['transaction']):
        if row['item'] == context['item'] and row['action'] == 'display':
            value = proof_ref(row)
            registered_project_ref(root, value, 'bundle')
            view, manifest = verify_bundle(root, value)
            display = supplement_paths(context)[0]
            require(json.loads(file(view, display).read_bytes()) == context
                    and len(manifest['files']) == 1, '展示与缺项不符')
            return ref(view, display)
    raise ValueError('请先封存对应的补件展示')


@contextlib.contextmanager
def supplement(root, command):
    root = Path(root).resolve()
    require(maintenance(root, reviewing=True), '没有升级事务')
    with project_lock(root):
        state = maintenance(root, reviewing=True)
        item, context = supplement_item(state, command)
        require(item.get('authority') and item.get('scope') and item.get('object') and item.get('difference'),
                '补件缺决定人、范围、对象或差额')
        token = _shared.supplement.set((root, state['generation']))
        try:
            yield item, context
        finally:
            _shared.supplement.reset(token)


def supplement_review(root, context, binding):
    require(not _ledger_store().open_store(Path(root), 'tasks').exists(), '团队补件须经前台实际人审')
    check_answer(root, context, binding)
    require(verified_display(root, context) == binding['display'], '展示版本不符')
    for row in supplement_proofs(root, context['transaction']):
        if row['item'] == context['item'] and row['action'] == 'submitted':
            value = proof_ref(row)
            prior = verified_review(root, context, value)
            require(dict(binding, project_id=prior['project_id']) == prior, '补件答复重试须与首次封存一致')
            return value
    return review_receipt(root, binding)


def verified_review(root, context, value):
    registered_project_ref(root, value, 'bundle')
    view, manifest = verify_bundle(root, value)
    binding = manifest['context']
    check_answer(view, context, binding)
    require(verified_display(root, context) == binding['display'], '展示版本不符')
    verify_human_receipt(root, value, resume=context['purpose'] == 'resume')
    verify_response_registration(root, binding)
    return binding


def remaining(root, generation, items, updated=None, reviewed=None):
    wanted = {i['id']: i for i in items}
    failed = []
    submitted = {}
    for row in supplement_proofs(root, generation):
        if row['action'] == 'submitted':
            submitted[row['item']] = row
        if row['action'] != 'review':
            continue
        item = wanted.pop(row['item'], None)
        prior = submitted.get(row['item'])
        require(item and prior and row == dict(prior, action='review', gate=digest([item, prior])), '复核用途或对象不符')
        value = proof_ref(row)
        verified_review(root, supplement_context(generation, item), value)
        if reviewed is not None:
            reviewed.append(item['id'])
        if updated is not None:
            if not current_use(root, item, value):
                failed.append(item)
                continue
            updated[item['id']] = value
    return list(wanted.values()) + failed


if not hasattr(_shared, 'rechecking'):
    _shared.rechecking = contextvars.ContextVar('matrix_rechecking', default=())


def current_use(root, item, value):
    # 重放中递归查询按原受限集合处理，不让正在复核的项给自己作证。
    token = _shared.rechecking.set((*_shared.rechecking.get(), root))
    try:
        source = Path(__file__).resolve().parents[2] / 'orchestration/tools/upgrade_replay.py'
        spec = importlib.util.spec_from_file_location('current_use', source)
        replay = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(replay)
        replay.recheck(root, item, value)
        return True
    except (ValueError, KeyError, OSError, TypeError):
        return False
    finally:
        _shared.rechecking.reset(token)


def upgrade_reference(value, root=None):
    """判定只取项目内规范路径和摘要，验真仍检查原引用。"""
    name = value['path']
    path = Path(name.removeprefix('project:'))
    if root is not None:
        _, folder, relative = root_reference(root, name)
        actual = folder / relative
        if actual.is_relative_to(root):
            path = actual.relative_to(root)
            # 大小写不敏感的卷上，同一封存件也只有一个登记名。
            lower = path.as_posix().lower()
            if (lower != path.as_posix() and re.fullmatch('management/evidence/[a-f0-9]{64}/manifest[.]json', lower)
                    and (root / lower).is_file() and actual.samefile(root / lower)):
                path = Path(lower)
    return dict(path=path.as_posix(), sha256=value['sha256'])


def upgrade_decision(project, source, key, data, ref=None, use=None):
    """预检与业务消费共用判定对象、上下文和键。无包的登记按原行取摘要。"""
    stage = data.get('practice_stage') or {}
    require(isinstance(stage, dict), '阶段记录损坏')
    meta = dict(project=project, object=upgrade_reference(ref) if ref else dict(id=key, sha256=digest(data)),
                purpose=use or source, stage=data.get('stage') or stage.get('current'),
                scope=data.get('scope') or stage.get('scope'), authority=data.get('person') or data.get('decider'),
                instance=data.get('instance_id') or data.get('instance') or data.get('executor'))
    if source == 'input':
        meta['task'] = key
    if use == 'human_attention':
        meta['request'] = key
    return digest(meta), meta


def check_impact(impact):
    # 先核原清单，再按复核进度扣减。不能用残缺映射重算出更小的限制集合。
    def valid(value):
        return isinstance(value, str) and value.strip()

    def names(values):
        return isinstance(values, list) and all(valid(v) for v in values)

    error = '维护限制附件缺项或格式错误'
    items, mapping = impact.get('items'), impact.get('by_item')
    require(isinstance(items, list) and isinstance(mapping, dict)
            and names(impact.get('fixed_tasks')) and names(impact.get('affected_tasks')), error)
    affected = set(impact['fixed_tasks'])
    seen = set()
    for item in items:
        require(isinstance(item, dict) and all(valid(item.get(k)) for k in
                ('id', 'purpose', 'task', 'source', 'key', 'authority'))
                and names(item.get('scope')) and item['scope']
                and isinstance(item.get('scope_placeholder', False), bool)
                and isinstance(item.get('object'), dict) and item['object']
                and isinstance(item.get('difference'), dict) and item['difference'], error)
        key = item['id']
        tasks = mapping.get(key)
        require(key not in seen and names(tasks), error)
        if 'affected' in item:
            require(names(item['affected']) and set(item['affected']) == set(tasks), error)
        if 'releases' in item:
            require(names(item['releases']) and set(item['releases']) <= set(tasks), error)
        seen.add(key)
        affected.update(tasks)
    require(seen == set(mapping) and affected == set(impact['affected_tasks']), '维护限制附件影响集合不符')


def maintenance_history(root, current, *, tasks=False):
    """逐代核对限制附件。撤销恢复原留底前缀，同版重装不产生新代次。"""
    if not current:
        return []
    generation = current['generation']
    directory = root / 'management/upgrade'
    expected = {p.parent.name for p in directory.glob('*/released.json')}
    anchors = {}
    last_receipt = None
    for line in (root / 'management/write-control/protected-writes.jsonl').read_bytes().splitlines():
        row = json.loads(line)
        require(isinstance(row, dict), '维护留底格式异常')
        name, tx = row.get('file'), row.get('generation')
        if row.get('tool') in ('upgrade', 'upgrade_supplement'):
            require(isinstance(tx, str) and re.fullmatch('[a-f0-9]{32}', tx), '维护留底事务缺失或损坏')
            expected.add(tx)
            if name == 'management/install-receipt.json':
                require(row.get('tool') == 'upgrade' and row.get('phase') == 'receipt', '维护回执留底事务不符')
                last_receipt = tx
        match = re.fullmatch(r'management/upgrade/([a-f0-9]{32})/(released|active)[.]json', name or '')
        if match:
            require(tx == match[1] and row.get('tool') == 'upgrade', '维护限制留底事务不符')
            if match[2] == 'released':
                anchors[tx] = row.get('sha256')
    require(last_receipt == generation, '维护回执留底事务不符')
    history = []
    for tx in sorted(expected - {generation}):
        path = directory / tx / 'released.json'
        require(path.is_file() and path.resolve() == path, '历次维护限制附件缺失')
        raw = path.read_bytes()
        require(hashlib.sha256(raw).hexdigest() == anchors.get(tx), '历次维护限制留底不符')
        past = json.loads(raw)
        require(isinstance(past, dict) and past.get('generation') == tx and past.get('mode') == 'released'
                and isinstance(past.get('impact'), dict), '历次维护事务不符')
        check_impact(past['impact'])
        if tasks and root not in _shared.rechecking.get():
            impact = past['impact']
            pending = remaining(root, tx, impact['items'], updated={})
            affected = set(impact['fixed_tasks'])
            for item in pending:
                affected.update(impact['by_item'][item['id']])
            past['impact'] = dict(impact, affected_tasks=sorted(affected))
        history.append(past['impact'])
    return history


# 仅隔离试算进程在只读保护生效后设置原回执。现场补件复核另按已提交凭据限定。
if not hasattr(_shared, 'trial_receipt'):
    _shared.trial_receipt = contextvars.ContextVar('matrix_trial_receipt', default=None)
    _shared.stage_recheck = contextvars.ContextVar('matrix_stage_recheck', default=None)


if not hasattr(_shared, 'task_reads'):
    _shared.task_reads = contextvars.ContextVar('matrix_task_reads', default=None)


@contextlib.contextmanager
def task_read():
    """仅在一轮任务查询及其递归判定中复用核验，不随任务图外传。"""
    if _shared.task_reads.get() is not None:
        yield
        return
    token = _shared.task_reads.set({})
    try:
        yield
    finally:
        _shared.task_reads.reset(token)


def _read_maintenance(root, *, tasks=False, reviewing=False):
    cache = _shared.task_reads.get()
    context = (root, reviewing, root in _shared.rechecking.get(), _shared.supplement.get())
    key = ('history', tasks, context)
    if cache is not None and key in cache:
        result = cache[key]
        if isinstance(result, Exception):
            raise ValueError(str(result))
        return result
    try:
        generation_key = ('generation', context)
        if cache is not None and generation_key in cache:
            state = cache[generation_key]
        else:
            state = maintenance(root, reviewing=reviewing)
            if cache is not None:
                cache[generation_key] = state
        past = maintenance_history(root, state, tasks=tasks)
    except (ValueError, OSError, KeyError, TypeError, AttributeError) as error:
        if cache is not None:
            cache[key] = error
        raise
    if cache is not None:
        cache[key] = (state, past)
    return state, past


def stage_impact(root, *, sealing):
    active = list((root / 'management/upgrade').glob('*/active.json'))
    if active:
        require(not sealing and _shared.stage_recheck.get() == (root, active[0].parent.name),
                '项目维护中，先别开工，请查询升级事务')
    current, history = _read_maintenance(root, reviewing=bool(active))
    impact = dict(current.get('impact', {}))
    for past in history:
        for name in ('items', 'denied_replies', 'rectify', 'unknown'):
            impact[name] = impact.get(name, []) + past.get(name, [])
    return impact


def task_maintenance(root):
    """任务投影也核历次留底。前代补件按原事务复核，不把已补的任务重新锁死。"""
    root = Path(root).resolve()
    state, past = _read_maintenance(root, tasks=True)
    if past:
        blocked = set(state['impact']['affected_tasks'])
        for impact in past:
            blocked.update(impact['affected_tasks'])
        state = dict(state, impact=dict(state['impact'], affected_tasks=sorted(blocked)))
    return state


def consumption(root):
    """延迟加载同版关卡，避免与方向合同循环导入。只缓存代码，每次重新核事务。"""
    path = str(Path(__file__).with_name('stage_gate.py').resolve())
    if not hasattr(_shared, 'stage_modules'):
        _shared.stage_modules = {}
    if path not in _shared.stage_modules:
        spec = importlib.util.spec_from_file_location('evidence_gate', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _shared.stage_modules[path] = module
    # 只读复核由共享上下文授权，业务参数不能开启。
    return _shared.stage_modules[path]._StageUse(root, sealing=False)


def use_record(root, source, key, row, reference=None, *, scope=None):
    use = consumption(root)
    if use.impact:
        selected = scope or row.get('scope') or [row.get('task_id') or key]
        use.allow(reference, [selected] if isinstance(selected, str) else selected,
                  source, key=key, context=row)


def _stage_review(root, view, context):
    """只从封存件取展示和答复。P-1 的回执在方向合同内，其他人审在阶段上下文内。"""
    receipt = context.get('confirmation_receipt')
    if context.get('stage') == 'P-1' and context.get('tone_contract'):
        contract = context['tone_contract']
        verify_ref(view, contract)
        receipt = tone_module().read(view, contract['path'])['confirmation']['review_receipt']
    if not receipt:
        # 非人审阶段没有答复身份，仍须完整匹配。
        return context
    binding = check_review_binding(json.loads(verify_ref(root, receipt).read_bytes())['context'])
    return (context['project_id'], context['role'], context['stage'], binding['display']['sha256'],
            response_source(root, dict(source=binding['response']['path'],
                                       response_id=binding['response'].get('response_id'))))


def _same_stage_bundles(root, reference, view, context, impact, purposes):
    """先对账受保护的限制，再按展示和答复匹配。范围和用途仍由原判定检查。"""
    opaque = impact.get('rectify') or impact.get('unknown')
    selected = {(item['object']['path'], item['object']['sha256']) for item in impact['items']
                if item['purpose'] in ('bundle', 'stage', 'stage_check', *purposes)
                and item['object'].get('path')}
    if not opaque and not selected:
        return
    bundles = {(row['ref']['path'], row['ref']['sha256']): row['ref']
               for row in project_chain(root) if row['kind'] == 'bundle'}
    require(selected <= bundles.keys(), 'receipt_unregistered: reference is absent from project chain')
    if opaque:
        # 只有判定键时，缺尾可能留下已签发的阶段回执。它只能补充拒用候选，
        # 不能代替登记链授予资格。下游仍用原包重算判定键。
        registered = {sha for _, sha in bundles}
        for path in (root / 'management/stage-receipts').glob('*.json'):
            if path.stem not in registered:
                row = json.loads(file(root, path.relative_to(root).as_posix()).read_bytes())
                if row.get('project_id') == context.get('project_id'):
                    prior = row['bundle']
                    require(prior['sha256'] == path.stem, 'unregistered or substituted stage evidence')
                    bundles[prior['path'], prior['sha256']] = prior
    current = None
    for key, prior in bundles.items():
        if prior['sha256'] == reference['sha256'] or not opaque and key not in selected:
            continue
        path = verify_ref(root, prior)
        old = json.loads(path.read_bytes())['context']
        if not old.get('state_path') or old.get('stage') != context['stage'] or old.get('role') != context['role']:
            continue
        if current is None:
            current = _stage_review(root, view, context)
        if _stage_review(root, path.parent / 'files', old) == current:
            yield prior, old


def use_bundle(root, reference, *purposes, scope=None, stage=False):
    """包本身、阶段登记与阶段中实际采用的业务证据分别判定。"""
    view, manifest = (stage_receipt if stage else verify_bundle)(root, reference)
    use = consumption(root)
    if use.impact:
        ctx = manifest['context']
        selected = scope or ctx.get('scope') or [ctx.get('task_id') or reference['path']]
        if isinstance(selected, str):
            selected = [selected]
        use.allow(reference, selected, 'bundle', *purposes, context=ctx)
        if ctx.get('state_path') and ctx.get('stage'):
            use.allow(reference, selected, 'stage', context={'stage': ctx['stage']})
            use.allow(reference, selected, 'stage_check', context=ctx)
            for prior, old in _same_stage_bundles(root, reference, view, ctx, use.impact, purposes):
                use.allow(prior, selected, 'bundle', 'stage_check', *purposes, context=old)
                use.allow(prior, selected, 'stage', context={'stage': ctx['stage']})
    return view, manifest


def use_stage(root, reference, *purposes, scope=None):
    return use_bundle(root, reference, *purposes, scope=scope, stage=True)


def use_snapshot(view, authority, *purposes):
    """重放仍可能是在本次采用原阶段。按原包而非其中某个文件核用途。"""
    view = Path(view).resolve()
    snapshot = False
    if len(view.parents) >= 4:
        base = view.parents[3]
        name = response_source(None, dict(source=view.relative_to(base).as_posix()))['source']
        if re.fullmatch('management/evidence/[^/]+/files', name):
            canonical = base / name
            if not canonical.is_dir():
                canonical = base / 'management/evidence' / view.parent.name / 'files'
            require(canonical.is_dir() and canonical.samefile(view), '阶段快照缺原项目上下文或项目不符')
            view = canonical
            snapshot = True
    owner = view.parents[3] if snapshot else view
    # PM 提交前的自验只认当前批次亲自暂存的包，准用仍查原项目。
    batch = _shared.pm_batch.get()
    if snapshot and batch and owner == batch['staging']:
        require(view.parent.relative_to(owner).as_posix() in batch['bundles'], '阶段快照不属于当前批次')
        owner = Path(batch['root']).resolve()
    authority = owner if authority is None else Path(authority).resolve()
    if snapshot:
        require(owner == authority, '阶段快照缺原项目上下文或项目不符')
        if consumption(authority).impact:
            name = (view.parent / 'manifest.json').relative_to(view.parents[3]).as_posix()
            use_bundle(authority, ref(authority, name), *purposes)
    elif view != authority:
        require(not maintenance(view), '升级项目不能改用其他项目的阶段准用上下文')
    return authority


def team_present(root):
    return _ledger_store().open_store(Path(root), 'tasks').present()


def authority_records(db):
    return [(kind, json.loads(raw)) for kind, raw in db.fetch_all('tasks.record_data')]


def use_direction(root, db, source):
    if not consumption(root).impact:
        return
    receipt = source['confirmation_receipt']
    _, manifest = verify_bundle(root, receipt)
    use_answer(root, manifest['context'], receipt, db=db, purposes=('tone',))
    if source.get('stage_receipt'):
        stored = json.loads(verify_ref(root, source['stage_receipt']).read_bytes())
        use_stage(root, stored['bundle'], 'intake', 'tone', 'display')
    if source.get('id'):
        kind = source.get('source_kind', 'p1_connection')
        # 取账本原行；解析器返回值含派生字段，不能替代预检的判定上下文。
        for typ, row in authority_records(db):
            if typ == kind and row['id'] == source['id']:
                use_record(root, kind, row['id'], row, row.get('stage_receipt') or receipt)
                break


def adopt_direction(root, db, receipt):
    source = resolve_p1_source(root, db, receipt)
    with authority_session(root, db) as session:
        use_direction(root, session, source)
    return source


def use_answer(root, binding, receipt=None, *, attention=None, db=None, purposes=()):
    # 仅经白名单登记的本事务补件使用补件核验；旧答复或自报用途不能进入。
    supplement = (attention or {}).get('context', {}).get('supplement')
    if supplement and _shared.supplement.get() == (Path(root).resolve(), supplement['transaction']):
        check_answer(root, supplement, binding)
        return
    use = consumption(root)
    if not use.impact:
        return
    scope, request = binding['scope'], binding['request_id']
    identity = response_identity(root, binding['response'])
    for denied in use.impact.get('denied_replies', ()):
        if denied['request'] == request or same_response(denied.get('response') or {}, identity, root):
            raise ValueError('升级限制：旧答复不得补签，请重新展示并取得新答复')
    key = use.registration(identity, scope)
    use.allow(binding['display'], scope, 'display')
    if not receipt:
        receipt = use.prior_receipt(binding, key)
    if receipt:
        use.allow(receipt, scope, 'human', 'binding', 'bundle', *purposes, context=binding)
    if attention is None and team_present(root):
        cache = _shared.task_reads.get() if db is None else None
        key = ('attention', Path(root).resolve())
        if cache is None or key not in cache:
            with authority_session(root, db) as connection:
                records = {row['id']: row for kind, row in authority_records(connection)
                           if kind == 'human_attention'}
            if cache is not None:
                cache[key] = records
        else:
            records = cache[key]
        attention = records.get(request)
    if attention:
        if receipt:
            use.allow(receipt, scope, 'human_attention', context=attention, key=request)
        use_bundle(root, attention['display_bundle'], 'display', scope=scope)
        use_bundle(root, attention['response_bundle'], scope=scope)


def maintenance(root, *, reviewing=False):
    """Return the installed generation. A missing restriction attachment never means no debt."""
    root = Path(root).resolve()
    directory = root / 'management/upgrade'
    require(not directory.is_symlink(), '维护目录异常')
    active = list(directory.glob('*/active.json'))
    if active and not reviewing and _shared.supplement.get() != (root, active[0].parent.name):
        raise ValueError('项目维护中，先别开工，请查询升级事务')
    receipt = root / 'management/install-receipt.json'
    writes = root / 'management/write-control/protected-writes.jsonl'
    require(not writes.is_symlink(), '维护留底路径异常')
    history = writes.read_bytes() if writes.is_file() else b''
    raw = receipt.read_bytes() if receipt.is_file() else b'{}'
    trial = _shared.trial_receipt.get()
    if trial and trial[0] == root:
        require(json.loads(raw).get('upgrade') == json.loads(trial[1])['upgrade'], '试算改动了升级记录')
        raw = trial[1]
    if (not directory.exists() and b'"upgrade"' not in raw and b'upgrade' not in history
            and b'management/install-receipt.json' not in history
            and not (root / 'management/legacy/v0.38/manifest.json').exists()):
        require(not reviewing, '没有升级事务')
        return {}
    require(not receipt.is_symlink(), '维护回执路径异常')
    installed = json.loads(raw)
    require(isinstance(installed, dict), '维护回执格式异常')
    record = installed.get('upgrade')
    if record is None:
        require(not reviewing and not active, '维护未验过')
        require('upgrade' not in installed and not any(directory.glob('*/released.json'))
                and not (root / 'management/legacy/v0.38/manifest.json').exists()
                and not any(p.is_dir() and re.fullmatch('[0-9a-f]{32}', p.name) for p in directory.glob('*'))
                and not any(row.get('tool') in ('upgrade', 'install-upgrade', 'upgrade_supplement')
                            or str(row.get('file')).startswith('management/upgrade/')
                            or row.get('file') == 'management/install-receipt.json' and row.get('tool') != 'install'
                            for line in history.splitlines() if b'upgrade' in line or b'management/install-receipt.json' in line
                            for row in [json.loads(line)] if isinstance(row, dict)),
                '升级留底缺回执或限制摘要，请先恢复')
        return {}
    generation = record.get('transaction') if isinstance(record, dict) else None
    require(isinstance(generation, str) and re.fullmatch('[0-9a-f]{32}', generation), '维护代次损坏')
    require(len(active) <= 1 and (not active or active[0].parent.name == generation), '维护事务不符')
    path = directory / generation / ('active.json' if active else 'released.json')
    require(path.is_file() and path.resolve() == path, '维护限制附件缺失')
    data = path.read_bytes()
    state = json.loads(data)
    require(isinstance(state, dict) and state.get('generation') == generation
            and state.get('mode') == ('supplement' if active else 'released')
            and isinstance(state.get('impact'), dict) and digest(state['impact']) == record.get('restrictions'),
            '维护限制摘要不符')
    impact = state['impact']
    check_impact(impact)
    proof = attachment = None
    name = path.relative_to(root).as_posix()
    for line in history.splitlines():
        if name.encode() in line or b'management/install-receipt.json' in line:
            row = json.loads(line)
            require(isinstance(row, dict), '维护留底格式异常')
            if row.get('file') == name:
                attachment = row.get('sha256')
            if row.get('file') == 'management/install-receipt.json':
                proof = row.get('sha256')
    require(proof == hashlib.sha256(raw).hexdigest() and attachment == hashlib.sha256(data).hexdigest(),
            '维护回执或限制摘要留底不符')
    if not active and impact['items'] and root not in _shared.rechecking.get():
        state['references'] = {}
        state['reviewed'] = []
        pending = remaining(root, generation, impact['items'], state['references'], state['reviewed'])
        if state.get('resolved'):
            require(len(state['reviewed']) == len(impact['items']), '补件确认已变化')
        blocked = set(impact['fixed_tasks'])
        for item in pending:
            blocked.update(impact['by_item'].get(item['id'], []))
        state['impact'] = dict(impact, affected_tasks=sorted(blocked))
    return state


@contextlib.contextmanager
def writing(root):
    generation = maintenance(root).get('generation')
    with project_lock(root):
        check_generation(root, dict(generation=generation))
        yield


def confirmed_stop(root, record):
    """决定人在本次升级中确认已停的旧运行。回执由 maintenance 核过留底，Agent 改不了。"""
    if record.get('machine') or record.get('generation') or not maintenance(root).get('generation'):
        return None
    saved = json.loads((Path(root) / 'management/install-receipt.json').read_bytes())['upgrade'].get('confirmed_stops') or {}
    if any((r['run'], r['pid']) == (record.get('id'), record.get('pid')) for r in saved.get('runs', [])):
        return dict(person=saved['person'], quote=saved['quote'])


def check_generation(root, record):
    generation = maintenance(root).get('generation')
    require(record.get('generation') == generation, '旧代或无代次交回，隔离待核')


def project_identity(root, create=False):
    if create:
        maintenance(root)
    root = Path(root).resolve()
    path = staged_path(root, IDENTITY_PATH)
    if not path.exists():
        require(create, 'identity_missing: project identity is absent')
        with project_lock(root):
            if not path.exists():
                package = None
                if (root / 'management/install-receipt.json').exists():
                    package = json.loads(file(root, 'management/install-receipt.json').read_text()).get('package')
                body = dict(format='matrix-project-identity/1', project_id=secrets.token_hex(16),
                            created_at=utc_now(), created_by='review_evidence.py', package=package)
                batch_file(root, IDENTITY_PATH, json.dumps(body, ensure_ascii=False, sort_keys=True))
    # The file is only ever replaced whole, so reading needs no lock. Taking it here deadlocked status reads:
    # they hold a read of the task database that a writer waits for, while another process holds this lock.
    try:
        body = json.loads(file(root, IDENTITY_PATH).read_text())
        require(body.get('format') == 'matrix-project-identity/1'
                and re.fullmatch(r'[0-9a-f]{32}', body.get('project_id', ''))
                and body.get('created_at') and body.get('created_by') and 'package' in body,
                'identity_missing: invalid project identity')
    except (ValueError, OSError, AttributeError, TypeError) as error:
        raise EvidenceIntegrityError('项目证据损坏，需人处理：' + str(error)) from error
    return body


def mode_at_seal(root):
    root = Path(root)
    return 'team' if any((root / name).exists() for name in (
        _ledger_store().TASKS, 'management/instance-config.json', 'management/people.json')) else 'single_conversation'


def project_chain(root):
    try:
        rows = _project_chain(root)
    except (ValueError, OSError, KeyError, TypeError, AttributeError) as error:
        raise EvidenceIntegrityError('项目证据损坏，需人处理：' + str(error)) from error
    batch = active_batch(root)
    if batch:
        rows = rows + [dict(ref=value, kind=kind, seq=n) for n, (value, kind) in
                       enumerate(batch['refs'], len(rows) + 1)]
    return rows


def _project_chain(root):
    """Verify the entire active chain, including its immutable referenced bytes."""
    root = Path(root).resolve()
    identity = project_identity(root, False)['project_id']
    directory = root / 'management/project-chain'
    require(not directory.is_symlink(), 'chain_broken: unsafe ledger directory')
    paths = sorted(directory.glob('*.json'))
    memo = _shared.chain_memo.get()
    key = str(root)
    cached = memo.get(key) if memo is not None else None
    if cached is not None:
        old_paths, dependencies, stat_paths, fingerprint, rows = cached
        if paths == old_paths and fingerprint == chain_fingerprint(stat_paths):
            # A collector may have started after the first lookup in this command.
            for path in dependencies:
                if _shared.collectors.get():
                    note_read(path)
            return copy.deepcopy(rows)
    rows, previous = [], None
    dependencies = [root / IDENTITY_PATH]
    initial = chain_fingerprint(chain_dependency_paths(root, [*dependencies, *paths]))
    observed = dict((row[0], row) for row in initial or ())
    stable = initial is not None
    for seq, path in enumerate(paths, 1):
        require(path.name == '%06d.json' % seq, 'chain_broken: non-contiguous sequence')
        raw = file(root, path.relative_to(root).as_posix()).read_bytes()
        row = json.loads(raw)
        require(row.get('seq') == seq and row.get('prev_sha256') == previous
                and row.get('project_id') == identity and row.get('kind')
                and row.get('recorded_at') and row.get('mode_at_seal') in {'team', 'single_conversation'},
                'chain_broken: identity or previous digest differs')
        value = row.get('ref')
        # Fingerprint before verifying bytes, then compare again before memoizing.
        # Malformed references still reach the original validator below.
        if isinstance(value, dict) and isinstance(value.get('path'), str):
            rel = Path(value['path'])
            if not rel.is_absolute() and '..' not in rel.parts:
                before = chain_fingerprint(chain_dependency_paths(root, [root / rel]))
                stable = stable and before is not None
                for item in before or ():
                    stable = stable and observed.get(item[0], item) == item
                    observed[item[0]] = item
        try:
            verify_ref(root, value)
        except (ValueError, OSError) as error:
            raise ValueError('chain_broken: registered bytes changed') from error
        dependencies.extend((path, root / row['ref']['path']))
        rows.append(row)
        previous = hashlib.sha256(raw).hexdigest()
    if memo is not None:
        stat_paths = chain_dependency_paths(root, dependencies)
        fingerprint = chain_fingerprint(stat_paths)
        if stable and fingerprint is not None and tuple(observed[name] for name in stat_paths) == fingerprint:
            memo[key] = (paths, dependencies, stat_paths, fingerprint, copy.deepcopy(rows))
    return rows


def register_project_ref(root, value, kind):
    maintenance(root)
    with project_lock(root):
        identity = project_identity(root, True)
        rows = project_chain(root)
        existing = next((row for row in rows if row['ref'] == value and row['kind'] == kind), None)
        if existing:
            return existing
        if active_batch(root):
            active_batch(root)['refs'].append((value, kind))
            return dict(ref=value, kind=kind, seq=len(rows) + 1)
        seq = len(rows) + 1
        previous = ref(root, 'management/project-chain/%06d.json' % len(rows))['sha256'] if rows else None
        body = dict(project_id=identity['project_id'], seq=seq, prev_sha256=previous, kind=kind,
                    ref=value, mode_at_seal=mode_at_seal(root), recorded_at=utc_now())
        # The ledger lock makes sequence reservation exclusive. A conflicting or
        # damaged existing sequence is never silently overwritten or skipped.
        publish_immutable(root, 'management/project-chain/%06d.json' % seq,
                          json.dumps(body, ensure_ascii=False, sort_keys=True))
        return body


def registered_project_ref(root, value, kind=None):
    rows = project_chain(root)
    found = [row for row in rows if row['ref'] == value and (kind is None or row['kind'] == kind)]
    require(len(found) == 1, 'receipt_unregistered: reference is absent from project chain')
    return found[0]


def new_project_identity(root):
    maintenance(root)
    """Explicit fork only: preserve old identity/chain, start a separate active ledger."""
    root = Path(root).resolve()
    with project_lock(root):
        old = project_identity(root, False)
        project_chain(root)
        invalidate_chain_memo()
        archive = root / 'management/project-forks' / old['project_id']
        require(not archive.exists() and not archive.parent.is_symlink(), 'project fork archive already exists or is unsafe')
        archive.mkdir(parents=True)
        chain = root / 'management/project-chain'
        moved_chain = moved_identity = False
        try:
            if chain.exists():
                os.replace(chain, archive / 'chain')
                moved_chain = True
            os.replace(root / IDENTITY_PATH, archive / 'identity.json')
            moved_identity = True
            body = dict(old, project_id=secrets.token_hex(16), created_at=utc_now(),
                        created_by='stage_gate.py --new-identity', forked_from=old['project_id'])
            publish_immutable(root, IDENTITY_PATH, json.dumps(body, ensure_ascii=False, sort_keys=True))
        except BaseException:
            if moved_identity:
                os.replace(archive / 'identity.json', root / IDENTITY_PATH)
            if moved_chain:
                os.replace(archive / 'chain', chain)
            archive.rmdir()
            raise
        return body


def verify_ref(root, value):
    require(isinstance(value, dict), 'artifact reference must include path and sha256')
    path = file(root, value.get('path'))
    require(value.get('sha256') == hashlib.sha256(path.read_bytes()).hexdigest(), 'stale artifact: ' + value['path'])
    return path


def references(value):
    if isinstance(value, dict):
        if isinstance(value.get('path'), str) and isinstance(value.get('sha256'), str):
            yield value
        for key, child in value.items():
            if key != 'bundle' and not (key=='tool' and value.get('format')=='direction-tool-receipt/1'):
                yield from references(child)
    elif isinstance(value, list):
        for child in value:
            yield from references(child)


def bundle_sources(root, refs, follow_refs, source_roots):
    """Follow explicit file references, including JSON records and tone-contract blocks."""
    pending, found = list(refs), {}
    while pending:
        value = pending.pop()
        require(isinstance(value, dict) and isinstance(value.get('path'), str)
                and isinstance(value.get('sha256'), str), 'artifact reference must include path and sha256')
        name = value['path']
        if name in found:
            require(found[name][0] == value['sha256'], 'conflicting evidence versions: ' + name)
            continue
        path = file(source_roots.get(name, root), name)
        payload = path.read_bytes()
        require(hashlib.sha256(payload).hexdigest() == value['sha256'], 'stale artifact: ' + name)
        found[name] = (value['sha256'], payload)
        if not follow_refs:
            continue
        try:
            source = payload.decode('utf-8')
            data = json.loads(source) if path.suffix == '.json' else None
            match = re.search(r'^```tone-contract\s*\n(.*?)^```\s*$', source, re.M | re.S)
            if match:
                data = json.loads(match[1])
            if not (isinstance(data,dict) and data.get('format') == 'matrix-evidence-bundle/1'):
                pending.extend(references(data))
        except (UnicodeDecodeError, json.JSONDecodeError):
            pass
    return found


def closure(root, refs):
    """Return the verified transitive member digests for callers inspecting evidence."""
    return {name: sha for name, (sha, _) in bundle_sources(root, refs, True, {}).items()}


def _seal_bundle(root, refs, context, destination=None, *, follow_refs=True, source_roots=None):
    root = Path(root).resolve()
    source_roots=source_roots or {}
    require(not source_roots or not follow_refs, 'alternate immutable sources require explicit members')
    files = bundle_sources(root, refs, follow_refs, source_roots)
    manifest = {'format': 'matrix-evidence-bundle/1', 'context': context,
                'files': [{'logical_path': name, 'sha256': sha} for name, (sha, _) in sorted(files.items())]}
    token = digest(manifest)
    destination = destination or 'management/evidence/' + token
    rel = Path(destination)
    require(not rel.is_absolute() and '..' not in rel.parts, 'safe bundle destination required')
    base = root / rel
    require(base.resolve().is_relative_to(root) and not any(p.is_symlink() for p in [base, *base.parents]
            if p != root and root in p.parents), 'unsafe bundle destination')
    manifest_path = (rel / 'manifest.json').as_posix()
    batch = active_batch(root)
    if batch and not staged_path(root, manifest_path).exists():
        require(not base.exists(), 'evidence bundle is incomplete')
        batch['bundles'].append(rel.as_posix())
        for name, (_, payload) in files.items():
            batch_file(root, (rel / 'files' / name).as_posix(), payload)
        return batch_file(root, manifest_path, json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2) + '\n')
    if staged_path(root, manifest_path).exists() or base.exists():
        existing = ref(root, manifest_path)
        view, checked = verify_bundle(root, existing)
        require(checked == manifest, 'evidence bundle is immutable')
        return existing
    base.parent.mkdir(parents=True,exist_ok=True)
    invalidate_chain_memo()
    with tempfile.TemporaryDirectory(prefix='.evidence-',dir=base.parent) as temporary:
        staging=Path(temporary)
        for name, (_, payload) in files.items():
            target=staging/'files'/name
            target.parent.mkdir(parents=True,exist_ok=True)
            target.write_bytes(payload)
        (staging/'manifest.json').write_text(json.dumps(manifest,ensure_ascii=False,sort_keys=True,indent=2)+'\n',encoding='utf-8')
        try:
            staging.rename(base)
        except OSError:
            require(base.is_dir(), 'cannot publish immutable evidence bundle')
            existing=ref(root,manifest_path)
            _,checked=verify_bundle(root,existing)
            require(checked == manifest, 'evidence bundle is immutable')
            return existing
    result=ref(root,manifest_path)
    verify_bundle(root,result)
    return result



def seal_bundle(root, refs, context, destination=None, *, follow_refs=True, source_roots=None):
    maintenance(root)
    with project_lock(root):
        identity = project_identity(root, True)
        require(context.get('project_id', identity['project_id']) == identity['project_id'],
                'project_mismatch: bundle context belongs to another project')
        context = dict(context, project_id=identity['project_id'])
        before = {p.parent for p in (Path(root) / 'management/evidence').glob('*/manifest.json')}
        existed = destination is not None and (Path(root) / destination).exists()
        bundle = _seal_bundle(root, refs, context, destination, follow_refs=follow_refs, source_roots=source_roots)
        try:
            register_project_ref(root, bundle, 'bundle')
        except BaseException:
            base = Path(root) / bundle['path']
            if not active_batch(root) and not existed and base.parent not in before:
                shutil.rmtree(base.parent)
            raise
        return bundle


def publish_batch_bundle(root, name, files, refs):
    """Install the complete bundle directory at once; a retry verifies existing bytes."""
    base = Path(root) / name
    require(base.resolve().is_relative_to(root) and not any(path.is_symlink() for path in
            [base, *base.parents] if path == base or root in path.parents), 'unsafe bundle destination')
    manifest = files['manifest.json']
    reference = dict(path=name + '/manifest.json', sha256=hashlib.sha256(manifest).hexdigest())
    record = json.loads(manifest)
    require(any(value == reference and kind == 'bundle' for value, kind in refs)
            and record['context']['project_id'] == project_identity(root)['project_id'],
            'pending evidence bundle ownership differs')
    if base.exists():
        try:
            verify_bundle(root, reference)
            return
        except (ValueError, FileNotFoundError):
            pass
    base.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=base.parent) as temporary:
        staged = Path(temporary) / 'bundle'
        for member, payload in files.items():
            relative = Path(member)
            require(not relative.is_absolute() and '..' not in relative.parts, 'unsafe evidence member')
            target = staged / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(payload)
        verify_bundle(staged, dict(reference, path='manifest.json'))
        if base.exists():
            base.rename(Path(temporary) / 'damaged')
        staged.rename(base)
    verify_bundle(root, reference)


def verify_bundle(root, value):
    path = verify_ref(root, value)
    manifest = json.loads(path.read_text(encoding='utf-8'))
    require(isinstance(manifest, dict) and manifest.get('format') == 'matrix-evidence-bundle/1' and isinstance(manifest.get('context'), dict)
            and isinstance(manifest.get('files'), list) and manifest['files'], 'evidence bundle manifest required')
    view = path.parent / 'files'
    memo = _shared.chain_memo.get()
    key = ('bundle', str(path), value['sha256'])
    cached = memo.get(key) if memo is not None else None
    if cached is not None and cached[1] == chain_fingerprint(cached[0]):
        if _shared.collectors.get():
            for member in cached[2]:
                note_read(member)
        return view, manifest
    # Fingerprint before hashing and compare again after, as the project chain does.
    entries = [path.parent, view, *view.rglob('*')] if memo is not None else []
    before = chain_fingerprint(entries)
    seen = set()
    for row in manifest['files']:
        require(isinstance(row, dict) and set(row) == {'logical_path', 'sha256'} and row['logical_path'] not in seen,
                'invalid or duplicate evidence bundle member')
        seen.add(row['logical_path'])
        verify_ref(view, {'path': row['logical_path'], 'sha256': row['sha256']})
    actual = {p.relative_to(view).as_posix() for p in view.rglob('*') if p.is_file()}
    require(actual == seen, 'evidence bundle member set changed')
    if memo is not None and before is not None and before == chain_fingerprint(entries):
        memo[key] = (entries, before, [view / name for name in sorted(seen)])
    return view, manifest


def verify_registered_bundle(root, value):
    try:
        return verify_bundle(root, value)
    except (ValueError, OSError, KeyError, TypeError, AttributeError) as error:
        raise EvidenceIntegrityError('项目证据损坏，需人处理：' + str(error)) from error


def register_stage_receipt(root, bundle):
    maintenance(root)
    """Publish only after replay; a failed ledger write leaves no success receipt."""
    with project_lock(root):
        _, manifest = verify_bundle(root, bundle)
        context = manifest['context']
        require(all(context.get(key) for key in ('role', 'stage', 'state_path')), 'stage receipt context required')
        require(context.get('project_id') == project_identity(root, False)['project_id'],
                'project_mismatch: stage context belongs to another project')
        registered_project_ref(root, bundle, 'bundle')
        name = 'management/stage-receipts/' + bundle['sha256'] + '.json'
        body = dict(bundle=bundle, **{key:context[key] for key in ('role','stage','state_path','project_id')})
        existed = (Path(root) / name).exists()
        result = publish_immutable(root, name, json.dumps(body, ensure_ascii=False, sort_keys=True))
        try:
            register_project_ref(root, result, 'stage_receipt')
        except BaseException:
            if not existed:
                (Path(root) / name).unlink()
            raise
        return result


def stage_receipt(root, bundle):
    """Legacy receipts remain readable; new receipts must match the active ledger."""
    view, manifest = verify_bundle(root, bundle)
    name = 'management/stage-receipts/' + bundle['sha256'] + '.json'
    stored = json.loads(file(root, name).read_text())
    context = manifest['context']
    expected = dict(bundle=bundle, **{key:context.get(key) for key in ('role','stage','state_path')})
    if 'project_id' not in stored:
        require(archive_index(root) is None, '封存后不可沿用无项目号的阶段回执')
    if 'project_id' in stored:
        expected['project_id'] = context.get('project_id')
        require(stored['project_id'] == project_identity(root, False)['project_id'],
                'project_mismatch: stage receipt belongs to another project')
        receipt_ref = ref(root, name)
        rows = project_chain(root)
        for value, kind in ((receipt_ref, 'stage_receipt'), (bundle, 'bundle')):
            found = [row for row in rows if row['ref'] == value and row['kind'] == kind]
            require(len(found) == 1, 'receipt_unregistered: reference is absent from project chain')
    require(stored == expected, 'unregistered or substituted stage evidence')
    return view, manifest


def record_origin(root, record, requirement, scope):
    """Return the successful frozen state that actually carried this exact record ref."""
    _,record_manifest=verify_bundle(root,record.get('bundle'))
    producer=record_manifest['context']
    for path in sorted((Path(root) / 'management/stage-receipts').glob('*.json')):
        receipt = json.loads(file(root, path.relative_to(root).as_posix()).read_text())
        view, manifest = stage_receipt(root, receipt['bundle'])
        state = json.loads(file(view, manifest['context']['state_path']).read_text())
        candidate = state.get('practice_evidence', {}).get(requirement, {}).get(scope)
        if candidate == record and all(manifest['context'].get(key)==producer.get(key) for key in ('role','stage')):
            return view, manifest, state
    raise ValueError('historical evidence is not from a successful registered stage: ' + requirement)



# The card teaches one reply, and only that reply confirms (USER-INTERACTION: 只有本人回"确认，可继续"才算).
CONFIRM_WORDS = ('确认，可继续',)


def reply_words(text):
    return unicodedata.normalize('NFKC', text or '').strip().rstrip('。！!.')


def verify_write_reply(message_id, display, decision, read_original, authorized):
    """Resolve a decision through the front desk's trusted message transport."""
    message = read_original(message_id)
    require(isinstance(message, dict) and message.get('id') == message_id and message.get('role') == 'user',
            '缺少可查的用户原消息')
    person, scope = display.get('person'), display.get('scope')
    require(person and isinstance(scope, list) and scope and message.get('person') == person
            and authorized(person, scope), '答复人或授权范围不符')
    quote = message.get('text')
    require(isinstance(quote, str) and quote.strip(), '用户原话为空')
    if decision in {'confirm', 'omit', 'skip', 'standing', 'revoke'}:
        require(display.get('id') and display.get('version') and display.get('conversation')
                and message.get('conversation') == display['conversation']
                and type(message.get('order')) is int and type(display.get('order')) is int
                and message['order'] > display['order'], '答复须晚于本版展示')
        require(message.get('latest_write_display', display['order']) == display['order'],
                '答复须对应最近一次展示')
        if decision == 'confirm':
            require(reply_words(quote) in {reply_words(word) for word in CONFIRM_WORDS},
                    '原话未明确确认本版；调整、附条件或夹带其他选择的回复走修改流程')
        elif decision in {'omit', 'skip'}:
            require(display.get('omitted_item') and quote.strip().rstrip('。！!') in {
                '明确跳过确认', '跳过这项确认', '跳过确认'}, '原话未明确省略所示确认项')
        elif decision == 'standing':
            require(display.get('omitted_item') and quote.strip().rstrip('。！!') in {
                '确认常设委托', '同意常设委托'}, '原话未明确确认所示委托')
        else:
            require(quote.strip().rstrip('。！!') in {'确认撤回', '同意撤回'}, '原话未明确撤回所示决定')
    else:
        raise ValueError('unknown write decision')
    return dict(message_id=message_id, display_id=display.get('id'), person=person, quote=quote,
                decision=decision, scope=scope, version=display.get('version'),
                omitted_item=display.get('omitted_item'))

def response_message(root, source, response_id=None):
    """Select a whole stable message; never extract an approval substring."""
    path = file(root, source)
    raw = path.read_text(encoding='utf-8')
    if response_id is None:
        try:
            data = json.loads(raw)
        except ValueError:
            data = None
        require(not (isinstance(data, dict) and 'messages' in data),
                'messages JSON requires response_id identifying one complete reply; do not approve with the whole transcript')
        return raw.strip()
    return response_row(raw, response_id)['text'].strip()


def response_sender(root, source, response_id):
    require(response_id is not None, '沿用答复需要可定位原消息与答复人')
    row = response_row(file(root, source).read_text(encoding='utf-8'), response_id)
    person = row.get('person')
    require(isinstance(person, str) and person.strip(), '沿用答复原消息缺答复人')
    return person


def response_row(raw, response_id):
    data = json.loads(raw)
    require(isinstance(data, dict) and isinstance(data.get('messages'), list),
            'response_id requires a messages JSON object')
    messages = data.get('messages', [])
    selected = [row for row in messages if isinstance(row, dict) and row.get('id') == response_id]
    require(len(selected) == 1 and isinstance(selected[0].get('text'), str), 'response id must locate one complete message')
    return selected[0]


def check_review_binding(binding, *, direction_sha256=None, scope=None, person=None, quote=None):
    require(isinstance(binding, dict) and binding.get('format') == 'matrix-review-binding/1'
            and all(binding.get(key) for key in ('request_id', 'scope', 'display', 'response', 'person', 'quote')),
            'displayed request and complete response binding required')
    require(binding.get('outcome') == 'approved', 'explicit human approval required')
    for expected, key in ((direction_sha256, 'direction_sha256'), (person, 'person'), (quote, 'quote')):
        require(expected is None or binding.get(key) == expected, 'review binding differs: ' + key)
    require(scope is None or binding['scope'] == scope, 'review binding scope differs')
    require(binding['response'].get('message_sha256') == digest(binding['quote']), 'complete response message binding changed')
    return binding


def response_identity(root, response):
    """One captured source (and optional message within it) belongs to one display.

    Identical text in distinct real reply files is normal. Files cannot authenticate
    the capture; copying an old reply into a new source remains falsification.
    """
    # 已发行的来源字段也是团队回执的签名输入，保留原写法。
    identity = dict(source=Path(response['path']).as_posix(), response_id=response.get('response_id'))
    response_source(root, identity)
    return identity


def archive_index(root):
    root = Path(root).resolve()
    for parent in (root, *root.parents):
        if parent.name.casefold() in ('review-sources', 'legacy') and parent.parent.name.casefold() == 'management':
            root = parent.parent.parent
    name = 'management/legacy/v0.38/manifest.json'
    receipt = root / 'management/install-receipt.json'
    path = root / name
    expected = None
    if receipt.is_file():
        expected = (json.loads(file(root, 'management/install-receipt.json').read_bytes()).get('upgrade') or {}).get('archive')
    if expected or path.exists() or path.is_symlink():
        raw = file(root, name).read_bytes()
        require(hashlib.sha256(raw).hexdigest() == expected, '旧登记封存摘要不符')
        return root, json.loads(raw)


def response_origins(name):
    """证据快照和审阅子根保留成员逻辑路径，嵌套封装不产生新来源。"""
    while True:
        yield name
        match = re.fullmatch(r'management/(?:evidence/[0-9a-f]{64}/files|review-sources/[^/]+|legacy/v0[.]38)/(.+)',
                             name, re.IGNORECASE | re.S)
        if not match:
            break
        name = match[1]


def response_source(root, identity, *, spellings=None):
    """登记、回执和查重共用来源。只算名字，读取原件仍须过 root_reference。"""
    def fold(name):
        return unicodedata.normalize('NFC', name).casefold()

    raw = identity['source']
    name = Path(raw).as_posix()
    if fold(name).startswith('project:'):
        name = name.split(':', 1)[1]
    path = Path(name)
    require(path.parts and not path.is_absolute() and '..' not in path.parts,
            'project-relative response source required')
    if root is not None:
        base = Path(root).resolve()
        # 先按文件系统原拼写解链接，避免在区分大小写的卷上丢掉链接。
        actual = (base / path).resolve()
        require(actual.is_relative_to(base), 'response source outside project')
        path = actual.relative_to(base)
    origins = list(response_origins(path.as_posix()))
    origin = fold(origins[-1])
    if spellings is not None and root is not None:
        # 无包旧登记仅存签发名的摘要。只沿同名路径取实际拼写，不读文件、不跟目录链接。
        spellings.update(origins)
        paths = [base]
        for part in Path(origin).parts:
            paths = [child for parent in paths if not parent.is_symlink() and parent.is_dir()
                     for child in parent.iterdir() if fold(child.name) == part]
        spellings.update(path.relative_to(base).as_posix() for path in paths)
    return dict(source=origin, response_id=identity.get('response_id'))


def same_response(left, right, root=None):
    return bool(left.get('source') and response_source(root, left) == response_source(root, right))


def response_registrations(root, identity, *, include_legacy=False):
    """新登记用统一身份。旧键按签发时的来源原文计算，不能改写原登记或限制键。"""
    spellings = set() if include_legacy else None
    canonical = response_source(root, identity, spellings=spellings)

    def key(value):
        return 'management/review-bindings/' + digest(value) + '.json'

    current = key(canonical)
    keys = dict.fromkeys((key(identity), current))
    for source in sorted(spellings or ()):
        for form in ('NFC', 'NFD'):
            name = unicodedata.normalize(form, source)
            for prefix in ('', 'project:', 'project:./'):
                keys[key(dict(identity, source=prefix + name))] = None
    return [name for name in keys if staged_path(root, name).exists()] or [current]


def check_archived_response(root, identity, source_root=None):
    archive = archive_index(root)
    if not archive:
        return
    project, index = archive
    reason = '已封存的旧答复不可复用，请重新展示并取得新答复'

    def canonical(path):
        return unicodedata.normalize('NFC', str(path)).casefold()

    def same(a, b):
        return canonical(a) == canonical(b) or (a.exists() and b.exists() and a.samefile(b))

    require(not any(same_response(old, identity, project) for old in index['denied'].values()), reason)
    denied = [project / old['source'] for old in index['denied'].values()
              if old['response_id'] == identity['response_id']]
    paths = set()
    for base in {Path(root).resolve(), Path(source_root or root).resolve()}:
        label, folder, logical = root_reference(base, identity['source'])
        paths.update((project / logical, folder / logical))
        if label == 'project':
            paths.add(staged_path(base, logical.as_posix()))
    for path in paths:
        require(not any(same(p, project / 'management/legacy/v0.38') for p in path.parents), reason)
        require(not any(same(path, project / name) for name in index['retained']), reason)
        require(not any(same(path, old) for old in denied), reason)
        if path.is_relative_to(project):
            for origin in response_origins(path.relative_to(project).as_posix()):
                if project / origin != path:
                    require(not any(same(project / origin, old) for old in denied), reason)


def _review_receipt(root, binding, source_roots=None):
    check_review_binding(binding)
    response = binding['response']
    source_roots=source_roots or {}
    identity = response_identity(root,response)
    check_archived_response(root, identity, source_roots.get(response['path']))
    message = response_message(source_roots.get(response['path'],root), response['path'], response.get('response_id'))
    require(message == binding['quote'].strip(), 'confirmation quote must equal the complete response message')
    require(digest(message) == response['message_sha256'], 'response message changed')
    registrations = response_registrations(root, identity)
    authority = {key: binding.get(key) for key in ('display', 'scope', 'direction_sha256')}
    if 'purpose' in binding:
        authority['purpose'] = binding['purpose']
    for name in registrations:
        if staged_path(root, name).exists():
            require(json.loads(file(root, name).read_text()) == authority,
                    'the same response is already bound to another display, scope or direction; save each actual new reply in its own source file')
    # 链是消费可见点。先核两份原件，再在同一项目锁内写绑定，最后发布链项。
    members = [binding['display'], {'path': response['path'], 'sha256': response['sha256']}]
    bundle_sources(root, members, False, source_roots)
    project_identity(root, True)
    batch_file(root, registrations[0],
               json.dumps(authority, ensure_ascii=False, sort_keys=True))
    return seal_bundle(root, members, binding, follow_refs=False, source_roots=source_roots)



def review_receipt(root, binding, *, source_roots=None):
    maintenance(root)
    # One lock spans the bundle, reply registration and ledger. A failed reply
    # publication cannot leave a newly registered successful review behind.
    root = Path(root).resolve()
    with project_lock(root):
        previous_chain = set((root / 'management/project-chain').glob('*.json'))
        previous_bundles = {p.parent for p in (root / 'management/evidence').glob('*/manifest.json')}
        previous_bindings = set((root / 'management/review-bindings').glob('*.json'))
        try:
            return _review_receipt(root, binding, source_roots)
        except BaseException:
            for path in set((root / 'management/project-chain').glob('*.json')) - previous_chain:
                path.unlink()
            for path in {p.parent for p in (root / 'management/evidence').glob('*/manifest.json')} - previous_bundles:
                shutil.rmtree(path)
            for path in set((root / 'management/review-bindings').glob('*.json')) - previous_bindings:
                path.unlink()
            raise


def verify_response_registration(root, binding):
    identity = response_identity(root,binding['response'])
    check_archived_response(root, identity)
    expected = {key: binding.get(key) for key in ('display', 'scope', 'direction_sha256')}
    if 'purpose' in binding:
        expected['purpose'] = binding['purpose']
    for name in response_registrations(root, identity):
        require(json.loads(file(root, name).read_text()) == expected,
                'response authority was rebound to another display, scope or direction')
    return binding


@lru_cache(maxsize=1)
def _ledger_store():
    path = Path(__file__).resolve().parents[2] / 'orchestration/tools/ledger_store.py'
    spec = importlib.util.spec_from_file_location('review_evidence_ledger_store', path)
    store = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(store)
    return store


@contextlib.contextmanager
def authority_session(root, authority_db=None):
    ledger = _ledger_store()
    database = (Path(root) / ledger.TASKS).resolve()
    if authority_db is not None:
        session = ledger.as_session(authority_db)
        location = session.ledger_path()
        require(location is not None and database == location.resolve(), 'authority connection must belong to this project PM database')
        yield session
    else:
        with ledger.open_store(Path(root), 'tasks', path=database).session(readonly=True) as session:
            yield session


@contextlib.contextmanager
def authority_connection(root, authority_db=None):
    database = (Path(root) / _ledger_store().TASKS).resolve()
    if authority_db is not None:
        location = _ledger_store().open_store(Path(root), 'tasks').ledger_path(authority_db)
        require(location is not None and database == location.resolve(), 'authority connection must belong to this project PM database')
        yield authority_db
    else:
        store = _ledger_store().open_store(Path(root), 'tasks', path=database)
        with contextlib.closing(store.reader()) as db:
            yield db


def verify_human_receipt(root, receipt, *, artifacts=None, direction_sha256=None, authority_db=None, resume=False):
    """A PM human observation must be a receipt of its actual answered attention record."""
    view, manifest = verify_bundle(root, receipt)
    binding = check_review_binding(manifest['context'], direction_sha256=direction_sha256)
    check_archived_response(root, response_identity(root, binding['response']))
    require(resume == (binding.get('purpose') == 'resume'), 'review receipt purpose differs')
    wanted = {(row['path'], row['sha256']) for row in artifacts or ()}
    shown = {(row['path'], row['sha256']) for row in binding.get('artifacts', ())}
    require(not wanted or wanted <= shown, 'human observation does not cover the current artifacts')
    if team_present(root):
        with authority_session(root, authority_db) as db:
            rows = authority_records(db)
            tasks = [json.loads(raw) for (raw,) in db.fetch_all('tasks.task_data')]
        connection = next((row for kind, row in rows if kind == 'p1_connection'
                           and row.get('confirmation_receipt') == receipt), None)
        # A later closed team source takes precedence over the retained connection.
        closed_team = any(kind == 'direction_sample' and row.get('closed') and row.get('confirmation_receipt') == receipt for kind, row in rows)
        if connection and not closed_team:
            with authority_session(root, authority_db) as db:
                checked_p1_connection(root, db, connection)
            return binding
        attention = next((row for kind, row in rows if kind == 'human_attention'
                          and row.get('id') == binding['request_id']), {})
        require(attention.get('seconds') is not None and attention.get('response_message') == binding['quote']
                and attention.get('context', {}).get('scope') == binding['scope'],
                'human receipt must come from the actual answered PM human_attention')
        receipts = list(attention.get('review_receipts', ()))
        receipts += [row.get('confirmation_receipt') for kind, row in rows if kind == 'direction_sample']
        receipts += [(task.get('human_review') or {}).get('review_receipt') for task in tasks]
        require(receipt in receipts, 'human receipt has no trusted PM binding operation')
        _, displayed = verify_bundle(root, attention['display_bundle'])
        reply_view, replied = verify_bundle(root, attention['response_bundle'])
        if resume:
            sender = response_sender(reply_view, attention['response'], attention.get('response_id'))
            require(sender == attention.get('response_person') == binding['person'], '答复人与登记决定人不符')
        require(binding['display']['path'] == attention['display']
                and any(row['logical_path'] == binding['display']['path'] and row['sha256'] == binding['display']['sha256']
                        for row in displayed['files'])
                and any(row['logical_path'] == binding['response']['path'] and row['sha256'] == binding['response']['sha256']
                        for row in replied['files']), 'human receipt differs from the real display or response')
    return binding


def p1_connection_source(root, db, stage_reference, contract_path):
    """Read-only admission proof, shared by connection and every later consumption."""
    db = _ledger_store().as_session(db)
    identity = project_identity(root, False)['project_id']
    bound = [json.loads(raw) for (raw,) in db.fetch_all('tasks.project_identities')]
    require(not bound or all(row.get('project_id') == identity for row in bound),
            'project_mismatch: task database belongs to another project')
    try:
        stored = json.loads(verify_ref(root, stage_reference).read_text())
    except (ValueError, OSError, TypeError) as error:
        raise ValueError('receipt_unregistered: successful stage receipt reference required') from error
    require(stored.get('project_id'), 'legacy_no_chain: intake_register source=legacy, then present the old product scopes for confirmation and review; complete P-1 if direction is missing; never back-sign')
    require(stored['project_id'] == identity, 'project_mismatch: stage receipt belongs to another project')
    require(stored.get('role') == 'product' and stored.get('stage') == 'P-1', 'not_p1: product P-1 receipt required')
    rows = project_chain(root)
    def registration(value, kind):
        row = next((r for r in rows if r['ref'] == value and r['kind'] == kind), None)
        require(row, 'receipt_unregistered: reference is absent from project chain')
        require(row['mode_at_seal'] == 'single_conversation', 'sealed_under_team: source was sealed with team files')
        return row
    registration(stage_reference, 'stage_receipt')
    registration(stored['bundle'], 'bundle')
    view, manifest = stage_receipt(root, stored['bundle'])
    state = json.loads(file(view, manifest['context']['state_path']).read_text())
    require(state.get('role') == 'product' and state.get('current') == 'P-1'
            and state.get('next') == 'P-2', 'not_p1: successful product P-1 transition required')
    require((state.get('tone_contract') or {}).get('path') == contract_path,
            'content_changed: source confirms another direction path')
    tone = tone_module()
    data = tone.read(view, contract_path)
    reviewed = tone.direction_binding(contract_path, data)
    try:
        current = tone.read(root, contract_path)
        require(tone.direction_binding(contract_path, current) == reviewed, 'direction changed')
        parts = {item['path']: item['sha256'] for item in data['parts'].values()}
        for name, sha in parts.items():
            verify_ref(root, dict(path=name, sha256=sha))
        # The complete confirmed contract is a consumed artifact as well.
        verify_ref(root, state['tone_contract'])
    except (ValueError, OSError, KeyError) as error:
        raise ValueError('content_changed: direction, parts or confirmation changed') from error
    receipt = data.get('confirmation', {}).get('review_receipt')
    registration(receipt, 'bundle')
    try:
        reply_view, replied = verify_bundle(root, receipt)
        binding = check_review_binding(replied['context'], direction_sha256=reviewed['direction_sha256'],
                                       scope=state['scope'], person=data['confirmation']['person'], quote=data['confirmation']['quote'])
        verify_response_registration(root, binding)
        request = json.loads(file(view, state['request']).read_text())
        response = json.loads(file(view, state['response']).read_text())
        require(binding.get('actor') == 'user' and response.get('actor') == 'user'
                and response.get('choice') == 'confirm', 'actual complete user approval required')
        require(request['request_id'] == response['request_id'] == binding['request_id']
                and request['scope'] == response['scope'] == binding['scope']
                and request['artifact_sha256'] == response['artifact_sha256'] == hashlib.sha256(json.dumps(sorted([[r['path'], reviewed['direction_sha256'] if r['path'] == contract_path else r['sha256']] for r in state['artifacts']]), ensure_ascii=False, separators=(',', ':')).encode()).hexdigest(),
                'displayed scope or artifacts changed')
        require(all(ref(view, request['display_evidence'])[k] == binding['display'][k] for k in ('path', 'sha256'))
                and request['display_sha256'] == response['display_sha256'] == binding['display']['sha256']
                and response['source'] == data['confirmation']['source'] == binding['response']['path']
                and response.get('response_id') == binding['response'].get('response_id')
                and response['quote'] == binding['quote']
                and response['message_sha256'] == binding['response']['message_sha256'], 'answer binding changed')
        require(response_message(reply_view, binding['response']['path'], binding['response'].get('response_id')) == binding['quote']
                == response_message(view, response['source'], response.get('response_id')), 'complete answer changed')
        shown = {(r['path'], r['sha256']) for r in binding.get('artifacts', [])}
        require(set(parts.items()) <= shown, 'display did not cover direction parts')
        tone.check_direction_scope(view, data, state['scope'])
    except (ValueError, OSError, KeyError, TypeError) as error:
        raise ValueError('reply_incomplete: ' + str(error)) from error
    # Replay the actual sealed fit, using the original single-conversation view.
    # No team exception is granted to a live/current review here.
    fit = tone.direction_review(view, data, state['tone_fit_review'], registry_root=view, historical=True)
    require(fit['mode'] == 'same_instance', 'sealed_under_team: source must retain same_instance review')
    return dict(project_id=identity, stage_receipt=stage_reference, confirmation_receipt=receipt,
                reviewed_direction=reviewed, parts=parts, checker_mode='same_instance', checker=fit['checker'],
                producer=fit['producer'], tone_contract=contract_path, activity_scope=state['scope'])


def checked_p1_connection(root, db, connection):
    db = _ledger_store().as_session(db)
    source = p1_connection_source(root, db, connection['stage_receipt'], connection['tone_contract'])
    require(all(connection.get(key) == value for key, value in source.items()),
            'content_changed: saved connection differs from sealed source')
    bindings = [json.loads(raw) for (raw,) in db.fetch_all('tasks.project_identities')]
    require(bindings and all(row.get('project_id') == source['project_id'] for row in bindings),
            'project_mismatch: database identity binding missing or changed')
    return dict(connection, source_kind='p1_connection')


def historical_single_fit(root, db, view, record):
    """Only an admitted source's exact original snapshot can use its old review mode."""
    db = _ledger_store().as_session(db)
    for (raw,) in db.fetch_all('tasks.p1_connections'):
        source = checked_p1_connection(root, db, json.loads(raw))
        stored = json.loads(verify_ref(root, source['stage_receipt']).read_text())
        original, manifest = stage_receipt(root, stored['bundle'])
        state = json.loads(file(original, manifest['context']['state_path']).read_text())
        if Path(view).resolve() == original.resolve() and record == state.get('tone_fit_review'):
            return True
    return False


def resolve_p1_source(root, db, receipt):
    """Recheck a closed direction source. Imported single-conversation sources use the same interface."""
    db = _ledger_store().as_session(db)
    identity = project_identity(root, False)['project_id']
    registered_project_ref(root, receipt, 'bundle')
    directions = [json.loads(raw) for (raw,) in db.fetch_all('tasks.direction_samples')]
    direction = next((row for row in directions if row.get('closed') and row.get('confirmation_receipt') == receipt), None)
    if not direction:
        connections = [json.loads(raw) for (raw,) in db.fetch_all('tasks.p1_connections')]
        connection = next((row for row in connections if row.get('confirmation_receipt') == receipt), None)
        require(connection, 'receipt_unregistered: no closed P-1 source')
        return checked_p1_connection(root, db, connection)
    task=db.fetch_one('tasks.task', direction['id'])
    task=json.loads(task[0]) if task else {}
    require(task.get('state')=='done' and not task.get('needs_recheck'), 'receipt_unregistered: P-1 task is not effectively complete')
    tone = tone_module()
    data = tone.read(root, tone.DEFAULT_PATH)
    require(direction.get('reviewed_direction') == tone.direction_binding(tone.DEFAULT_PATH, data),
            'content_changed: direction source changed')
    binding = verify_human_receipt(root, receipt, direction_sha256=direction['reviewed_direction']['direction_sha256'], authority_db=db)
    verify_response_registration(root, binding)
    for item in data['parts'].values():
        verify_ref(root, item)
    return dict(direction, project_id=identity, source_kind='direction_sample',
                parts={value['path']:value['sha256'] for value in data['parts'].values()},
                scope=[row['id'] for row in tone.profile(root,data)['scopes']])


def png_dimensions(path):
    """Decode PNG chunk checksums and the decompressed scanline structure, without dependencies."""
    raw = path.read_bytes()
    require(raw.startswith(b'\x89PNG\r\n\x1a\n'), 'actual decodable PNG screenshot required')
    offset, chunks, payload, header, ended, palette = 8, [], bytearray(), None, False, None
    while offset < len(raw):
        require(offset + 12 <= len(raw), 'truncated PNG chunk')
        size = int.from_bytes(raw[offset:offset+4], 'big')
        kind, data = raw[offset+4:offset+8], raw[offset+8:offset+8+size]
        require(re.fullmatch(b'[A-Za-z]{4}',kind) and 65 <= kind[2] <= 90, 'invalid PNG chunk type')
        require(offset + size + 12 <= len(raw), 'truncated PNG data')
        crc = int.from_bytes(raw[offset+8+size:offset+12+size], 'big')
        require(zlib.crc32(kind + data) & 0xffffffff == crc, 'PNG checksum mismatch')
        if not chunks:
            require(kind == b'IHDR' and size == 13, 'PNG IHDR required')
            header = struct.unpack('>IIBBBBB', data)
        require(kind != b'IHDR' or not chunks, 'duplicate PNG IHDR')
        require(not 65 <= kind[0] <= 90 or kind in {b'IHDR',b'PLTE',b'IDAT',b'IEND'}, 'unsupported PNG critical chunk')
        if kind == b'PLTE':
            require(palette is None and b'IDAT' not in chunks and 3 <= size <= 768 and size % 3 == 0, 'invalid PNG palette')
            palette = size // 3
        if kind == b'IDAT':
            require(b'IDAT' not in chunks or chunks[-1] == b'IDAT', 'PNG pixel chunks must be consecutive')
            payload.extend(data)
        if kind == b'IEND':
            require(size == 0 and offset + 12 == len(raw), 'invalid PNG ending')
            ended = True
        chunks.append(kind)
        offset += size + 12
    require(header and ended and payload, 'complete PNG screenshot required')
    width, height, depth, color, compression, filtering, interlace = header
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(color)
    allowed = {0: (1,2,4,8,16), 2: (8,16), 3: (1,2,4,8), 4: (8,16), 6: (8,16)}
    require(width and height and width * height <= 100_000_000 and channels and depth in allowed[color]
            and compression == filtering == 0 and interlace in (0,1), 'unsupported or invalid PNG pixels')
    require(color != 3 or palette is not None and palette <= 2**depth, 'indexed PNG requires a valid palette')
    require(color not in (0,4) or palette is None, 'grayscale PNG cannot have a palette')
    decoder = zlib.decompressobj()
    limit = width * height * channels * 2 + height * 8 + 1024
    try:
        pixels = decoder.decompress(bytes(payload), limit + 1)
    except zlib.error as error:
        raise ValueError('invalid PNG pixel stream') from error
    require(decoder.eof and not decoder.unused_data and len(pixels) <= limit, 'invalid PNG pixel stream')
    passes = [(0,0,1,1)] if interlace == 0 else [(0,0,8,8),(4,0,8,8),(0,4,4,8),(2,0,4,4),(0,2,2,4),(1,0,2,2),(0,1,1,2)]
    at = 0
    for x,y,dx,dy in passes:
        w, h = max(0,(width-x+dx-1)//dx), max(0,(height-y+dy-1)//dy)
        if not w or not h:
            continue
        stride = (w * channels * depth + 7)//8
        previous = bytearray(stride)
        for _ in range(h):
            require(at + stride + 1 <= len(pixels) and pixels[at] <= 4, 'invalid PNG scanline')
            if color == 3:
                filtering = pixels[at]
                row = bytearray(pixels[at+1:at+1+stride])
                for index in range(stride):
                    left = row[index-1] if index else 0
                    up = previous[index]
                    corner = previous[index-1] if index else 0
                    if filtering == 1:predictor=left
                    elif filtering == 2:predictor=up
                    elif filtering == 3:predictor=(left+up)//2
                    elif filtering == 4:
                        estimate=left+up-corner
                        distances=[abs(estimate-left),abs(estimate-up),abs(estimate-corner)]
                        predictor=(left,up,corner)[distances.index(min(distances))]
                    else:predictor=0
                    row[index]=(row[index]+predictor)&255
                indices=[(row[(index*depth)//8] >> (8-depth-(index*depth)%8)) & ((1<<depth)-1) for index in range(w)]
                require(all(index < palette for index in indices), 'PNG pixel index is outside its palette')
                previous=row
            at += stride + 1
    require(at == len(pixels), 'PNG decoded size mismatch')
    return width, height


def main():
    import argparse
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project',type=Path,required=True)
    parser.add_argument('--review-binding',required=True,help='project-relative JSON with the actual displayed request and complete human response')
    args=parser.parse_args()
    try:
        binding=json.loads(file(args.project,args.review_binding).read_text(encoding='utf-8'))
        if binding.get('direction_sha256'):
            tone = tone_module()
            draft=binding.get('direction_draft')
            require(isinstance(draft,dict),'direction binding needs direction_draft:{path,sha256} from tool_receipt.contract; correct the binding without changing the actual display or reply')
            verify_ref(args.project,draft)
            data=tone.validate(args.project,draft['path'],confirmed=False,_pending_human=True)
            binding['scope']=tone.check_direction_scope(args.project,data,binding.get('scope'))
            expected=tone.direction_binding(tone.DEFAULT_PATH,data)['direction_sha256']
            require(binding['direction_sha256']==expected,'direction_reference.direction_sha256 differs from the current draft; if the draft changed after display, display it again and obtain the actual reply; otherwise correct the binding before retrying')
            shown=verify_ref(args.project,binding['display']).read_text(encoding='utf-8')
            require(expected in shown,'display record lacks direction_reference.direction_sha256; if absent from the actual display, show that direction digest and obtain the actual reply; do not backfill an old display')
            binding['response']['message_sha256']=digest(response_message(args.project,binding['response']['path'],binding['response'].get('response_id')))
        result={'allowed':True,'review_receipt':review_receipt(args.project,binding),
                'limitation':'Binds recorded bytes and scope; does not authenticate the human or establish professional quality.'}
    except (ValueError,OSError,KeyError,TypeError,AttributeError) as error:
        print(json.dumps({'allowed':False,'error':str(error)},ensure_ascii=False));return 1
    print(json.dumps(result,ensure_ascii=False));return 0


if __name__=='__main__':
    raise SystemExit(main())
