"""Ledger seam ledger-store/1. In this release only the write chain opens its ledgers through a store.

A store backs one protected ledger. It must offer every capability the write chain
relies on; a store lacking one grants nothing. Another backend ships with evidence of
equal transactions, tamper detection and migration before it replaces SQLite.
"""
import sqlite3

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


class SqliteStore:
    contract = CONTRACT
    capabilities = frozenset(CAPABILITIES)

    def __init__(self, root, name, schema, connect):
        self.root, self.path, self.schema, self.connect = root, root / name, schema, connect

    def exists(self):
        return self.path.is_file()

    def writer(self, *, existing=False):
        """The only writable handle: the guard's trusted connection, which checks structure and triggers."""
        return self.connect(self.root, self.path, self.schema, existing=existing)

    def reader(self):
        return sqlite3.connect(self.path.as_uri() + '?mode=ro', uri=True)

    @staticmethod
    def consume(db, table, key, value):
        """Record key once inside the caller's transaction; False when it was already used."""
        return db.execute(f'INSERT OR IGNORE INTO "{table}" VALUES (?,?)', (key, value)).rowcount == 1


def single(root, connect):
    return SqliteStore(root, SINGLE, SINGLE_SCHEMA, connect)


def affairs(root, connect):
    return SqliteStore(root, AFFAIRS, AFFAIRS_SCHEMA, connect)


def missing(store, needed=CAPABILITIES):
    if getattr(store, 'contract', None) != CONTRACT:
        return list(needed)
    return [name for name in needed if name not in store.capabilities]
