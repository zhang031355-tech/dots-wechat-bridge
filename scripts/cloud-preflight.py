#!/usr/bin/env python3
"""Hostless network/database preflight. No tunnel, binding or chat operations."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import os
from pathlib import Path
import resource
import sys
import threading

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from probe.storage import Postgres, StorageError

spec = importlib.util.spec_from_file_location('network_check', Path(__file__).with_name('network-check.py'))
network = importlib.util.module_from_spec(spec)
spec.loader.exec_module(network)


def check_database(url):
    if not url:
        return {'status': 'not_configured'}
    first = None
    try:
        first = Postgres(url, exclusive=True, readonly=True)
        version = first.execute('SHOW server_version').fetchone()[0]
        try:
            second = Postgres(url, exclusive=True, readonly=True)
        except StorageError as exc:
            if str(exc) != 'database_worker_already_running':
                raise
        else:
            second.close()
            raise StorageError('database_session_pooling_required')
        for _ in range(3):
            first.execute('SELECT 1').fetchone()
        return {'status': 'ok', 'version': version, 'exclusive_session_verified': True}
    except Exception:
        # Driver errors can contain passwords, addresses and server details.
        return {'status': 'failed', 'error': 'database_preflight_failed'}
    finally:
        if first is not None:
            first.close()


def resource_snapshot():
    snapshot = {'python_peak_rss_kib': resource.getrusage(resource.RUSAGE_SELF).ru_maxrss}
    for name in ('memory.current', 'memory.peak', 'memory.events', 'cpu.max', 'cpu.stat'):
        try:
            snapshot[name] = (Path('/sys/fs/cgroup') / name).read_text().strip()
        except OSError:
            pass
    return snapshot


def run_checks():
    results = [network.check(host) for host in network.HOSTS]
    database = check_database(os.environ.get('BRIDGE_DATABASE_URL'))
    return {'mode': 'network_preflight', 'network': results, 'database': database,
            'ok': all(r['dns'] and r['tls'] and r['http_status'] is not None for r in results)
                  and database['status'] in ('ok', 'not_configured'),
            'resources': resource_snapshot(), 'real_openai_tunnel': False,
            'event_callback_verified': False, 'real_weixin_sends': 0}


def main():
    if os.environ.get('BRIDGE_ACTIVATE') == '1':
        raise ValueError('preflight_and_activation_are_mutually_exclusive')
    state = {'ok': False}
    def monitor():
        while True:
            result = run_checks()
            state['ok'] = result['ok']
            print(json.dumps(result), flush=True)
            # Diagnostic checks are not keep-alive traffic or user activity.
            threading.Event().wait(600)
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            ok = self.path in ('/healthz', '/readyz') and state['ok']
            self.send_response(200 if ok else 503)
            self.send_header('Content-Type', 'text/plain')
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(b'ok\n' if ok else b'unavailable\n')
        def log_message(self, *args):
            pass
    server = ThreadingHTTPServer(('0.0.0.0', int(os.environ.get('PORT', '8080'))), Handler)
    server.daemon_threads = True
    threading.Thread(target=monitor, daemon=True).start()
    server.serve_forever()


if __name__ == '__main__':
    main()
