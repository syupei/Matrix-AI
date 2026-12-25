"""Ledger seam ledger-store/1. A store provides read-only connections and delegates writes to the trusted writer.

A store backs one protected ledger. It must offer every capability the write chain
relies on; a store lacking one grants nothing. Another backend ships with evidence of
equal transactions, tamper detection and migration before it replaces SQLite.
The contract uses ledger-store/<integer major version>. New methods are additive
and keep the major version.

Stable when the store changes (callers may rely on these): CONTRACT, CAPABILITIES,
OPERATIONS (each name with its kind, access, parameter count, result and ordering),
the KINDS names, open_store, missing, IMPLEMENTATIONS, DEFAULT, the LedgerSession
methods, and LedgerError with LedgerConflict, LedgerBusy and LedgerUnavailable.
SQLite only, may change with another store: SqliteStore, SQLITE_OPERATIONS, the
schema texts and file locations (SINGLE, AFFAIRS, TASKS, COORDINATION, CREDENTIALS),
bind and as_session (they take a sqlite3 connection), and the transitional error
classes that also inherit the sqlite3 error they replace.
Stable operation names (step 8) each have a SQLite-only SQL mapping:
tasks.input_admissions, tasks.gap, tasks.instances, tasks.authorized_outputs, tasks.record_data,
tasks.task_data, tasks.project_identities, tasks.p1_connections, tasks.direction_samples,
tasks.task, tasks.launches, tasks.all_records, tasks.launch, tasks.task_events_after,
tasks.native_write, tasks.grants_newest, tasks.grant, tasks.update_grant, tasks.add_grant,
tasks.task_changes, tasks.update_config, tasks.records, tasks.save_record, tasks.grants_by_id,
tasks.revision, tasks.events, tasks.commands_newest, tasks.actor_commands, tasks.task_history,
tasks.ended_tasks, tasks.config, tasks.tasks_by_id, tasks.save_task, tasks.task_page,
tasks.event_page, tasks.replay, tasks.meta_count, tasks.add_config, tasks.update_result,
tasks.clear_pending, tasks.tasks, tasks.grants_ordered, tasks.changes, tasks.save_batch,
tasks.rollback_batch, tasks.release_batch, tasks.clear_recovery.
Stable: LedgerSession.in_transaction(), LedgerError.operational (storage operation failure).
SQLite only: _compat_errors accepts errors from legacy callbacks.
Stable operation names (step 9) each have a SQLite-only SQL mapping:
single.receipts, single.add_receipt, single.stop, single.save_stop, single.stops_by_id,
single.update_stop, single.update_decision, single.add_decision, single.add_grant,
affairs.permission, affairs.add_permission.
"""
from pathlib import Path as _Path
import sqlite3
from contextlib import closing as _closing, contextmanager as _contextmanager
from functools import lru_cache as _lru_cache
import sys as _sys

CONTRACT = 'ledger-store/1'
# row_triggers: rows change only through the trusted writer; schema_digest: structure changes are detectable;
# transactions: a decision and its grant land together; unique_consume: one key is used at most once.
CAPABILITIES = ('row_triggers', 'schema_digest', 'transactions', 'unique_consume')
SINGLE = 'management/write-control/single.sqlite3'
AFFAIRS = 'management/write-control/affairs.sqlite3'
SINGLE_SCHEMA = '''
CREATE TABLE IF NOT EXISTS receipts (id TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS decisions (id TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS stops (id TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS write_grants (id TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS replies (id TEXT PRIMARY KEY, data TEXT NOT NULL);
'''
AFFAIRS_SCHEMA = 'CREATE TABLE IF NOT EXISTS permissions (id TEXT PRIMARY KEY, data TEXT, remaining INTEGER)'


TASKS = 'management/runtime/tasks.sqlite3'
COORDINATION = 'management/runtime/coordination.sqlite3'
CREDENTIALS = 'management/runtime/run-credentials.sqlite3'
KINDS = {'single': (SINGLE, SINGLE_SCHEMA), 'affairs': (AFFAIRS, AFFAIRS_SCHEMA),
         'tasks': (TASKS, None), 'coordination': (COORDINATION, None), 'credentials': (CREDENTIALS, None)}


# kind, access, parameter count, result, ordering or conflict semantics.
# Rows support positional indexing and, for named connections, column names.
OPERATIONS = {
    'single.latest_receipt': ('single', 'read', 0, 'one', 'reverse insertion'),
    'single.decision': ('single', 'read', 1, 'one', ''),
    'single.receipts_newest': ('single', 'read', 0, 'many', 'reverse insertion'),
    'single.receipt': ('single', 'read', 1, 'one', ''),
    'single.reply_ids': ('single', 'read', 0, 'many', ''),
    'single.stops': ('single', 'read', 0, 'many', ''),
    'single.grants': ('single', 'read', 0, 'many', ''),
    'single.grant': ('single', 'read', 1, 'one', ''),
    'single.update_receipt': ('single', 'write', 2, 'count', ''),
    'single.grants_by_id': ('single', 'read', 0, 'many', ''),
    'single.update_grant': ('single', 'write', 2, 'count', ''),
    'coordination.add_event': ('coordination', 'write', 4, 'count', ''),
    'coordination.role': ('coordination', 'read', 1, 'one', ''),
    'coordination.requests': ('coordination', 'read', 0, 'many', 'insertion'),
    'coordination.save_request': ('coordination', 'write', 2, 'count', 'replace existing'),
    'coordination.topic': ('coordination', 'read', 1, 'one', ''),
    'coordination.save_topic': ('coordination', 'write', 2, 'count', 'replace existing'),
    'coordination.config': ('coordination', 'read', 0, 'one', ''),
    'coordination.add_config': ('coordination', 'write', 2, 'count', ''),
    'coordination.roles': ('coordination', 'read', 0, 'many', ''),
    'coordination.save_role': ('coordination', 'write', 2, 'count', 'replace existing'),
    'coordination.request': ('coordination', 'read', 1, 'one', ''),
    'coordination.topics': ('coordination', 'read', 0, 'many', 'insertion'),
    'credentials.add_session': ('credentials', 'write', 2, 'count', ''),
    'credentials.session': ('credentials', 'read', 1, 'one', ''),
    'credentials.active_sessions': ('credentials', 'read', 0, 'many', ''),
    'credentials.revoke_session': ('credentials', 'write', 1, 'count', ''),
    'credentials.revoke_grant': ('credentials', 'write', 1, 'count', 'ignore existing'),
    'credentials.revoked': ('credentials', 'read', 1, 'one', ''),
    'credentials.call': ('credentials', 'read', 2, 'one', ''),
    'credentials.call_count': ('credentials', 'read', 1, 'scalar', ''),
    'credentials.occupied': ('credentials', 'read', 1, 'one', ''),
    'credentials.reserve': ('credentials', 'write', 7, 'count', ''),
    'credentials.mark_uncertain': ('credentials', 'write', 2, 'count', ''),
    'credentials.complete': ('credentials', 'write', 3, 'count', ''),
    'credentials.state': ('credentials', 'read', 2, 'one', ''),
    'affairs.active_permissions': ('affairs', 'read', 0, 'many', 'reverse insertion'),
    'affairs.consume': ('affairs', 'write', 1, 'count', ''),
    'tasks.append_event': ('tasks', 'write', 9, 'sequence', ''),
    'tasks.grants': ('tasks', 'read', 0, 'many', ''),
    'tasks.input_admissions': ('tasks', 'read', 0, 'many', ''),
    'tasks.gap': ('tasks', 'read', 1, 'one', ''),
    'tasks.instances': ('tasks', 'read', 0, 'many', ''),
    'tasks.authorized_outputs': ('tasks', 'read', 0, 'many', ''),
    'tasks.record_data': ('tasks', 'read', 0, 'many', ''),
    'tasks.task_data': ('tasks', 'read', 0, 'many', ''),
    'tasks.project_identities': ('tasks', 'read', 0, 'many', ''),
    'tasks.p1_connections': ('tasks', 'read', 0, 'many', ''),
    'tasks.direction_samples': ('tasks', 'read', 0, 'many', ''),
    'tasks.task': ('tasks', 'read', 1, 'one', ''),
    'tasks.launches': ('tasks', 'read', 0, 'many', ''),
    'tasks.all_records': ('tasks', 'read', 0, 'many', ''),
    'tasks.launch': ('tasks', 'read', 1, 'one', ''),
    'tasks.task_events_after': ('tasks', 'read', 2, 'many', 'seq'),
    'tasks.native_write': ('tasks', 'read', 1, 'one', ''),
    'tasks.grants_newest': ('tasks', 'read', 0, 'many', 'reverse insertion'),
    'tasks.grant': ('tasks', 'read', 1, 'one', ''),
    'tasks.update_grant': ('tasks', 'write', 2, 'count', ''),
    'tasks.add_grant': ('tasks', 'write', 2, 'count', ''),
    'tasks.task_changes': ('tasks', 'read', 1, 'many', ''),
    'tasks.update_config': ('tasks', 'write', 1, 'count', ''),
    'tasks.records': ('tasks', 'read', 1, 'many', 'id'),
    'tasks.save_record': ('tasks', 'write', 3, 'count', 'replace'),
    'tasks.grants_by_id': ('tasks', 'read', 0, 'many', ''),
    'tasks.revision': ('tasks', 'read', 0, 'scalar', ''),
    'tasks.events': ('tasks', 'read', 0, 'many', 'seq'),
    'tasks.commands_newest': ('tasks', 'read', 0, 'many', 'seq DESC'),
    'tasks.actor_commands': ('tasks', 'read', 2, 'many', ''),
    'tasks.task_history': ('tasks', 'read', 1, 'many', 'seq DESC'),
    'tasks.ended_tasks': ('tasks', 'read', 0, 'many', 'seq'),
    'tasks.config': ('tasks', 'read', 0, 'one', ''),
    'tasks.tasks_by_id': ('tasks', 'read', 0, 'many', 'id'),
    'tasks.save_task': ('tasks', 'write', 2, 'count', 'replace'),
    'tasks.task_page': ('tasks', 'read', 3, 'many', 'seq'),
    'tasks.event_page': ('tasks', 'read', 2, 'many', 'seq'),
    'tasks.replay': ('tasks', 'read', 1, 'one', ''),
    'tasks.meta_count': ('tasks', 'read', 0, 'scalar', ''),
    'tasks.add_config': ('tasks', 'write', 2, 'count', ''),
    'tasks.update_result': ('tasks', 'write', 2, 'count', ''),
    'tasks.clear_pending': ('tasks', 'write', 1, 'count', ''),
    'tasks.tasks': ('tasks', 'read', 0, 'many', ''),
    'tasks.grants_ordered': ('tasks', 'read', 0, 'many', 'id'),
    'tasks.changes': ('tasks', 'read', 1, 'many', ''),
    'tasks.save_batch': ('tasks', 'write', 0, 'count', ''),
    'tasks.rollback_batch': ('tasks', 'write', 0, 'count', ''),
    'tasks.release_batch': ('tasks', 'write', 0, 'count', ''),
    'tasks.clear_recovery': ('tasks', 'write', 0, 'count', ''),
    'single.receipts': ('single', 'read', 0, 'many', ''),
    'single.add_receipt': ('single', 'write', 2, 'count', ''),
    'single.stop': ('single', 'read', 1, 'one', ''),
    'single.save_stop': ('single', 'write', 2, 'count', 'replace'),
    'single.stops_by_id': ('single', 'read', 0, 'many', ''),
    'single.update_stop': ('single', 'write', 2, 'count', ''),
    'single.update_decision': ('single', 'write', 2, 'count', ''),
    'single.add_decision': ('single', 'write', 2, 'count', 'ignore'),
    'single.add_grant': ('single', 'write', 2, 'count', ''),
    'affairs.permission': ('affairs', 'read', 1, 'one', ''),
    'affairs.add_permission': ('affairs', 'write', 3, 'count', 'ignore'),
}

SQLITE_OPERATIONS = {
    'single.latest_receipt': 'SELECT data FROM receipts ORDER BY rowid DESC LIMIT 1',
    'single.decision': 'SELECT data FROM decisions WHERE id=?',
    'single.receipts_newest': 'SELECT data FROM receipts ORDER BY rowid DESC',
    'single.receipt': 'SELECT data FROM receipts WHERE id=?',
    'single.reply_ids': 'SELECT id FROM replies',
    'single.stops': 'SELECT data FROM stops',
    'single.grants': 'SELECT data FROM write_grants',
    'single.grant': 'SELECT data FROM write_grants WHERE id=?',
    'single.update_receipt': 'UPDATE receipts SET data=? WHERE id=?',
    'single.grants_by_id': 'SELECT id,data FROM write_grants',
    'single.update_grant': 'UPDATE write_grants SET data=? WHERE id=?',
    'coordination.add_event': 'INSERT INTO events(at,request_id,kind,body) VALUES(?,?,?,?)',
    'coordination.role': 'SELECT body FROM roles WHERE id=?',
    'coordination.requests': 'SELECT body FROM requests ORDER BY rowid',
    'coordination.save_request': 'INSERT OR REPLACE INTO requests VALUES(?,?)',
    'coordination.topic': 'SELECT body FROM topics WHERE id=?',
    'coordination.save_topic': 'INSERT OR REPLACE INTO topics VALUES(?,?)',
    'coordination.config': "SELECT value FROM meta WHERE key='config'",
    'coordination.add_config': 'INSERT INTO meta VALUES(?,?)',
    'coordination.roles': 'SELECT body FROM roles',
    'coordination.save_role': 'INSERT OR REPLACE INTO roles VALUES(?,?)',
    'coordination.request': 'SELECT body FROM requests WHERE id=?',
    'coordination.topics': 'SELECT body FROM topics ORDER BY rowid',
    'credentials.add_session': 'INSERT INTO sessions VALUES (?,?,1)',
    'credentials.session': 'SELECT * FROM sessions WHERE token=?',
    'credentials.active_sessions': 'SELECT token, body FROM sessions WHERE active=1',
    'credentials.revoke_session': 'UPDATE sessions SET active=0 WHERE token=?',
    'credentials.revoke_grant': 'INSERT OR IGNORE INTO revoked VALUES (?)',
    'credentials.revoked': 'SELECT 1 FROM revoked WHERE grant_id=?',
    'credentials.call': 'SELECT * FROM calls WHERE token=? AND id=?',
    'credentials.call_count': 'SELECT COUNT(*) FROM calls WHERE grant_id=?',
    'credentials.occupied': "SELECT 1 FROM calls WHERE lock_key=? AND state IN ('executing','uncertain')",
    'credentials.reserve': 'INSERT INTO calls VALUES (?,?,?,?,?,?,?)',
    'credentials.mark_uncertain': "UPDATE calls SET state='uncertain' WHERE token=? AND id=?",
    'credentials.complete': "UPDATE calls SET state='completed',response=? WHERE token=? AND id=?",
    'credentials.state': 'SELECT state FROM calls WHERE token=? AND id=?',
    'affairs.active_permissions': 'SELECT id,data FROM permissions WHERE remaining > 0 ORDER BY rowid DESC',
    'affairs.consume': 'UPDATE permissions SET remaining=remaining-1 WHERE id=?',
    'tasks.append_event': 'INSERT INTO events(event_id,command,task_id,actor,occurred_at,recorded_at,before_data,after_data,result) VALUES (?,?,?,?,?,?,?,?,?)',
    'tasks.grants': 'SELECT data FROM write_grants',
    'tasks.input_admissions': "SELECT data FROM pm_records WHERE kind='input_admission'",
    'tasks.gap': "SELECT data FROM pm_records WHERE kind='gap' AND id=?",
    'tasks.instances': "SELECT data FROM pm_records WHERE kind='instance'",
    'tasks.authorized_outputs': "SELECT id,data FROM pm_records WHERE kind='authorized_output'",
    'tasks.record_data': 'SELECT kind,data FROM pm_records',
    'tasks.task_data': 'SELECT data FROM tasks',
    'tasks.project_identities': "SELECT data FROM pm_records WHERE kind='project_identity'",
    'tasks.p1_connections': "SELECT data FROM pm_records WHERE kind='p1_connection'",
    'tasks.direction_samples': "SELECT data FROM pm_records WHERE kind='direction_sample'",
    'tasks.task': 'SELECT data FROM tasks WHERE id=?',
    'tasks.launches': "SELECT data FROM pm_records WHERE kind='launch'",
    'tasks.all_records': 'SELECT kind,id,data FROM pm_records',
    'tasks.launch': "SELECT data FROM pm_records WHERE kind='launch' AND id=?",
    'tasks.task_events_after': 'SELECT * FROM events WHERE seq > ? AND task_id = ? ORDER BY seq',
    'tasks.native_write': "SELECT 1 FROM pm_records WHERE kind='native_write' AND id=?",
    'tasks.grants_newest': 'SELECT data FROM write_grants ORDER BY rowid DESC',
    'tasks.grant': 'SELECT data FROM write_grants WHERE id=?',
    'tasks.update_grant': 'UPDATE write_grants SET data=? WHERE id=?',
    'tasks.add_grant': 'INSERT INTO write_grants VALUES(?,?)',
    'tasks.task_changes': 'SELECT before_data,after_data FROM events WHERE task_id=?',
    'tasks.update_config': "UPDATE meta SET value=? WHERE key='config'",
    'tasks.records': 'SELECT id,data FROM pm_records WHERE kind=? ORDER BY id',
    'tasks.save_record': 'INSERT OR REPLACE INTO pm_records VALUES(?,?,?)',
    'tasks.grants_by_id': 'SELECT id,data FROM write_grants',
    'tasks.revision': 'SELECT COALESCE(MAX(seq),0) FROM events',
    'tasks.events': 'SELECT * FROM events ORDER BY seq',
    'tasks.commands_newest': 'SELECT seq, command, recorded_at FROM events ORDER BY seq DESC',
    'tasks.actor_commands': 'SELECT command FROM events WHERE seq > ? AND actor=?',
    'tasks.task_history': 'SELECT command, after_data FROM events WHERE task_id=? AND after_data IS NOT NULL ORDER BY seq DESC',
    'tasks.ended_tasks': "SELECT task_id, after_data FROM events WHERE event_id LIKE '%:ended' ORDER BY seq",
    'tasks.config': "SELECT value FROM meta WHERE key='config'",
    'tasks.tasks_by_id': 'SELECT * FROM tasks ORDER BY id',
    'tasks.save_task': 'INSERT OR REPLACE INTO tasks VALUES (?,?)',
    'tasks.task_page': 'SELECT * FROM events WHERE seq > ? AND task_id = ? ORDER BY seq LIMIT ?',
    'tasks.event_page': 'SELECT * FROM events WHERE seq > ? ORDER BY seq LIMIT ?',
    'tasks.replay': 'SELECT command,result FROM events WHERE event_id=?',
    'tasks.meta_count': 'SELECT COUNT(*) FROM meta',
    'tasks.add_config': 'INSERT INTO meta VALUES (?,?)',
    'tasks.update_result': 'UPDATE events SET result=? WHERE seq=?',
    'tasks.clear_pending': "DELETE FROM pm_records WHERE kind='pm_pending_files' AND id=?",
    'tasks.tasks': 'SELECT id, data FROM tasks',
    'tasks.grants_ordered': 'SELECT data FROM write_grants ORDER BY id',
    'tasks.changes': 'SELECT actor, command, recorded_at FROM events WHERE seq > ?',
    'tasks.save_batch': 'SAVEPOINT pm_batch',
    'tasks.rollback_batch': 'ROLLBACK TO pm_batch',
    'tasks.release_batch': 'RELEASE pm_batch',
    'tasks.clear_recovery': "DELETE FROM pm_records WHERE kind='pm_recovery' AND id='project'",
    'single.receipts': 'SELECT data FROM receipts',
    'single.add_receipt': 'INSERT INTO receipts VALUES(?,?)',
    'single.stop': 'SELECT data FROM stops WHERE id=?',
    'single.save_stop': 'INSERT OR REPLACE INTO stops VALUES(?,?)',
    'single.stops_by_id': 'SELECT id,data FROM stops',
    'single.update_stop': 'UPDATE stops SET data=? WHERE id=?',
    'single.update_decision': 'UPDATE decisions SET data=? WHERE id=?',
    'single.add_decision': 'INSERT OR IGNORE INTO decisions VALUES (?,?)',
    'single.add_grant': 'INSERT INTO write_grants VALUES (?,?)',
    'affairs.permission': 'SELECT data FROM permissions WHERE id=?',
    'affairs.add_permission': 'INSERT OR IGNORE INTO permissions VALUES (?,?,?)',
}


# Importlib loads distinct copies of this module. Exceptions raised through
# one copy must be catchable by another, including on Python 3.9.
_shared = _sys.modules.setdefault('_matrix_ledger_sync', type(_sys)('_matrix_ledger_sync'))
LedgerError = vars(_shared).setdefault('LedgerError', type('LedgerError', (Exception,), {}))
LedgerConflict = vars(_shared).setdefault('LedgerConflict', type('LedgerConflict', (LedgerError,), {}))
LedgerBusy = vars(_shared).setdefault('LedgerBusy', type('LedgerBusy', (LedgerError,), {}))
LedgerUnavailable = vars(_shared).setdefault('LedgerUnavailable', type('LedgerUnavailable', (LedgerError,), {}))

LedgerError.operational = False
LedgerBusy.operational = True
_compat_errors = (LedgerError, sqlite3.Error)


@_contextmanager
def _translate():
    try:
        yield
    except LedgerError:
        raise
    except sqlite3.Error as exc:
        code = getattr(exc, 'sqlite_errorcode', 0) & 255
        msg = str(exc).strip().lower()
        if isinstance(exc, sqlite3.IntegrityError):
            category = LedgerConflict
        elif code in (11, 14, 26) or (not code and isinstance(exc, sqlite3.DatabaseError) and (
                msg.startswith(('malformed database schema', 'database disk image is malformed',
                                'file is not a database', 'unable to open database file')) or '停工待核' in msg)):
            category = LedgerUnavailable
        elif code in (5, 6, 10) or (not code and (
                msg in ('database is locked', 'database is busy', 'disk i/o error') or
                msg.startswith(('database table is locked', 'database schema is locked')))):
            category = LedgerBusy
        else:
            category = LedgerError
        cls = _converted(category, type(exc))
        error = cls(*exc.args)
        error.operational = isinstance(exc, sqlite3.OperationalError)
        for attr in ('sqlite_errorcode', 'sqlite_errorname'):
            if hasattr(exc, attr):
                setattr(error, attr, getattr(exc, attr))
        raise error from exc


@_lru_cache(None)
def _converted(category, original):
    return type('_Sqlite' + category.__name__ + original.__name__, (category, original), {})


class LedgerSession:
    """A borrowed transaction. Only the opening context owns the connection."""

    def __init__(self, db, kind=None):
        self._db, self._kind = db, kind

    def in_transaction(self):
        with _translate():
            return self._db.in_transaction

    def begin(self, immediate=True):
        with _translate():
            self._db.execute('BEGIN IMMEDIATE' if immediate else 'BEGIN')

    def commit(self):
        with _translate():
            self._db.commit()

    def rollback(self):
        with _translate():
            self._db.rollback()

    def _sql(self, op, result):
        if op not in OPERATIONS:
            raise ValueError(f'unknown ledger operation: {op}')
        kind, _, _, shape, _ = OPERATIONS[op]
        if self._kind not in (None, kind) or shape != result:
            raise ValueError(f'invalid ledger operation: {op}')
        return SQLITE_OPERATIONS[op]

    def fetch_one(self, op, *params):
        with _translate():
            return self._db.execute(self._sql(op, 'one'), params).fetchone()

    def fetch_all(self, op, *params):
        with _translate():
            return self._db.execute(self._sql(op, 'many'), params).fetchall()

    def scalar(self, op, *params):
        with _translate():
            row = self._db.execute(self._sql(op, 'scalar'), params).fetchone()
            return row[0] if row else None

    def apply(self, op, *params):
        with _translate():
            return self._db.execute(self._sql(op, 'count'), params).rowcount

    def apply_many(self, op, rows):
        with _translate():
            return self._db.executemany(self._sql(op, 'count'), rows).rowcount

    def append_event(self, op, *params):
        with _translate():
            return self._db.execute(self._sql(op, 'sequence'), params).lastrowid

    def has_table(self, name):
        with _translate():
            return SqliteStore.has_table(self._db, name)

    def ledger_path(self):
        with _translate():
            return SqliteStore.ledger_path(self._db)

    def consume(self, table, key, value):
        if table != 'replies' or self._kind not in (None, 'single'):
            raise ValueError('invalid consumption table')
        with _translate():
            return SqliteStore.consume(self._db, table, key, value)

    def _schema(self, rows):
        with _translate():
            return rows(self._db)

    def _dump(self):
        with _translate():
            return '\n'.join(self._db.iterdump())


def bind(db):
    if not isinstance(db, sqlite3.Connection):
        raise TypeError('ledger connection required')
    return LedgerSession(db)


def as_session(x):
    return bind(x) if isinstance(x, sqlite3.Connection) else x


class SqliteStore:
    contract = CONTRACT
    capabilities = frozenset(CAPABILITIES)

    def __init__(self, root, name, schema, connect):
        self.root, self.path, self.schema, self.connect = root, name if root is None else root / name, schema, connect

    _operations = SQLITE_OPERATIONS

    @_contextmanager
    def _migration(self):
        """Existing database only. The upgrade adapter verifies both states under this lock."""
        if self._kind not in ('tasks', 'coordination', 'credentials'):
            raise ValueError('unsupported migration')
        path = self.path
        if path.resolve() != path or path.stat().st_nlink != 1 or not path.is_file():
            raise ValueError('unsafe ledger')
        for suffix in ('-wal', '-shm', '-journal'):
            side = _Path(str(path) + suffix)
            if side.is_symlink() or (side.exists() and (not side.is_file() or side.stat().st_nlink != 1)):
                raise ValueError('unsafe ledger sidecar')
        with _closing(sqlite3.connect(path.as_uri() + '?mode=rw', uri=True, timeout=0)) as db, db:
            db.execute('PRAGMA trusted_schema=OFF')
            db.execute('BEGIN IMMEDIATE')
            yield db

    @_contextmanager
    def session(self, *, readonly=False, immediate=False, **options):
        named = options.pop('named', False)
        with _translate():
            db = self.reader(**options) if readonly else self.writer(**options)
            with _closing(db), db:
                if named:
                    db.row_factory = sqlite3.Row
                session = LedgerSession(db, getattr(self, '_kind', None))
                if immediate:
                    session.begin()
                yield session

    def exists(self):
        return self.path.is_file()

    def present(self, strict=True):
        return self.exists() if strict else self.path.exists()

    def writer(self, *, existing=False, **options):
        """The only writable handle: the guard's trusted connection, which checks structure and triggers."""
        if self.connect is None:
            raise RuntimeError('trusted ledger writer required')
        named = options.pop('named', False)
        db = self.connect(self.root, self.path, self.schema, existing=existing, **options)
        if named:
            db.row_factory = sqlite3.Row
        return db

    def reader(self, **options):
        return sqlite3.connect(self.path.as_uri() + '?mode=ro', uri=True, **options)

    @staticmethod
    def has_table(db, name):
        return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None

    @staticmethod
    def ledger_path(db):
        return next((_Path(row[2]) for row in db.execute('PRAGMA database_list')
                     if row[1] == 'main' and row[2]), None)

    @staticmethod
    def consume(db, table, key, value):
        """Record key once inside the caller's transaction; False when it was already used."""
        return db.execute(f'INSERT OR IGNORE INTO "{table}" VALUES (?,?)', (key, value)).rowcount == 1


def single(root, connect):
    return open_store(root, 'single', connect)


def affairs(root, connect):
    return open_store(root, 'affairs', connect)


def missing(store, needed=CAPABILITIES):
    if getattr(store, 'contract', None) != CONTRACT:
        return list(needed)
    return [name for name in needed if name not in getattr(store, 'capabilities', ())]


IMPLEMENTATIONS = {'sqlite': SqliteStore}
DEFAULT = 'sqlite'


def open_store(root, kind, connect=None, *, path=None, schema=None, implementation=None):
    name = DEFAULT if implementation is None else implementation
    if name not in IMPLEMENTATIONS:
        raise ValueError(f'unknown ledger implementation: {name}')
    cls = IMPLEMENTATIONS[name]
    gaps = missing(cls)
    if gaps:
        raise ValueError('missing ledger capabilities: ' + ', '.join(gaps))
    absent = OPERATIONS.keys() - getattr(cls, '_operations', {}).keys()
    if absent:
        raise ValueError('missing ledger operations: ' + ', '.join(sorted(absent)))
    if kind not in KINDS:
        raise ValueError(f'unknown ledger kind: {kind}')
    relative, default_schema = KINDS[kind]
    store = cls(root, relative if path is None else path, default_schema if schema is None else schema, connect)
    if path is not None:
        store.path = path
    store._kind = kind
    return store
