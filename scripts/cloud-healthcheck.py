#!/usr/bin/env python3
"""Exec health check; does not expose admin/health HTTP endpoints publicly."""
import http.client
import os
from pathlib import Path
import sys
import time
from urllib.parse import urlsplit


def healthy(directory):
    directory = Path(directory)
    heartbeat = directory / 'worker-heartbeat'
    try:
        # A replacement shares /tmp with its predecessor. Check the writer
        # even during the client's restart backoff, before the next unlink.
        pid = int(heartbeat.read_text(encoding='ascii'))
        if pid <= 0 or time.time() - heartbeat.stat().st_mtime > 60:
            return False
        os.kill(pid, 0)
        url = urlsplit((directory / 'service-health.url').read_text().strip())
        if url.scheme != 'http' or url.hostname != '127.0.0.1' or not url.port:
            return False
        for path in ('/healthz', '/readyz'):
            conn = http.client.HTTPConnection('127.0.0.1', url.port, timeout=3)
            try:
                conn.request('GET', path)
                if conn.getresponse().status != 200:
                    return False
            finally:
                conn.close()
        return True
    except Exception:
        return False


def preflight_healthy():
    connection = None
    try:
        connection = http.client.HTTPConnection('127.0.0.1', int(os.environ.get('PORT', '8080')), timeout=3)
        connection.request('GET', '/readyz')
        return connection.getresponse().status == 200
    except Exception:
        return False
    finally:
        if connection:
            connection.close()


if __name__ == '__main__':
    ok = preflight_healthy() if os.environ.get('BRIDGE_PREFLIGHT') == '1' else healthy(Path(os.environ.get('BRIDGE_RUNTIME_DIR', '/tmp/dotsbridge')) / 'state')
    sys.exit(0 if ok else 1)
