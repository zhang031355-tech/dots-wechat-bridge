"""A real local TLS handshake and signed synthetic callback; never OpenAI I/O."""
import base64
from datetime import datetime, timedelta, timezone
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import socket
import ssl
import tempfile
import threading
import unittest
from unittest.mock import patch

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from probe.probe import Probe, PinnedHTTPS, post_https


class CallbackTLSTests(unittest.TestCase):
    def test_verified_local_tls_challenge_and_event_with_signature(self):
        with tempfile.TemporaryDirectory() as directory:
            root, host = Path(directory), 'callback.example.test'
            key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host)])
            now = datetime.now(timezone.utc)
            cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
                    .serial_number(x509.random_serial_number()).not_valid_before(now-timedelta(minutes=1))
                    .not_valid_after(now+timedelta(days=1)).add_extension(x509.SubjectAlternativeName([x509.DNSName(host)]), critical=False)
                    .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True).sign(key, hashes.SHA256()))
            (root/'cert.pem').write_bytes(cert.public_bytes(serialization.Encoding.PEM))
            (root/'key.pem').write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
            received = []
            class Handler(BaseHTTPRequestHandler):
                def do_POST(self):
                    from probe.probe import signature
                    body = self.rfile.read(int(self.headers['Content-Length']))
                    expected = signature(secret, self.headers['webhook-id'], int(self.headers['webhook-timestamp']), body)
                    if self.headers['webhook-signature'] != expected:
                        self.send_response(403); self.end_headers(); return
                    obj = json.loads(body); received.append(obj)
                    data = json.dumps({'challenge': obj.get('challenge')}).encode()
                    self.send_response(200); self.send_header('Content-Length', str(len(data))); self.end_headers(); self.wfile.write(data)
                def log_message(self, *args):
                    pass
            server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); context.load_cert_chain(root/'cert.pem', root/'key.pem')
            server.socket = context.wrap_socket(server.socket, server_side=True)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            trust = ssl.create_default_context(cafile=str(root/'cert.pem'))
            class LocalPinned(PinnedHTTPS):
                def connect(self):
                    sock = socket.create_connection(('127.0.0.1', server.server_port), timeout=3)
                    try:
                        self.sock = trust.wrap_socket(sock, server_hostname=self.host)
                    except BaseException:
                        sock.close(); raise
            secret = 'whsec_' + base64.b64encode(b't'*32).decode()
            try:
                # Only test routing is patched; certificate verification stays REQUIRED.
                # Production's rejection of private DNS is tested separately unchanged.
                answers = [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('127.0.0.1',443))]
                original = socket.getaddrinfo
                def dns(name, *args, **kwargs):
                    return answers if name == host else original(name, *args, **kwargs)
                with patch('probe.probe.PinnedHTTPS', LocalPinned), patch('probe.probe.public_address', return_value=True), patch('socket.getaddrinfo', side_effect=dns):
                    probe = Probe(root/'state', allowed_hosts=[host])
                    try:
                        probe.subscribe({'name': 'test.ping', 'delivery': {'mode': 'webhook', 'url': 'https://'+host+'/fixture', 'secret': secret}})
                        probe.emit(); probe.deliver_once()
                        self.assertEqual(probe.status()['events'][0]['status'], 'delivered')
                        self.assertEqual(len(received), 2)
                    finally:
                        probe.close()
                self.assertEqual(trust.verify_mode, ssl.CERT_REQUIRED)
                self.assertTrue(trust.check_hostname)
            finally:
                server.shutdown(); server.server_close()
