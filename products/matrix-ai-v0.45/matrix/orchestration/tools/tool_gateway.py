"""Host-side capability gateway. Keep this object, its database and service credentials
outside worker access. A CLI worker can read its own bounded run credential. A shared writable filesystem is NOT an isolation boundary.
Adapters are trusted host code: they must honor connection/resource/operation and
must not expose arbitrary script, URL, credentials or alternate resource arguments.
"""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import secrets
import time


spec = importlib.util.spec_from_file_location('matrix_ledger_guard', Path(__file__).with_name('write_guard.py'))
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)


class Denied(ValueError):
    pass


def require(ok, message):
    if not ok:
        raise Denied(message)


def encoded(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'))


SCHEMA = '''
              CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY, body TEXT NOT NULL, active INTEGER NOT NULL);
              CREATE TABLE IF NOT EXISTS revoked(grant_id TEXT PRIMARY KEY);
              CREATE TABLE IF NOT EXISTS calls(token TEXT, id TEXT, request TEXT, state TEXT, response TEXT,
                grant_id TEXT, lock_key TEXT, PRIMARY KEY(token,id));
            '''


def review_ledger(root, *, before=None, vault=None):
    """Trusted stopped-side probe. Never construct a gateway or emit raw database errors."""
    import sqlite3
    from contextlib import closing
    spec = importlib.util.spec_from_file_location('upgrade_legacy', Path(__file__).with_name('upgrade_legacy.py'))
    legacy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(legacy)
    path = root / guard.load_store().CREDENTIALS
    try:
        for suffix in ('', '-wal', '-shm', '-journal'):
            item = Path(str(path) + suffix)
            if item.is_symlink() or item.exists() and (not item.is_file() or item.stat().st_nlink != 1):
                raise Denied()
        require(path.resolve() == path and path.stat().st_mode & 0o077 == 0, 'unsafe database')
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=0)) as db:
            db.execute('PRAGMA trusted_schema=OFF')
            db.execute('BEGIN')
            with legacy.U.scratch(root) as temp:
                expected = legacy.target_schema('credentials', temp)
            result = (legacy.check_db(db, 'credentials', before, expected) if before else
                      legacy.inspect_db(db, 'credentials', expected))
            result.update(active=db.execute('SELECT count(*) FROM sessions WHERE active IS NOT 0').fetchone()[0],
                          pending=db.execute("SELECT count(*) FROM calls WHERE state IS NOT 'completed'").fetchone()[0])
            if vault is not None:
                require(before and not result['active'] and not result['pending'], 'unsafe state')
                require(vault.resolve() == vault and vault.is_dir() and root not in vault.parents and vault != root
                        and vault.stat().st_mode & 0o077 == 0, 'unsafe vault')
                backup = vault / 'gateway.sqlite3'
                fd = os.open(backup, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
                os.close(fd)
                with closing(sqlite3.connect(backup)) as saved:
                    db.backup(saved)
                    saved.execute('PRAGMA journal_mode=DELETE')
                    require(legacy.check_db(saved, 'credentials', before, expected) == {
                        k: result[k] for k in ('schema', 'protected', 'original', 'fingerprint')}, 'backup differs')
            return result
    except (sqlite3.Error, OSError, ValueError):
        raise Denied('凭据库无法安全复核') from None


class Gateway:
    """Only call() is worker-facing. All other methods require trusted host access.

    live_check receives instance/task/run/baseline identity and must reject revoked,
    closed, reassigned or stale work. True is required; absence fails closed.
    Adapter errors are uncertain: never retry external writes automatically.
    """
    def __init__(self, database, grants, adapters, live_check, *, root=None):
        self.root = root
        if root:
            guard.ledger_evidence().maintenance(root)
        self.path = Path(database)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        require(not self.path.is_symlink(), 'unsafe gateway database')
        self.grants = json.loads(encoded(grants))
        self.adapters = dict(adapters)
        self.live_check = live_check
        with self._store(SCHEMA).session(timeout=15):
            os.chmod(self.path, 0o600)

    def _store(self, schema=''):
        return guard.ledger_store_for(self.root, 'credentials', path=self.path.resolve(), schema=schema)

    def db(self, schema=''):
        return self._store(schema).writer(timeout=15, named=True)

    @staticmethod
    def key(token):
        return hashlib.sha256(token.encode()).hexdigest()

    def open_run(self, instance, task, run, baseline, grant_ids, expires_at, *, identity=None):
        require(instance and task and run and baseline and (grant_ids or identity), 'explicit execution binding required')
        require(expires_at > time.time(), 'run already expired')
        body = dict(instance=instance, task=task, run=run, baseline=baseline, grants=grant_ids, grant_fingerprints={}, expires_at=expires_at)
        if self.root:
            body['generation'] = guard.ledger_evidence().maintenance(self.root).get('generation')
        if identity is not None:
            required = {'project_id','purpose','task_ids','versions','instance_revision','config_generation'}
            require(isinstance(identity, dict) and required <= identity.keys(), 'complete runtime identity required')
            body['identity'] = json.loads(encoded(identity))
        for gid in grant_ids:
            g = self.grants[gid]
            require(type(g.get('revision')) is int and g['revision'] > 0, 'positive authorization revision required')
            body['grant_fingerprints'][gid] = hashlib.sha256(encoded(g).encode()).hexdigest()
            require(g['instance'] == instance and task in g['tasks'], 'grant belongs to another instance/task')
            require(g['expires_at'] >= expires_at, 'run outlives authorization')
        require(self.live_check(body) is True, 'execution not current')
        token = secrets.token_urlsafe(32)
        with self._store().session(timeout=15, named=True) as db:
            db.apply('credentials.add_session', self.key(token), encoded(body))
        return token  # Delivered only to this worker through its host channel.

    def authenticate(self, token, expected=None):
        """Resolve a run credential without exposing its bytes or permitting a worker actor."""
        require(isinstance(token, str) and token, 'execution credential required')
        with self._store().session(timeout=15, named=True) as db:
            row = db.fetch_one('credentials.session', self.key(token))
        require(row and row['active'], 'unknown or revoked execution')
        session = json.loads(row['body'])
        if self.root:
            guard.ledger_evidence().check_generation(self.root, session)
        expired = not session['expires_at'] > time.time()
        if expired or self.live_check(session) is not True:
            try:
                self.revoke_run(token)
            except guard.load_store().LedgerBusy:
                # 过期已确定，下次核验再补撤销。其他失效原因仍须写成撤销。
                if not expired:
                    raise
            raise Denied('expired, stopped or stale execution')
        require(not expected or all(session.get('identity', {}).get(k) == v for k,v in expected.items()), 'execution binding mismatch')
        return session

    def revoke_execution(self, run):
        """Host termination/replacement path; idempotently invalidate every token for this run."""
        with self._store().session(timeout=15, named=True) as db:
            for row in db.fetch_all('credentials.active_sessions'):
                if json.loads(row['body'])['run'] == run:
                    db.apply('credentials.revoke_session', row['token'])

    def revoke_run(self, token):
        with self._store().session(timeout=15, named=True) as db:
            db.apply('credentials.revoke_session', self.key(token))

    def revoke_grant(self, gid):
        with self._store().session(timeout=15, named=True) as db:
            db.apply('credentials.revoke_grant', gid)

    def call(self, token, call_id, grant_id, operation, resource, parameters):
        require(isinstance(call_id, str) and call_id and isinstance(parameters, dict), 'call id and object parameters required')
        key = self.key(token)
        request = encoded(dict(grant=grant_id, operation=operation, resource=resource, parameters=parameters))
        with self._store().session(timeout=15, named=True, immediate=True) as db:
            row = db.fetch_one('credentials.session', key)
            require(row and row['active'], 'unknown or revoked execution')
            session = json.loads(row['body'])
            if self.root:
                guard.ledger_evidence().check_generation(self.root, session)
            require(session['expires_at'] > time.time() and self.live_check(session) is True, 'expired, stopped or stale execution')
            require(grant_id in session['grants'] and grant_id in self.grants, 'tool grant not assigned to this execution')
            g = self.grants[grant_id]
            require(session.get('grant_fingerprints', {}).get(grant_id) == hashlib.sha256(encoded(g).encode()).hexdigest(), 'authorization changed; open a new run after review')
            require(not db.fetch_one('credentials.revoked', grant_id), 'tool authorization revoked')
            require(g['expires_at'] > time.time() and g['instance'] == session['instance'] and session['task'] in g['tasks'], 'authorization binding changed')
            require(operation in g['operations'] and resource in g['resources'], 'operation or resource outside grant')
            adapter = self.adapters.get(g['connection'])
            require(adapter is not None, 'authorized connection unavailable; no implicit fallback')
            adapter.validate(operation, resource, parameters)
            old = db.fetch_one('credentials.call', key, call_id)
            if old:
                require(old['request'] == request, 'call id reused with different request')
                require(old['state'] == 'completed', 'call pending or uncertain; reconcile before retry')
                return json.loads(old['response'])
            require(type(g['max_calls']) is int and g['max_calls'] > 0, 'explicit positive tool quota required')
            count = db.scalar('credentials.call_count', grant_id)
            require(count < g['max_calls'], 'tool quota exhausted')
            # Host chooses the actual session lock, not the model or the grant author.
            lock_key = adapter.lock_key(resource)
            require(isinstance(lock_key, str) and lock_key, 'adapter must declare a session/resource lock')
            require(not db.fetch_one('credentials.occupied', lock_key), 'tool session/resource busy or uncertain')
            db.apply('credentials.reserve', key, call_id, request, 'executing', None, grant_id, lock_key)
        try:
            # The adapter retains service credentials. A CLI worker can see its own bounded run credential.
            result = adapter.invoke(operation, resource, json.loads(encoded(parameters)))
            response = encoded(dict(result=result, instance=session['instance'], task=session['task'],
                                    run=session['run'], grant=grant_id, authorization_revision=g['revision'],
                                    operation=operation, resource=resource))
        except BaseException:
            with self._store().session(timeout=15, named=True) as db:
                db.apply('credentials.mark_uncertain', key, call_id)
            raise
        with self._store().session(timeout=15, named=True) as db:
            db.apply('credentials.complete', response, key, call_id)
        return json.loads(response)

    def settle(self, token, call_id, result, evidence):
        """Trusted host reconciles actual outcome after checking remote service.
        Never clears a reservation merely because a timeout elapsed.
        """
        require(isinstance(evidence, str) and evidence.strip(), 'actual reconciliation evidence required')
        with self._store().session(timeout=15, named=True) as db:
            row = db.fetch_one('credentials.state', self.key(token), call_id)
            require(row and row['state'] in {'executing', 'uncertain'}, 'only unsettled operations may be reconciled')
            db.apply('credentials.complete', encoded({'result': result, 'reconciliation_evidence': evidence}), self.key(token), call_id)


class FileArtifactAdapter:
    """Reference adapter for host-owned candidate artifacts, not a general filesystem.
    Workers must not have direct access to the protected root. External adapters use
    the same validate/lock_key/invoke contract and need their own isolation tests.
    """
    def __init__(self, root, resources):
        self.root = Path(root).resolve()
        self.resources = dict(resources)

    def target(self, resource):
        require(resource in self.resources, 'unknown artifact resource')
        ref = Path(self.resources[resource])
        require(not ref.is_absolute() and '..' not in ref.parts and str(ref) not in {'.', ''}, 'unsafe artifact mapping')
        p = self.root / ref
        require(p.resolve().is_relative_to(self.root) and not any(x.is_symlink() for x in [p, *p.parents] if x != self.root and self.root in x.parents), 'artifact path escapes protected root')
        return p

    def validate(self, operation, resource, parameters):
        self.target(resource)
        require(operation in {'read', 'write'}, 'unsupported artifact operation')
        require(set(parameters) == ({'content'} if operation == 'write' else set()), 'unexpected adapter parameters')
        if operation == 'write':
            require(isinstance(parameters['content'], str) and len(parameters['content'].encode()) <= 2_000_000, 'artifact content must be bounded text')

    def lock_key(self, resource):
        return 'artifact:' + str(self.target(resource))

    def invoke(self, operation, resource, parameters):
        self.validate(operation, resource, parameters)
        p = self.target(resource)
        if operation == 'read':
            return {'content': p.read_text()}
        p.parent.mkdir(parents=True, exist_ok=True)
        temporary = p.with_name('.artifact-' + secrets.token_hex(12))
        try:
            temporary.write_text(parameters['content'])
            os.replace(temporary, p)
        finally:
            temporary.unlink(missing_ok=True)
        return {'sha256': hashlib.sha256(p.read_bytes()).hexdigest()}
