#!/usr/bin/env python3
"""Safe public-origin DNS/TLS/HEAD probe. No callbacks, tokens or chat access."""
import argparse
import http.client
import json
from pathlib import Path
import socket
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from probe.probe import PinnedHTTPS, public_address

HOSTS = ('connectors.api.openai.com', 'api.openai.com', 'ilinkai.weixin.qq.com', 'novac2c.cdn.weixin.qq.com')


def check(host):
    start, conn = time.monotonic(), None
    result = {'host': host, 'dns': False, 'tls': False, 'http_status': None}
    try:
        addresses = list(dict.fromkeys(a[4][0] for a in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)))
        if not addresses or not all(public_address(a) for a in addresses):
            raise ValueError()
        result['dns'] = True
        conn = PinnedHTTPS(host, addresses[0])
        conn.connect()
        result['tls'] = True
        conn.request('HEAD', '/')
        result['http_status'] = conn.getresponse().status
    except Exception as exc:
        result['error_type'] = type(exc).__name__
    finally:
        if conn:
            conn.close()
    result['elapsed_seconds'] = round(time.monotonic() - start, 3)
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--repeat', type=int, choices=range(1, 6), default=1)
    args = parser.parse_args()
    # Each query uses the OS resolver; no replacement DNS or certificate bypass.
    print(json.dumps({'results': [check(host) for _ in range(args.repeat) for host in HOSTS],
                      'event_callback_verified': False, 'real_weixin_sends': 0}))
