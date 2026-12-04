#!/usr/bin/env python3
"""Small, private, one-time state seed for a phone-only migration.

The output is a SECRET, not a shareable artifact. Copy it directly into the
Hostless secret BRIDGE_STATE_SEED; never into chat, Git, a URL or a build arg.
Large states fail closed and require a separately approved private transfer.
"""
import argparse
import base64
import hashlib
import importlib.util
import io
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from probe.probe import acquire_worker_lock
from probe.storage import Postgres, StorageError

MAX_ENCODED = 65536
MEMBER = re.compile(r'probe\.sqlite|attachments/att_[a-f0-9]{32}|outgoing/up_[a-f0-9]{32}')


def export_seed(directory, output):
    directory, output = Path(directory).resolve(), Path(output)
    guard = acquire_worker_lock(directory)
    try:
        with tempfile.TemporaryDirectory() as scratch:
            snapshot = Path(scratch) / 'probe.sqlite'
            with sqlite3.connect('file:' + str(directory/'probe.sqlite') + '?mode=ro', uri=True) as source, sqlite3.connect(snapshot) as target:
                source.backup(target)
            if snapshot.stat().st_size > 20*1024*1024:
                raise StorageError('state_too_large_for_secret_seed')
            data = io.BytesIO()
            with zipfile.ZipFile(data, 'w', zipfile.ZIP_DEFLATED) as archive:
                archive.write(snapshot, 'probe.sqlite')
                for folder, pattern in (('attachments', 'att_*'), ('outgoing', 'up_*')):
                    for file in (directory/folder).glob(pattern):
                        name = folder + '/' + file.name
                        if MEMBER.fullmatch(name) and file.is_file() and not file.is_symlink():
                            if file.stat().st_size > 20*1024*1024:
                                raise StorageError('state_too_large_for_secret_seed')
                            archive.write(file, name)
                            if data.tell() > MAX_ENCODED*3//4:
                                raise StorageError('state_too_large_for_secret_seed')
            encoded = base64.b64encode(data.getvalue())
            if len(encoded) > MAX_ENCODED:
                raise StorageError('state_too_large_for_secret_seed')
            output.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            with os.fdopen(os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), 'wb') as target:
                target.write(encoded)
            return len(encoded)
    finally:
        guard.close()


def import_seed(encoded, url):
    if not isinstance(encoded, str) or len(encoded) > MAX_ENCODED:
        raise StorageError('invalid_state_seed')
    data = base64.b64decode(encoded, validate=True)
    fingerprint = hashlib.sha256(data).hexdigest()
    # One startup process, no daemon running yet. Import holds the same database
    # worker lock and records its receipt in the exact data transaction.
    spec = importlib.util.spec_from_file_location('state_transfer', ROOT/'scripts/transfer-state.py')
    transfer = importlib.util.module_from_spec(spec); spec.loader.exec_module(transfer)
    with tempfile.TemporaryDirectory(prefix='dots-seed-') as scratch:
        directory = Path(scratch)
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            infos = archive.infolist()
            if (not infos or len(infos) > 1024 or len({i.filename for i in infos}) != len(infos)
                    or sum(i.file_size for i in infos) > 64*1024*1024
                    or any(not MEMBER.fullmatch(i.filename) or i.file_size > 20*1024*1024 for i in infos)):
                raise StorageError('invalid_seed_archive')
            for info in infos:
                path = directory/info.filename
                path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
                with archive.open(info) as source, os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as target:
                    import shutil
                    shutil.copyfileobj(source, target, length=65536)
        return transfer.import_state(directory, url, seed_fingerprint=fingerprint)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state-dir', required=True)
    parser.add_argument('--output', required=True)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        size = export_seed(args.state_dir, args.output)
        print(f'Private seed file created ({size} bytes). Copy directly into Hostless BRIDGE_STATE_SEED. Never share its contents.')
    except Exception:
        sys.exit('state_seed_export_failed; stop the old worker and check private paths/size; existing files preserved')
