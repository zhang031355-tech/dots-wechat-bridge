#!/usr/bin/env python3
"""Build-time only: official pinned runtime distribution, including notices."""
import hashlib
import io
import os
from pathlib import Path
import platform
import sys
import urllib.request
import zipfile

VERSION = '0.0.22'
SHA256 = {
    'amd64': '4160aa11731139c9403b71fa90bc4a92f9680b85af13d8d65e57dedc68c94ac5',
    'arm64': '946b8769fc1b98e5e30e701c23bb8cfba5b5b46c20b5fcce98f40a7219aa63ec',
}


def install(destination, architecture=None):
    architecture = architecture or {'x86_64': 'amd64', 'aarch64': 'arm64'}.get(platform.machine())
    if architecture not in SHA256:
        raise ValueError('unsupported_tunnel_architecture')
    name = f'tunnel-client-runtime-v{VERSION}-linux-{architecture}.zip'
    url = f'https://github.com/openai/tunnel-client/releases/download/v{VERSION}/{name}'
    with urllib.request.urlopen(url, timeout=60) as response:
        data = response.read(16 * 1024 * 1024 + 1)
    if hashlib.sha256(data).hexdigest() != SHA256[architecture]:
        raise ValueError('tunnel_checksum_mismatch')
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        for item in archive.infolist():
            if Path(item.filename).name != item.filename or item.is_dir() or item.file_size > 64 * 1024 * 1024:
                raise ValueError('unexpected_tunnel_archive')
            (destination / item.filename).write_bytes(archive.read(item))
    os.chmod(destination / 'tunnel-client-runtime', 0o755)
    print(f'Installed official tunnel runtime {VERSION} linux/{architecture}; SHA256 verified')


if __name__ == '__main__':
    install(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 and sys.argv[2] else None)
