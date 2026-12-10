"""Small explicit SQL dialect boundary. No credentials or row data in errors.

SQLite remains the default. PostgreSQL is authoritative when configured: no
periodic SQLite upload, silent fallback, connection pool or automatic reconnect.
"""
import os
from pathlib import Path
import re
import sqlite3
import sys
import uuid
from contextlib import nullcontext

ORDERED_TABLES = frozenset(('pings', 'weixin_inbox', 'weixin_outbox', 'weixin_attachments'))
WORKER_LOCK = 0x444F54535758


class StorageError(Exception):
    pass


class Row:
    def __init__(self, names, values):
        self.names, self.values = names, values

    def keys(self):
        return self.names

    def __getitem__(self, key):
        return self.values[key if isinstance(key, int) else self.names.index(key)]

    def __iter__(self):
        return iter(self.values)

    def __len__(self):
        return len(self.values)


def row_factory(cursor):
    names = [column.name for column in cursor.description] if cursor.description else []
    return lambda values: Row(names, values)


def parameters(sql):
    """Convert qmark parameters outside SQL strings; preserve literal percent."""
    out, quoted, i = [], False, 0
    while i < len(sql):
        char = sql[i]
        if char == "'":
            if quoted and i + 1 < len(sql) and sql[i + 1] == "'":
                out.append("''"); i += 2; continue
            quoted = not quoted
        out.append('%s' if char == '?' and not quoted else '%%' if char == '%' else char)
        i += 1
    return ''.join(out)


class Postgres:
    remote = True

    def __init__(self, url, exclusive=False, readonly=False):
        import psycopg
        from psycopg.conninfo import conninfo_to_dict
        self.failed, self.transactions = False, []
        self.connection = None
        self.session_nonce = uuid.uuid4().hex
        self.exclusive = exclusive
        try:
            options = conninfo_to_dict(url)
            host = options.get('host', '')
            # Unencrypted connections are permitted only to local test servers.
            if host not in ('127.0.0.1', '::1', 'localhost'):
                if options.get('sslmode', 'verify-full') != 'verify-full':
                    raise StorageError('database_tls_verification_required')
                options.update(sslmode='verify-full', sslrootcert=options.get('sslrootcert', 'system'))
            options.update(connect_timeout=10, application_name='dots-wechat-bridge', client_encoding='UTF8')
            self.connection = psycopg.connect(**options, autocommit=True, row_factory=row_factory)
            # SQL configuration works through PgBouncer without unsupported
            # startup "options". Persistent session affinity is still required.
            with self.connection.transaction():
                self.connection.execute("SELECT set_config('statement_timeout','15000',false), "
                    "set_config('lock_timeout','5000',false), "
                    "set_config('idle_in_transaction_session_timeout','30000',false), "
                    "set_config('dots_bridge.session_nonce',%s,false)", (self.session_nonce,))
                self.backend_pid = self.connection.execute('SELECT pg_backend_pid()').fetchone()[0]
                if exclusive:
                    # Advisory locks are reentrant on one backend. Reject an
                    # inherited lock instead of mistaking a pooled backend for
                    # a second exclusive client session.
                    if self._owns_worker_lock():
                        raise StorageError('database_session_pooling_required')
                    if not self.connection.execute('SELECT pg_try_advisory_lock(%s)', (WORKER_LOCK,)).fetchone()[0]:
                        raise StorageError('database_worker_already_running')
                if readonly:
                    self.connection.execute('SET default_transaction_read_only=on')
            if not readonly:
                self.execute('''CREATE TABLE IF NOT EXISTS bridge_blobs (
                identity TEXT NOT NULL, offset_bytes INTEGER NOT NULL,
                content BYTEA NOT NULL CHECK (octet_length(content) BETWEEN 1 AND 65536),
                PRIMARY KEY(identity, offset_bytes))''')
        except BaseException as exc:
            if self.connection:
                self.connection.close()
            if isinstance(exc, (StorageError, KeyboardInterrupt, SystemExit)):
                raise
            raise StorageError('database_connection_failed') from None

    def execute(self, sql, args=()):
        import psycopg
        if self.failed:
            raise StorageError('database_session_lost')
        if sql.lstrip().startswith('ALTER TABLE '):
            sql = re.sub(r'\bREAL\b', 'DOUBLE PRECISION', sql)
        try:
            if self.transactions:
                return self.connection.execute(parameters(sql), args, prepare=False)
            # Guard and statement share one transaction/backend, including
            # reads that would otherwise be separate autocommit transactions.
            with self.connection.transaction():
                self._check_session()
                return self.connection.execute(parameters(sql), args, prepare=False)
        except (psycopg.OperationalError, psycopg.InterfaceError):
            self.failed = True
            raise StorageError('database_session_lost') from None

    def _owns_worker_lock(self):
        return self.connection.execute('''SELECT EXISTS(SELECT 1 FROM pg_locks
            WHERE locktype='advisory' AND pid=pg_backend_pid() AND granted
            AND classid=%s::oid AND objid=%s::oid AND objsubid=1)''',
            (WORKER_LOCK >> 32, WORKER_LOCK & 0xffffffff)).fetchone()[0]

    def _check_session(self):
        # Same checks in a single server round trip. Never cache a successful
        # lock or session check across transactions.
        sql = "SELECT pg_backend_pid(), current_setting('dots_bridge.session_nonce',true)"
        if self.exclusive:
            sql += """, EXISTS(SELECT 1 FROM pg_locks WHERE locktype='advisory'
                AND pid=pg_backend_pid() AND granted AND classid=%s::oid
                AND objid=%s::oid AND objsubid=1)"""
            row = self.connection.execute(sql, (WORKER_LOCK >> 32, WORKER_LOCK & 0xffffffff)).fetchone()
        else:
            row = self.connection.execute(sql).fetchone()
        if row[0] != self.backend_pid or row[1] != self.session_nonce or (self.exclusive and not row[2]):
            self.failed = True
            raise StorageError('database_session_affinity_lost')

    def read_scope(self):
        # Caller holds the shared RLock. Reads of one RPC share the guard and
        # transaction; when already inside a write transaction, don't nest.
        return nullcontext() if self.transactions else self

    def executescript(self, sql):
        for statement in sql.split(';'):
            statement = statement.strip()
            if not statement or statement.startswith('PRAGMA '):
                continue
            statement = re.sub(r'\bREAL\b', 'DOUBLE PRECISION', statement)
            match = re.match(r'CREATE TABLE IF NOT EXISTS (\w+)\s*\(', statement)
            if match and match[1] in ORDERED_TABLES:
                statement = statement[:match.end()] + 'rowid BIGINT GENERATED BY DEFAULT AS IDENTITY UNIQUE, ' + statement[match.end():]
            self.execute(statement)

    def columns(self, table):
        return [row[0] for row in self.execute('''SELECT column_name FROM information_schema.columns
            WHERE table_schema=current_schema() AND table_name=? ORDER BY ordinal_position''', (table,))]

    def table_exists(self, table):
        return bool(self.execute('SELECT to_regclass(?)', (table,)).fetchone()[0])

    def __enter__(self):
        import psycopg
        try:
            if self.failed:
                raise StorageError('database_session_lost')
            tx = self.connection.transaction()
            tx.__enter__()
            try:
                self._check_session()
            except BaseException:
                tx.__exit__(*sys.exc_info())
                raise
            self.transactions.append(tx)
            return self
        except (psycopg.OperationalError, psycopg.InterfaceError):
            self.failed = True
            raise StorageError('database_session_lost') from None

    def __exit__(self, *args):
        import psycopg
        try:
            return self.transactions.pop().__exit__(*args)
        except (psycopg.OperationalError, psycopg.InterfaceError):
            self.failed = True
            raise StorageError('database_commit_unknown') from None

    def commit(self):
        # DDL is autocommitted; application writes use explicit contexts.
        if self.transactions:
            raise StorageError('explicit_commit_inside_transaction')

    def close(self):
        self.connection.close()

    def put_blob(self, identity, offset, content):
        self.execute('''INSERT INTO bridge_blobs VALUES(?,?,?)
            ON CONFLICT(identity,offset_bytes) DO UPDATE SET content=excluded.content''',
                     (identity, offset, content))

    def save_file(self, path):
        self.delete_file(path)
        with open(path, 'rb') as source:
            offset = 0
            while block := source.read(65536):
                self.put_blob(Path(path).name, offset, block)
                offset += len(block)

    def delete_file(self, path):
        self.execute('DELETE FROM bridge_blobs WHERE identity=?', (Path(path).name,))

    def restore_file(self, path, size, sha256=None):
        import hashlib
        digest, offset = hashlib.sha256(), 0
        path = Path(path)
        temp = path.with_suffix('.restore')
        try:
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, 'wb') as target:
                # One bounded bytea row per query; never fetch an entire file.
                while offset < size:
                    row = self.execute('SELECT content FROM bridge_blobs WHERE identity=? AND offset_bytes=?', (path.name, offset)).fetchone()
                    if not row or not 0 < len(row[0]) <= min(65536, size - offset):
                        raise StorageError('durable_media_incomplete')
                    target.write(row[0]); digest.update(row[0]); offset += len(row[0])
                target.flush(); os.fsync(target.fileno())
            if sha256 and digest.hexdigest() != sha256:
                raise StorageError('durable_media_hash_mismatch')
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


class SQLite(sqlite3.Connection):
    remote = False
    failed = False

    def read_scope(self):
        # SQLite's nested connection contexts can prematurely commit a write.
        # The shared RLock already serializes these reads.
        return nullcontext()

    def columns(self, table):
        if not re.fullmatch(r'[a-z_]+', table):
            raise StorageError('invalid_table')
        return [r['name'] for r in self.execute('PRAGMA table_info(' + table + ')')]

    def table_exists(self, table):
        return bool(self.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone())

    def save_file(self, path):
        pass

    def delete_file(self, path):
        pass


def connect(directory, url=None, exclusive=False):
    url = url or os.environ.get('BRIDGE_DATABASE_URL')
    if url:
        return Postgres(url, exclusive=exclusive)
    db = sqlite3.connect(Path(directory) / 'probe.sqlite', check_same_thread=False, factory=SQLite)
    db.row_factory = sqlite3.Row
    os.chmod(Path(directory) / 'probe.sqlite', 0o600)
    return db
