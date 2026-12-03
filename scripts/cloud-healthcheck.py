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
    if not heartbeat.exists() or time.time() - heartbeat.stat().st_mtime > 60:
        return False
    try:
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


if __name__ == '__main__':
    sys.exit(0 if healthy(Path(os.environ.get('BRIDGE_RUNTIME_DIR', '/tmp/dotsbridge')) / 'state') else 1)
