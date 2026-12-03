#!/usr/bin/env python3
"""Operator-run, offline import/export. Credentials only from a private env var.

Stop both daemons first. Never overwrite a nonempty target. Copy all rows and
valid media in one transaction; preserve stable IDs, timestamps and cursors.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from probe.probe import Probe, acquire_worker_lock
from probe.storage import Postgres, ORDERED_TABLES, StorageError

TABLES = ('subscriptions', 'pings', 'weixin_accounts', 'weixin_peers', 'weixin_inbox',
          'weixin_outbox', 'weixin_attachments', 'weixin_uploads')


def copy_rows(source, target):
    counts = {}
    for table in TABLES:
        if target.execute('SELECT count(*) FROM ' + table).fetchone()[0]:
            raise StorageError('destination_not_empty')
    for table in TABLES:
        columns = [c for c in target.columns(table) if c != 'rowid' and c in source.columns(table)]
        if table in ORDERED_TABLES:
            columns.insert(0, 'rowid')
        names = ','.join(columns)
        count = 0
        for row in source.execute('SELECT ' + names + ' FROM ' + table + (' ORDER BY rowid' if table in ORDERED_TABLES else '')):
            target.execute('INSERT INTO ' + table + '(' + names + ') VALUES(' + ','.join('?' for _ in columns) + ')', tuple(row))
            count += 1
        counts[table] = count
        if target.remote and table in ORDERED_TABLES:
            # Explicit imported rowids must advance the identity sequence.
            target.execute("SELECT setval(pg_get_serial_sequence(?, 'rowid'), COALESCE((SELECT max(rowid) FROM " + table + '),1), ?)', (table, bool(count)))
    return counts


def import_state(directory, url, seed_fingerprint=None):
    directory = Path(directory).resolve()
    if not (directory / 'probe.sqlite').is_file():
        raise StorageError('source_state_missing')
    guard = acquire_worker_lock(directory)
    source = sqlite3.connect('file:' + str(directory / 'probe.sqlite') + '?mode=ro', uri=True)
    source.row_factory = sqlite3.Row
    # Use adapter methods on a private consistent snapshot, never migrate the source.
    with tempfile.TemporaryDirectory(prefix='dots-import-') as scratch:
        from probe.storage import SQLite
        snapshot = sqlite3.connect(str(Path(scratch) / 'snapshot.sqlite'), factory=SQLite)
        snapshot.row_factory = sqlite3.Row
        source.backup(snapshot)
        source.close()
        target = Probe(Path(scratch) / 'target', database_url=url, exclusive=True)
        try:
            with target.db:
                if seed_fingerprint:
                    target.db.execute('CREATE TABLE IF NOT EXISTS bridge_seed_receipts(fingerprint TEXT PRIMARY KEY)')
                    if target.db.execute('SELECT 1 FROM bridge_seed_receipts WHERE fingerprint=?', (seed_fingerprint,)).fetchone():
                        return {'seed_already_imported': True}
                counts = copy_rows(snapshot, target.db)
                for table, folder in (('weixin_attachments', 'attachments'), ('weixin_uploads', 'outgoing')):
                    for row in snapshot.execute('SELECT * FROM ' + table):
                        if (table == 'weixin_attachments' and row['status'] != 'cached') or (table == 'weixin_uploads' and row['status'] not in ('uploading', 'ready', 'committed')):
                            continue
                        if row['expires_at'] <= target.clock():
                            continue
                        path = directory / folder / row['id']
                        # IDs are validated before touching any path.
                        (target.media if folder == 'attachments' else target.outbound).path(row['id'])
                        expected = row['size'] if folder == 'attachments' else row['received']
                        digest = hashlib.sha256()
                        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as file:
                            size = 0
                            while block := file.read(65536):
                                target.db.put_blob(path.name, size, block)
                                digest.update(block); size += len(block)
                                if size > 20 * 1024 * 1024:
                                    raise StorageError('migration_media_too_large')
                        if size != expected or (row['status'] != 'uploading' and digest.hexdigest() != row['sha256']):
                            raise StorageError('migration_media_integrity_error')
                if seed_fingerprint:
                    target.db.execute('INSERT INTO bridge_seed_receipts VALUES(?)', (seed_fingerprint,))
            return counts
        finally:
            target.close(); snapshot.close(); guard.close()


def export_state(directory, url):
    directory = Path(directory).resolve()
    if directory.exists():
        raise StorageError('export_destination_must_not_exist')
    source = Postgres(url, exclusive=True)
    from psycopg import IsolationLevel
    source.connection.isolation_level = IsolationLevel.REPEATABLE_READ
    # Stage on the destination filesystem; rename only a complete export.
    directory.parent.mkdir(parents=True, exist_ok=True)
    scratch = Path(tempfile.mkdtemp(prefix='.dots-export-', dir=directory.parent))
    try:
        old = os.environ.pop('BRIDGE_DATABASE_URL', None)
        try:
            target = Probe(scratch)
        finally:
            if old is not None:
                os.environ['BRIDGE_DATABASE_URL'] = old
        try:
            with source, target.db:
                counts = copy_rows(source, target.db)
                for table, store in (('weixin_attachments', target.media), ('weixin_uploads', target.outbound)):
                    for row in source.execute('SELECT * FROM ' + table):
                        if (table == 'weixin_attachments' and row['status'] != 'cached') or (table == 'weixin_uploads' and row['status'] not in ('uploading', 'ready', 'committed')) or row['expires_at'] <= target.clock():
                            continue
                        source.restore_file(store.path(row['id']), row['size'] if table == 'weixin_attachments' else row['received'], row['sha256'] if row['status'] != 'uploading' else None)
            target.db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        finally:
            target.close()
        os.rename(scratch, directory)
        return counts
    finally:
        source.close()
        if scratch.exists():
            shutil.rmtree(scratch)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('direction', choices=('import', 'export'))
    parser.add_argument('--state-dir', required=True)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        url = os.environ['BRIDGE_DATABASE_URL']
        result = (import_state if args.direction == 'import' else export_state)(args.state_dir, url)
        print(json.dumps({'status': 'complete', 'counts': result}))
    except Exception:
        sys.exit('state_transfer_failed; source preserved; inspect settings privately')
