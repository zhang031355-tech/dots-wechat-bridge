#!/usr/bin/env python3
"""20MiB synthetic PostgreSQL upload, restart and streamed send. Loopback only."""
import base64
import hashlib
import json
import os
from pathlib import Path
import resource
import shutil
import sys
import tempfile
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from probe.probe import Probe
from probe.outbound import encrypted_blocks

url = os.environ['TEST_DATABASE_URL']
if conninfo_to_dict(url).get('host') != '127.0.0.1':
    sys.exit('Loopback test database required')
schema = 'resource_' + uuid.uuid4().hex
with psycopg.connect(url, autocommit=True) as admin:
    admin.execute('CREATE SCHEMA ' + schema)
start, cpu = time.monotonic(), time.process_time()


class Fake:
    sends = 0
    def get_upload_url(self, *args):
        return {'upload_param': 'fixture'}
    def send_items(self, *args):
        self.sends += 1; return {'ret': 0}
    def upload(self, url, source, key, size):
        total = sum(len(block) for block in encrypted_blocks(source, key))
        assert total == (size // 16 + 1) * 16
        return 'fixture'


client = Fake()
try:
    with tempfile.TemporaryDirectory() as directory:
        dburl = make_conninfo(url, options='-c search_path=' + schema)
        p = Probe(directory, database_url=dburl, exclusive=True, weixin_client=client)
        p.weixin.bind_confirmed({'status': 'confirmed', 'ilink_bot_id': 'fixture', 'ilink_user_id': 'fixture-owner', 'bot_token': 'fixture-token'})
        p.weixin.ingest(p.weixin.account(), {'msgs': [{'message_id': 'source', 'from_user_id': 'fixture-owner', 'message_type': 1,
            'context_token': 'fixture-context', 'item_list': [{'type': 1, 'text_item': {'text': 'fixture'}}]}]})
        mid = p.weixin.status()['latest_owner_message_id']
        block, digest = os.urandom(65536), hashlib.sha256()
        for _ in range(320):
            digest.update(block)
        uid = p.outbound.begin('sample20', 'sample.bin', 'file', 20*1024*1024, digest.hexdigest())['upload_id']
        for offset in range(0, 20*1024*1024, 65536):
            p.outbound.chunk(uid, offset, base64.b64encode(block).decode(), hashlib.sha256(block).hexdigest())
        assert p.outbound.finalize(uid)['status'] == 'ready'
        relation_size = p.db.execute('SELECT sum(pg_total_relation_size(quote_ident(schemaname)||\'.\'||quote_ident(tablename))) FROM pg_tables WHERE schemaname=current_schema()').fetchone()[0]
        p.close(); shutil.rmtree(directory)
        p = Probe(directory, database_url=dburl, exclusive=True, weixin_client=client)
        try:
            p.outbound.upload = client.upload
            sid = p.outbound.queue('send20', uid, mid)['send_id']
            p.weixin.send_once()
            assert p.weixin.send_status(sid)['status'] == 'accepted' and client.sends == 1
            p.outbound.queue('send20', uid, mid)
            assert not p.weixin.send_once() and client.sends == 1
            print(json.dumps({'sample_bytes': 20*1024*1024, 'max_transfer_chunk': 65536,
                'restart_with_empty_scratch': True, 'peak_python_rss_kib': resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
                'schema_relation_bytes': int(relation_size), 'scratch_bytes': sum(f.stat().st_size for f in Path(directory).rglob('*') if f.is_file()),
                'cpu_seconds': round(time.process_time()-cpu, 3), 'wall_seconds': round(time.monotonic()-start, 3),
                'real_weixin_sends': 0}))
        finally:
            p.close()
finally:
    with psycopg.connect(url, autocommit=True) as admin:
        admin.execute('DROP SCHEMA ' + schema + ' CASCADE')
