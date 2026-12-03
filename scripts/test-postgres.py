#!/usr/bin/env python3
"""Destructive only to randomly named schemas in a LOOPBACK test database.

Never set TEST_DATABASE_URL to a real account database. No Weixin network calls.
"""
import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import socket
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'probe_tests')]
import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from probe.probe import Probe
from probe.storage import Postgres, StorageError
from test_weixin import WeixinTests

URL = os.environ['TEST_DATABASE_URL']
if conninfo_to_dict(URL).get('host') not in ('localhost', '127.0.0.1', '::1'):
    sys.exit('Loopback test database required; refusing a remote destination')


def setup_database(case):
    schema = 'test_' + uuid.uuid4().hex
    with psycopg.connect(URL, autocommit=True) as admin:
        admin.execute('CREATE SCHEMA ' + schema)
    def drop():
        with psycopg.connect(URL, autocommit=True) as admin:
            admin.execute('DROP SCHEMA ' + schema + ' CASCADE')
    case.addCleanup(drop)
    case.url = make_conninfo(URL, options='-c search_path=' + schema)
    case.addCleanup(patch.stopall)
    patch.dict(os.environ, {'BRIDGE_DATABASE_URL': case.url}).start()


class Durability(WeixinTests):
    """Reuse original text fixtures; add failure/crash/disk-loss scenarios."""
    def setUp(self):
        setup_database(self)
        super().setUp()

    def test_empty_scratch_recovers_subscription_cursor_reply_and_media(self):
        self.subscribe('weixin.message')
        self.ingest(self.message())
        mid = self.inbound_id()
        self.probe.weixin.queue_reply(mid, 'fixture reply')
        raw = b'a' * 65536 + b'end'
        uid = self.probe.outbound.begin('synthetic-upload', 'sample.txt', 'file', len(raw), hashlib.sha256(raw).hexdigest())['upload_id']
        for offset in (0, 65536):
            part = raw[offset:offset+65536]
            self.probe.outbound.chunk(uid, offset, base64.b64encode(part).decode(), hashlib.sha256(part).hexdigest())
        self.probe.outbound.finalize(uid)
        self.probe.close()
        shutil.rmtree(self.directory.name)
        self.probe = self.open_probe()
        self.assertEqual(self.probe.status()['active_subscriptions'], 1)
        self.assertEqual(self.probe.weixin.account()['cursor'], 'fixture-cursor')
        self.assertEqual(self.probe.outbound.path(uid).read_bytes(), raw)
        self.probe.weixin.queue_reply(mid, 'fixture reply')
        self.assertEqual(self.probe.db.execute('SELECT count(*) FROM weixin_outbox').fetchone()[0], 1)

    def test_partial_upload_survives_disk_loss_and_resume(self):
        raw = b'abcdef'
        uid = self.probe.outbound.begin('partial', 'sample.txt', 'file', 6, hashlib.sha256(raw).hexdigest())['upload_id']
        self.probe.outbound.chunk(uid, 0, 'YWJj', hashlib.sha256(b'abc').hexdigest())
        self.probe.close(); shutil.rmtree(self.directory.name); self.probe = self.open_probe()
        self.assertEqual(self.probe.outbound.path(uid).read_bytes(), b'abc')
        self.assertTrue(self.probe.outbound.chunk(uid, 0, 'YWJj', hashlib.sha256(b'abc').hexdigest())['duplicate'])
        self.probe.outbound.chunk(uid, 3, 'ZGVm', hashlib.sha256(b'def').hexdigest())
        self.assertEqual(self.probe.outbound.finalize(uid)['status'], 'ready')

    def test_private_seed_import_is_once_and_preserves_newer_state(self):
        spec = importlib.util.spec_from_file_location('state_seed', ROOT/'scripts/state-seed.py')
        seed = importlib.util.module_from_spec(spec); spec.loader.exec_module(seed)
        self.probe.close()
        with psycopg.connect(self.url, autocommit=True) as admin:
            for table in ('subscriptions','pings','weixin_accounts','weixin_peers','weixin_inbox','weixin_outbox','weixin_attachments','weixin_uploads','bridge_blobs'):
                admin.execute('TRUNCATE ' + table)
        with tempfile.TemporaryDirectory() as temp:
            with patch.dict(os.environ, {'BRIDGE_DATABASE_URL': ''}):
                local = Probe(Path(temp)/'source')
            local.weixin.bind_confirmed({'status':'confirmed','ilink_bot_id': 'fixture-bot', 'ilink_user_id':'fixture-owner','bot_token':'fixture-token'})
            local.close()
            output = Path(temp)/'private-seed.txt'
            seed.export_seed(Path(temp)/'source', output)
            payload = output.read_text()
            self.assertEqual(seed.import_seed(payload, self.url)['weixin_accounts'], 1)
            self.probe = self.open_probe()
            with self.probe.lock, self.probe.db:
                self.probe.db.execute("UPDATE weixin_accounts SET cursor='newer-state'")
            self.probe.close()
            self.assertTrue(seed.import_seed(payload, self.url)['seed_already_imported'])
            self.probe = self.open_probe()
            self.assertEqual(self.probe.weixin.account()['cursor'], 'newer-state')

    def test_blob_and_progress_rollback_together(self):
        uid = self.probe.outbound.begin('partial', 'sample.txt', 'file', 3, hashlib.sha256(b'abc').hexdigest())['upload_id']
        original = self.probe.db.put_blob
        def fail(*args):
            original(*args)
            raise RuntimeError('synthetic_failure')
        with patch.object(self.probe.db, 'put_blob', side_effect=fail), self.assertRaises(RuntimeError):
            self.probe.outbound.chunk(uid, 0, 'YWJj', hashlib.sha256(b'abc').hexdigest())
        self.assertEqual(self.probe.outbound.status(uid)['next_offset'], 0)
        self.assertEqual(self.probe.db.execute('SELECT count(*) FROM bridge_blobs').fetchone()[0], 0)
        self.probe.outbound.chunk(uid, 0, 'YWJj', hashlib.sha256(b'abc').hexdigest())

    def test_cross_directory_worker_lock_and_release(self):
        first = Postgres(self.url, exclusive=True)
        try:
            with self.assertRaisesRegex(StorageError, 'already_running'):
                Postgres(self.url, exclusive=True)
        finally:
            first.close()
        second = Postgres(self.url, exclusive=True); second.close()

    def test_database_preflight_checks_sessions_without_reading_chat_tables(self):
        spec = importlib.util.spec_from_file_location('cloud_preflight', ROOT/'scripts/cloud-preflight.py')
        preflight = importlib.util.module_from_spec(spec); spec.loader.exec_module(preflight)
        statements = []
        original = Postgres.execute
        def record(db, sql, args=()):
            statements.append(sql)
            return original(db, sql, args)
        with patch.object(Postgres, 'execute', record):
            result = preflight.check_database(self.url)
        self.assertEqual(result['status'], 'ok')
        self.assertTrue(result['exclusive_session_verified'])
        self.assertEqual(statements, ['SHOW server_version', 'SELECT 1', 'SELECT 1', 'SELECT 1'])

    def test_database_disconnect_prevents_message_post(self):
        self.ingest(self.message()); mid = self.inbound_id()
        self.probe.weixin.queue_reply(mid, 'fixture')
        self.probe.db.connection.close()
        with self.assertRaises(StorageError):
            self.probe.weixin.send_once()
        self.assertEqual(self.client.sent, [])
        self.assertTrue(self.probe.db.failed)

    def test_changed_session_nonce_fails_closed_before_reads_or_writes(self):
        self.probe.db.connection.execute("SET dots_bridge.session_nonce='synthetic-other-client'")
        with self.assertRaisesRegex(StorageError, 'affinity_lost'):
            self.probe.db.execute('SELECT 1')
        self.assertTrue(self.probe.db.failed)
        with self.assertRaisesRegex(StorageError, 'session_lost'):
            with self.probe.db:
                self.fail('lost session must not enter an application transaction')

    def test_lost_exclusive_lock_fails_closed_and_can_be_reacquired(self):
        worker = Postgres(self.url, exclusive=True)
        try:
            worker.connection.execute('SELECT pg_advisory_unlock_all()')
            with self.assertRaisesRegex(StorageError, 'affinity_lost'):
                with worker:
                    self.fail('lost singleton lock must prevent work')
            self.assertTrue(worker.failed)
        finally:
            worker.close()
        replacement = Postgres(self.url, exclusive=True)
        replacement.close()

    def test_dns_failure_classification_preserves_event_identity(self):
        self.subscribe('weixin.message'); self.ingest(self.message()); self.probe.queue_weixin_messages()
        with patch.object(self.probe, 'post', side_effect=socket.gaierror(-3, 'synthetic')):
            self.probe.deliver_once()
        first = self.probe.status()['events'][0]
        self.assertEqual(first['last_error'], 'callback_dns_error')
        self.now += 20; self.probe.deliver_once()
        last = self.probe.status()['events'][0]
        self.assertEqual(last['id'], first['id'])
        self.assertEqual(last['status'], 'delivered')

    def test_import_export_roundtrip_preserves_dedup_and_bytes(self):
        spec = importlib.util.spec_from_file_location('transfer', ROOT / 'scripts/transfer-state.py')
        transfer = importlib.util.module_from_spec(spec); spec.loader.exec_module(transfer)
        self.ingest(self.message()); mid = self.inbound_id(); self.subscribe('weixin.message')
        self.probe.weixin.queue_reply(mid, 'fixture')
        raw = b'fixture-file'
        uid = self.probe.outbound.begin('file', 'fixture.txt', 'file', len(raw), hashlib.sha256(raw).hexdigest())['upload_id']
        self.probe.outbound.chunk(uid, 0, base64.b64encode(raw).decode(), hashlib.sha256(raw).hexdigest())
        self.probe.outbound.finalize(uid)
        self.probe.close()
        with tempfile.TemporaryDirectory() as temp:
            exported = Path(temp) / 'exported'
            counts = transfer.export_state(exported, self.url)
            self.assertEqual(counts['weixin_inbox'], 1)
            with patch.dict(os.environ, {'BRIDGE_DATABASE_URL': ''}):
                local = Probe(exported, clock=lambda: self.now)
            self.assertEqual(local.outbound.path(uid).read_bytes(), raw)
            local.weixin.queue_reply(mid, 'fixture')
            self.assertEqual(local.db.execute('SELECT count(*) FROM weixin_outbox').fetchone()[0], 1)
            local.close()
            with psycopg.connect(self.url, autocommit=True) as admin:
                for table in (*transfer.TABLES, 'bridge_blobs'):
                    admin.execute('TRUNCATE ' + table)
            imported = transfer.import_state(exported, self.url)
            self.assertEqual(imported, counts)
            with self.assertRaisesRegex(StorageError, 'destination_not_empty'):
                transfer.import_state(exported, self.url)
        self.probe = self.open_probe()
        self.assertEqual(self.probe.outbound.path(uid).read_bytes(), raw)


suite = unittest.TestSuite()
for module_name, class_names in {
    'test_weixin': ('WeixinTests',),
    'test_probe': ('ProbeTests', 'NetworkPolicyTests'),
    'test_media': ('MediaTests',),
    'test_outbound': ('OutboundTests',),
    'test_reply_phases': ('ReplyPhaseTests',),
}.items():
    module = __import__(module_name)
    for class_name in class_names:
        base = getattr(module, class_name)
        def set_up(self, base=base):
            setup_database(self)
            base.setUp(self)
        wrapped = type('Postgres' + class_name, (base,), {'setUp': set_up})
        for name in unittest.defaultTestLoader.getTestCaseNames(wrapped):
            # Original subprocess timing assumes SQLite startup <0.5 seconds.
            # They still run unchanged in the required 88-test SQLite suite.
            if name in ('test_stdio_process_is_a_real_json_rpc_endpoint', 'test_second_daemon_cannot_start_duplicate_private_pollers', 'test_stdio_accepts_64k_base64_and_bounds_oversize_line'):
                continue
            suite.addTest(wrapped(name))
for name in unittest.defaultTestLoader.getTestCaseNames(Durability):
    if name not in unittest.defaultTestLoader.getTestCaseNames(WeixinTests):
        suite.addTest(Durability(name))
if __name__ == '__main__':
    sys.exit(not unittest.TextTestRunner(verbosity=1).run(suite).wasSuccessful())
