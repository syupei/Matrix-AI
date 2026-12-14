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
    require(not rel.is_absolute() and '..' not in rel.parts and '\\' not in tail,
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


def project_identity(root, create=False):
    root = Path(root).resolve()
    path = staged_path(root, IDENTITY_PATH)
    if not path.exists() and not create:
        raise ValueError('identity_missing: project identity is absent')
    with project_lock(root):
        if not path.exists():
            package = None
            if (root / 'management/install-receipt.json').exists():
                package = json.loads(file(root, 'management/install-receipt.json').read_text()).get('package')
            body = dict(format='matrix-project-identity/1', project_id=secrets.token_hex(16),
                        created_at=utc_now(), created_by='review_evidence.py', package=package)
            batch_file(root, IDENTITY_PATH, json.dumps(body, ensure_ascii=False, sort_keys=True))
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
    seen = set()
    for row in manifest['files']:
        require(isinstance(row, dict) and set(row) == {'logical_path', 'sha256'} and row['logical_path'] not in seen,
                'invalid or duplicate evidence bundle member')
        seen.add(row['logical_path'])
        verify_ref(view, {'path': row['logical_path'], 'sha256': row['sha256']})
    actual = {p.relative_to(view).as_posix() for p in view.rglob('*') if p.is_file()}
    require(actual == seen, 'evidence bundle member set changed')
    return view, manifest


def verify_registered_bundle(root, value):
    try:
        return verify_bundle(root, value)
    except (ValueError, OSError, KeyError, TypeError, AttributeError) as error:
        raise EvidenceIntegrityError('项目证据损坏，需人处理：' + str(error)) from error


def register_stage_receipt(root, bundle):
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
    source=Path(response['path'])
    require(not source.is_absolute() and '..' not in source.parts,'project-relative response source required')
    # Verification may replay a sealed response after the live source was archived.
    # Registration already validates the file; identity needs only its stable name.
    return {'source':source.as_posix(),'response_id':response.get('response_id')}


def _review_receipt(root, binding, source_roots=None):
    check_review_binding(binding)
    response = binding['response']
    source_roots=source_roots or {}
    message = response_message(source_roots.get(response['path'],root), response['path'], response.get('response_id'))
    require(message == binding['quote'].strip(), 'confirmation quote must equal the complete response message')
    require(digest(message) == response['message_sha256'], 'response message changed')
    identity = response_identity(root,response)
    registration = Path(root) / 'management/review-bindings' / (digest(identity) + '.json')
    authority = {key: binding.get(key) for key in ('display', 'scope', 'direction_sha256')}
    if 'purpose' in binding:
        authority['purpose'] = binding['purpose']
    if staged_path(root, registration.relative_to(root).as_posix()).exists():
        require(json.loads(file(root, registration.relative_to(root).as_posix()).read_text()) == authority,
                'the same response is already bound to another display, scope or direction; save each actual new reply in its own source file')
    # A failed display/hash check must not consume the person's real reply. The
    # content-addressed bundle is harmless until registration succeeds atomically.
    bundle = seal_bundle(root, [binding['display'], {'path': response['path'], 'sha256': response['sha256']}], binding, follow_refs=False,source_roots=source_roots)
    batch_file(root, registration.relative_to(root).as_posix(),
                      json.dumps(authority, ensure_ascii=False, sort_keys=True))
    return bundle



def review_receipt(root, binding, *, source_roots=None):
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
    name = 'management/review-bindings/' + digest(identity) + '.json'
    registered = json.loads(file(root, name).read_text())
    expected = {key: binding.get(key) for key in ('display', 'scope', 'direction_sha256')}
    if 'purpose' in binding:
        expected['purpose'] = binding['purpose']
    require(registered == expected,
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
    require(resume == (binding.get('purpose') == 'resume'), 'review receipt purpose differs')
    wanted = {(row['path'], row['sha256']) for row in artifacts or ()}
    shown = {(row['path'], row['sha256']) for row in binding.get('artifacts', ())}
    require(not wanted or wanted <= shown, 'human observation does not cover the current artifacts')
    database = _ledger_store().open_store(Path(root), 'tasks')
    if database.present():
        with authority_session(root, authority_db) as db:
            rows = [(kind, json.loads(raw)) for kind, raw in db.fetch_all('tasks.record_data')]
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
