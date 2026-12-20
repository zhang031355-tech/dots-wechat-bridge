#!/usr/bin/env python3
"""No build secrets. One supervisor, one tunnel, one stdio bridge child."""
import json
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from importlib.util import spec_from_file_location, module_from_spec

spec = spec_from_file_location('cloud_healthcheck', Path(__file__).with_name('cloud-healthcheck.py'))
health = module_from_spec(spec)
spec.loader.exec_module(health)


def render(root, runtime, environ):
    tunnel = environ.get('CONTROL_PLANE_TUNNEL_ID', '')
    if not re.fullmatch(r'tunnel_[a-f0-9]{32}', tunnel):
        raise ValueError('tunnel_id_required')
    if not environ.get('CONTROL_PLANE_API_KEY') or not environ.get('BRIDGE_DATABASE_URL'):
        raise ValueError('runtime_secrets_required')
    hosts = environ.get('BRIDGE_CALLBACK_HOSTS', '').split(',')
    if not 1 <= len(hosts) <= 3 or any(not re.fullmatch(r'[a-z0-9]+(?:[.-][a-z0-9]+)*\.[a-z0-9-]+', h) or len(h) > 253 for h in hosts):
        raise ValueError('exact_callback_hosts_required')
    runtime = Path(runtime)
    if not runtime.is_absolute() or not str(runtime.resolve()).startswith('/tmp/'):
        raise ValueError('cloud_runtime_must_be_under_tmp')
    runtime.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(runtime, 0o700)
    args = [sys.executable, str(Path(root) / 'probe/probe.py'), '--state-dir', str(runtime / 'state')]
    for host in hosts:
        args += ['--allow-callback-host', host]
    # JSON strings are also valid YAML strings. Never interpolate secret bytes.
    profile = f'''config_version: 1
control_plane:
  tunnel_id: {tunnel}
  api_key: env:CONTROL_PLANE_API_KEY
mcp:
  stdio_failure_policy: restart
  max_concurrent_requests: 1
  commands:
    - channel: main
      command: {json.dumps(shlex.join(args))}
health:
  listen_addr: 127.0.0.1:0
  url_file: {runtime}/state/service-health.url
log:
  level: warn
  format: json
'''
    (runtime / 'state').mkdir(mode=0o700, exist_ok=True)
    path = runtime / 'profile.yaml'
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600), 'w') as output:
        output.write(profile)
    return path


def main():
    os.umask(0o077)
    try:
        root = Path(__file__).resolve().parents[1]
        if os.environ.get('BRIDGE_PREFLIGHT') == '1':
            preflight_spec = spec_from_file_location('cloud_preflight', root/'scripts/cloud-preflight.py')
            preflight = module_from_spec(preflight_spec); preflight_spec.loader.exec_module(preflight)
            return preflight.main()
        runtime = os.environ.get('BRIDGE_RUNTIME_DIR', '/tmp/dotsbridge')
        profile = render(root, runtime, os.environ)
        if os.environ.get('BRIDGE_ACTIVATE') != '1':
            raise ValueError('explicit_cutover_activation_required')
        seed = os.environ.pop('BRIDGE_STATE_SEED', None)
        if seed:
            seed_spec = spec_from_file_location('state_seed', root/'scripts/state-seed.py')
            seed_module = module_from_spec(seed_spec); seed_spec.loader.exec_module(seed_module)
            seed_module.import_seed(seed, os.environ['BRIDGE_DATABASE_URL'])
            del seed
        readiness = {'ok': False}
        def monitor():
            while True:
                readiness['ok'] = health.healthy(Path(runtime) / 'state')
                threading.Event().wait(2)
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                # Hostless has a one-second HTTP probe deadline. Never perform
                # I/O in this handler; serve the background monitor's snapshot.
                ok = self.path in ('/healthz', '/readyz') and readiness['ok']
                self.send_response(200 if ok else 503)
                self.send_header('Content-Type', 'text/plain')
                self.send_header('Cache-Control', 'no-store')
                self.end_headers()
                self.wfile.write(b'ok\n' if ok else b'unavailable\n')

            def log_message(self, *args):
                pass
        server = ThreadingHTTPServer(('0.0.0.0', int(os.environ.get('PORT', '8080'))), Handler)
        server.daemon_threads = True
        worker = subprocess.Popen([str(root / 'bin/tunnel-client-runtime'), 'run', '--profile-file', str(profile)], start_new_session=True)
        def shutdown(signum, frame):
            try:
                os.killpg(worker.pid, signal.SIGTERM)
            except ProcessLookupError:
                return
            def force_stop():
                try:
                    os.killpg(worker.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            timer = threading.Timer(25, force_stop); timer.daemon = True; timer.start()
        signal.signal(signal.SIGTERM, shutdown)
        signal.signal(signal.SIGINT, shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        threading.Thread(target=monitor, daemon=True).start()
        try:
            return worker.wait()
        finally:
            if worker.poll() is None:
                os.killpg(worker.pid, signal.SIGTERM)
            server.shutdown()
    except Exception:
        print('cloud_start_failed; verify required settings privately', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
