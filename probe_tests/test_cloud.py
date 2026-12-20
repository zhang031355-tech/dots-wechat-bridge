"""Synthetic config/secret/network regression tests; no real account access."""
import importlib.util
import json
import os
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import patch

from probe.storage import parameters, Postgres, StorageError
from probe.probe import Probe, record_rpc_diagnostic

ROOT = Path(__file__).resolve().parents[1]


def script(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / 'scripts' / name)
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    return module


class CloudTests(unittest.TestCase):
    def test_network_preflight_does_not_start_a_tunnel_or_access_chats(self):
        preflight = script('cloud-preflight.py')
        success = {'dns': True, 'tls': True, 'http_status': 404}
        with patch.dict(os.environ, {'BRIDGE_DATABASE_URL': '', 'CONTROL_PLANE_API_KEY': 'synthetic-secret'}), patch.object(preflight.network, 'check', return_value=success) as check, patch.object(preflight, 'Postgres') as database:
            result = preflight.run_checks()
        self.assertTrue(result['ok'])
        self.assertEqual(check.call_count, 4)
        database.assert_not_called()
        self.assertFalse(result['real_openai_tunnel'])
        self.assertFalse(result['event_callback_verified'])
        self.assertNotIn('synthetic-secret', json.dumps(result))

    def test_network_preflight_redacts_database_errors_and_rejects_activation(self):
        preflight = script('cloud-preflight.py')
        with patch.object(preflight, 'Postgres', side_effect=RuntimeError('synthetic-private-dsn')):
            result = preflight.check_database('synthetic-private-dsn')
        self.assertEqual(result['status'], 'failed')
        self.assertNotIn('synthetic-private-dsn', json.dumps(result))
        with patch.dict(os.environ, {'BRIDGE_ACTIVATE': '1'}), self.assertRaisesRegex(ValueError, 'mutually_exclusive'):
            preflight.main()

    def test_parameter_conversion_respects_sql_literals(self):
        self.assertEqual(parameters("SELECT '?', 'it''s ?', ?, '100%'"), "SELECT '?', 'it''s ?', %s, '100%%'")

    def test_cloud_renderer_contains_references_only(self):
        with tempfile.TemporaryDirectory(prefix='cloud-test-') as directory:
            env = {'CONTROL_PLANE_TUNNEL_ID': 'tunnel_' + '0'*32,
                   'CONTROL_PLANE_API_KEY': 'synthetic-private-runtime-key',
                   'BRIDGE_DATABASE_URL': 'synthetic-private-database-url',
                   'BRIDGE_CALLBACK_HOSTS': 'connectors.api.openai.com'}
            path = script('cloud-entrypoint.py').render(ROOT, directory, env)
            text = path.read_text()
            for secret in ('synthetic-private-runtime-key', 'synthetic-private-database-url'):
                self.assertNotIn(secret, text)
            self.assertIn('api_key: env:CONTROL_PLANE_API_KEY', text)
            self.assertIn('127.0.0.1:0', text)
            self.assertIn('stdio_failure_policy: restart', text)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_renderer_rejects_wildcards_and_readonly_paths(self):
        env = {'CONTROL_PLANE_TUNNEL_ID': 'tunnel_'+'0'*32, 'CONTROL_PLANE_API_KEY': 'fixture',
               'BRIDGE_DATABASE_URL': 'fixture', 'BRIDGE_CALLBACK_HOSTS': '*'}
        with self.assertRaises(ValueError): script('cloud-entrypoint.py').render(ROOT, '/tmp/test', env)
        env['BRIDGE_CALLBACK_HOSTS'] = 'connectors.api.openai.com'
        with self.assertRaises(ValueError): script('cloud-entrypoint.py').render(ROOT, '/app/runtime', env)

    @unittest.skipUnless(importlib.util.find_spec('psycopg'), 'optional PostgreSQL driver is not installed')
    def test_unverified_database_tls_rejected_before_connect(self):
        with self.assertRaisesRegex(StorageError, 'tls_verification_required'):
            Postgres('postgresql://fixture:fixture@db.example.test/dots?sslmode=disable')

    def test_tunnel_installer_checksum_and_architecture_fail_closed(self):
        install = script('install-tunnel.py')
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(ValueError, 'architecture'):
                install.install(directory, 'unsupported')
            import io
            with patch.object(install.urllib.request, 'urlopen', return_value=io.BytesIO(b'synthetic-corrupt-download')):
                with self.assertRaisesRegex(ValueError, 'checksum'):
                    install.install(directory, 'amd64')
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_health_rejects_non_loopback_and_stale_heartbeat(self):
        health = script('cloud-healthcheck.py')
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertFalse(health.healthy(root))
            (root / 'worker-heartbeat').write_text(str(os.getpid()))
            (root / 'service-health.url').write_text('http://remote.example.test:80')
            with patch('http.client.HTTPConnection') as http:
                self.assertFalse(health.healthy(root)); http.assert_not_called()
            os.utime(root / 'worker-heartbeat', (1, 1))
            self.assertFalse(health.healthy(root))

    def test_worker_must_be_alive_even_with_recent_heartbeat(self):
        health = script('cloud-healthcheck.py')
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            beat = root / 'worker-heartbeat'
            (root / 'service-health.url').write_text('http://127.0.0.1:12345')
            with patch('http.client.HTTPConnection') as http:
                http.return_value.getresponse.return_value.status = 200
                for bad in ('', '-1', '0', 'invalid'):
                    beat.write_text(bad)
                    self.assertFalse(health.healthy(root))
                beat.write_text(str(os.getpid()))
                with patch.object(health.os, 'kill', side_effect=ProcessLookupError):
                    self.assertFalse(health.healthy(root))
                http.assert_not_called()
                self.assertTrue(health.healthy(root))
                os.utime(beat, (1, 1))
                self.assertFalse(health.healthy(root))

    def test_storage_failure_only_logs_fixed_categories(self):
        import contextlib
        import io
        from probe.probe import storage_failure
        out = io.StringIO()
        with contextlib.redirect_stderr(out):
            storage_failure(StorageError('database_session_lost'))
            storage_failure(StorageError('private-fixture-url'))
        self.assertEqual(out.getvalue().splitlines(), [
            'bridge_storage_failure database_session_lost', 'bridge_storage_failure other'])

    def test_diagnostics_are_bounded_and_keep_private_permissions(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / 'rpc-diagnostics.jsonl'
            log.write_text('x' * 262145); log.chmod(0o600)
            record_rpc_diagnostic(directory, {'method': 'ping'})
            self.assertLess(log.stat().st_size, 1024)
            self.assertEqual(log.stat().st_mode & 0o777, 0o600)
            self.assertTrue(log.with_suffix('.previous').exists())

    def test_dns_diagnostics_are_persistent_and_secret_free(self):
        import base64
        with tempfile.TemporaryDirectory() as directory:
            def callback(url, body, headers):
                return 200, json.dumps({'challenge': json.loads(body).get('challenge')}).encode()
            probe = Probe(directory, post=callback, allowed_hosts=['fixture.example.test'])
            try:
                probe.subscribe({'name': 'test.ping', 'delivery': {'mode': 'webhook', 'url': 'https://fixture.example.test/private-path',
                    'secret': 'whsec_' + base64.b64encode(b'a'*32).decode()}})
                probe.emit()
                with patch.object(probe, 'post', side_effect=socket.gaierror(-3, 'fixture')):
                    probe.deliver_once()
                text = json.dumps(probe.status())
                self.assertIn('callback_dns_error', text)
                self.assertNotIn('private-path', text)
                self.assertNotIn('whsec_', text)
            finally:
                probe.close()

    def test_seed_export_is_private_and_refuses_a_running_worker(self):
        from probe.probe import acquire_worker_lock
        seed = script('state-seed.py')
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); probe = Probe(root/'state'); probe.close()
            lock = acquire_worker_lock(root/'state')
            try:
                with self.assertRaises(BlockingIOError):
                    seed.export_seed(root/'state', root/'blocked.txt')
            finally:
                lock.close()
            seed.export_seed(root/'state', root/'private-seed.txt')
            self.assertEqual((root/'private-seed.txt').stat().st_mode & 0o777, 0o600)
            with self.assertRaises(FileExistsError):
                seed.export_seed(root/'state', root/'private-seed.txt')

    def test_seed_import_rejects_archive_paths_before_database_access(self):
        import io, zipfile, base64
        data = io.BytesIO()
        with zipfile.ZipFile(data, 'w') as archive:
            archive.writestr('../private.key', 'fixture')
        with self.assertRaises(StorageError):
            script('state-seed.py').import_seed(base64.b64encode(data.getvalue()).decode(), 'not-a-database')
