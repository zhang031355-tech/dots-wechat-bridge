#!/usr/bin/env python3
"""Real official tunnel process + bridge + PostgreSQL; local fake control plane.

Synthetic, unbound account only. This is NOT a real OpenAI tunnel acceptance.
Requires TEST_DATABASE_URL and the separately installed official runtime binary.
"""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import http.client
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid

import psycopg
from psycopg.conninfo import make_conninfo, conninfo_to_dict

ROOT = Path(__file__).resolve().parents[1]
url = os.environ['TEST_DATABASE_URL']
if conninfo_to_dict(url).get('host') != '127.0.0.1':
    sys.exit('Loopback test database required')
schema = 'smoke_' + uuid.uuid4().hex
with psycopg.connect(url, autocommit=True) as admin:
    admin.execute('CREATE SCHEMA ' + schema)


class ControlPlane(BaseHTTPRequestHandler):
    polls = 0
    def do_GET(self):
        if '/poll?' in self.path:
            type(self).polls += 1
            time.sleep(.1)
            self.send_response(204); self.end_headers()
        else:
            self.send_response(404); self.end_headers()
    def log_message(self, *args):
        pass


server = ThreadingHTTPServer(('127.0.0.1', 0), ControlPlane)
threading.Thread(target=server.serve_forever, daemon=True).start()
try:
    with tempfile.TemporaryDirectory(prefix='dots-smoke-') as runtime:
        env = dict(os.environ, CONTROL_PLANE_TUNNEL_ID='tunnel_'+'0'*32,
                   CONTROL_PLANE_API_KEY='synthetic-runtime-key',
                   CONTROL_PLANE_BASE_URL='http://127.0.0.1:' + str(server.server_port),
                   CONTROL_PLANE_POLL_CHANNELS='main',
                   BRIDGE_DATABASE_URL=make_conninfo(url, options='-c search_path=' + schema),
                   BRIDGE_CALLBACK_HOSTS='connectors.api.openai.com',
                   BRIDGE_RUNTIME_DIR=runtime, BRIDGE_ACTIVATE='1', PORT='58080',
                   GOMEMLIMIT='64MiB', GOMAXPROCS='1', PYTHONDONTWRITEBYTECODE='1')
        with open(Path(runtime) / 'fixture.log', 'w+') as log:
            image = os.environ.get('BRIDGE_TEST_IMAGE')
            command = [sys.executable, str(ROOT / 'scripts/cloud-entrypoint.py')]
            if image:
                command = ['docker', 'run', '--rm', '--network', 'host', '--read-only',
                           '--tmpfs', '/tmp:rw,nosuid,nodev,size=160m', '--memory=256m', '--cpus=0.1']
                for name in ('CONTROL_PLANE_TUNNEL_ID', 'CONTROL_PLANE_API_KEY', 'CONTROL_PLANE_BASE_URL',
                             'CONTROL_PLANE_POLL_CHANNELS', 'BRIDGE_DATABASE_URL', 'BRIDGE_CALLBACK_HOSTS',
                             'BRIDGE_RUNTIME_DIR', 'BRIDGE_ACTIVATE', 'PORT'):
                    command += ['--env', name]
                command += [image]
            child = subprocess.Popen(command, env=env, stdout=log, stderr=log)
            try:
                healthy, peak = False, 0
                for _ in range(300):
                    if child.poll() is not None:
                        break
                    try:
                        conn = http.client.HTTPConnection('127.0.0.1', 58080, timeout=1)
                        conn.request('GET', '/readyz'); healthy = conn.getresponse().status == 200; conn.close()
                    except OSError:
                        pass
                    # Sample this process subtree only; /proc memory is observation.
                    rss = 0
                    parents, sizes = {}, {}
                    for proc in Path('/proc').glob('[0-9]*'):
                        try:
                            fields = (proc / 'stat').read_text().split()
                            parents[int(proc.name)] = int(fields[3])
                            sizes[int(proc.name)] = int((proc / 'statm').read_text().split()[1]) * os.sysconf('SC_PAGE_SIZE')
                        except (OSError, ValueError, IndexError):
                            pass
                    descendants = {child.pid}
                    for _ in range(5):
                        descendants.update(pid for pid, parent in parents.items() if parent in descendants)
                    rss = sum(sizes.get(pid, 0) for pid in descendants)
                    peak = max(peak, rss)
                    if healthy:
                        break
                    time.sleep(.1)
                if not healthy:
                    log.seek(0); print(log.read()[-8000:]); raise RuntimeError('synthetic_runtime_not_ready')
                print(json.dumps({'official_runtime': '0.0.22', 'ready': healthy, 'local_control_plane_polls': ControlPlane.polls,
                                  'sampled_process_tree_rss_bytes': None if image else peak,
                                  'docker_image': image, 'real_openai_tunnel': False, 'real_weixin_sends': 0}))
            finally:
                child.send_signal(signal.SIGTERM)
                try:
                    child.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    child.kill(); child.wait()
finally:
    server.shutdown()
    with psycopg.connect(url, autocommit=True) as admin:
        admin.execute('DROP SCHEMA ' + schema + ' CASCADE')
