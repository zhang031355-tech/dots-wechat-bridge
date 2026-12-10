#!/usr/bin/env python3
"""Synthetic text round trips through the real bridge methods and worker loops.

No external HTTPS, real Tunnel, real Dot, or account state. The fixture's
webhook/send/poll return values and simulated model delay are deliberately fixed.
For the baseline revision, execute its actual four loop definitions from main()
using AST extraction; for later revisions use start_workers(). No timing model
of the baseline's queue implementation is substituted.
"""
import argparse
import ast
import base64
import collections
from contextlib import contextmanager
import hashlib
import json
import math
import os
from pathlib import Path
import queue
import random
import resource
import sys
import tempfile
import threading
import time
import uuid


def stats(samples):
    values = sorted(samples)
    if not values:
        return None
    return {k: round(values[max(0, math.ceil(len(values)*p)-1)]*1000, 3)
            for k, p in [('p50_ms', .5), ('p95_ms', .95), ('p99_ms', .99)]}


class CountConnection:
    """Count real driver operations and optionally inject per-operation RTT."""
    def __init__(self, connection, delay):
        self.raw, self.delay, self.count = connection, delay, 0

    def __getattr__(self, name):
        return getattr(self.raw, name)

    def execute(self, *args, **kwargs):
        self.count += 1
        if self.delay:
            time.sleep(self.delay)
        return self.raw.execute(*args, **kwargs)

    @contextmanager
    def transaction(self, *args, **kwargs):
        self.count += 1
        if self.delay:
            time.sleep(self.delay)
        with self.raw.transaction(*args, **kwargs):
            try:
                yield
            finally:
                self.count += 1
                if self.delay:
                    time.sleep(self.delay)


def workers(probe, module, root, stop):
    if hasattr(module, 'start_workers'):
        return module.start_workers(probe, stop)
    source = root/'probe/probe.py'
    main = next(n for n in ast.parse(source.read_text()).body
                if isinstance(n, ast.FunctionDef) and n.name == 'main')
    names = ('pump', 'send_weixin', 'poll_weixin', 'process_media')
    defs = [n for n in main.body if isinstance(n, ast.FunctionDef) and n.name in names]
    if len(defs) != 4:
        raise RuntimeError('unrecognized baseline worker layout')
    namespace = {**vars(module), 'probe': probe, 'stop': stop}
    exec(compile(ast.Module(body=defs, type_ignores=[]), str(source), 'exec'), namespace)
    result = [threading.Thread(target=namespace[name], daemon=True, name=name) for name in names]
    for thread in result:
        thread.start()
    return result


def scenario(module, root, url, mode, n, rtt, network, model):
    marks, ingress, callbacks, finished = {}, queue.Queue(), queue.Queue(), queue.Queue()
    errors, sent_order, callback_order = [], [], []
    owner, account_id = 'synthetic-owner', 'synthetic-account'
    class Client:
        def poll(self, account):
            try:
                first = ingress.get(timeout=.25)
            except queue.Empty:
                return {'msgs': []}
            if first is None:
                return {'msgs': []}
            batch = [first]
            while not ingress.empty():
                next_item = ingress.get_nowait()
                if next_item is not None:
                    batch.append(next_item)
            time.sleep(network)
            for item in batch:
                marks[item['message_id']]['poll_return'] = time.time()
            return {'msgs': batch, 'get_updates_buf': 'synthetic-cursor'}

        def send(self, account, peer, text, client_id, context):
            assert peer == owner and context == 'fixture-context'
            source = text.removeprefix('fixture reply ')
            marks[source]['send_start'] = time.time()
            time.sleep(network)
            marks[source]['send_return'] = time.time()
            sent_order.append(source)
            finished.put(source)
            return {'ret': 0}

    mids = {}
    def post(url, body, headers):
        event = json.loads(body)
        if event.get('type') == 'verification':
            return 200, json.dumps({'challenge': event['challenge']}).encode()
        mid = event['data']['message_id']
        source = mids[mid]
        marks[source]['webhook_start'] = time.time()
        time.sleep(network)
        marks[source]['webhook_end'] = time.time()
        callback_order.append(source)
        callbacks.put((source, mid))
        return 200, b'{}'

    with tempfile.TemporaryDirectory(prefix='latency-synthetic-') as directory:
        probe = module.Probe(directory, post=post, allowed_hosts=['callbacks.example.com'],
                             weixin_client=Client(), database_url=url, exclusive=bool(url))
        probe.weixin.bind_confirmed({'status':'confirmed','ilink_bot_id':account_id,
                                     'ilink_user_id':owner,'bot_token':'synthetic-token'})
        probe.subscribe({'name':'weixin.message','delivery':{'mode':'webhook','url':'https://callbacks.example.com/fixture',
                            'secret':'whsec_'+base64.b64encode(b's'*32).decode()}})
        counter = None
        if url:
            counter = CountConnection(probe.db.connection, rtt)
            probe.db.connection = counter
        else:
            counts = [0]
            probe.db.set_trace_callback(lambda _: counts.__setitem__(0, counts[0]+1))
        def count():
            return counter.count if counter else counts[0]
        original_ingest = probe.weixin.ingest
        def ingest(account, response):
            with probe.lock:
                added = original_ingest(account, response)
                for item in response.get('msgs', []):
                    marks[item['message_id']]['ingest_end'] = time.time()
                return added
        probe.weixin.ingest = ingest
        stop = threading.Event()
        threads = workers(probe, module, root, stop)
        def consumer():
            try:
                while not stop.is_set():
                    try:
                        source, mid = callbacks.get(timeout=.1)
                    except queue.Empty:
                        continue
                    marks[source]['dot_start'] = time.time()
                    def rpc(name, args):
                        result = probe.rpc({'jsonrpc':'2.0','id':1,'method':'tools/call',
                                            'params':{'name':name,'arguments':args}})
                        if 'error' in result or result.get('result', {}).get('isError'):
                            raise RuntimeError('synthetic_rpc_failed')
                        return result
                    rpc('read_weixin_message', {'message_id':mid})
                    marks[source]['read_end'] = time.time()
                    time.sleep(model)
                    marks[source]['reply_start'] = time.time()
                    rpc('reply_weixin_message', {'message_id':mid,'text':'fixture reply '+source})
                    marks[source]['reply_rpc_end'] = time.time()
            except BaseException as exc:
                errors.append(type(exc).__name__)
        dot = threading.Thread(target=consumer, daemon=True, name='synthetic-dot')
        dot.start()
        def submit(i):
            source = str(i)
            mid = 'wx_'+hashlib.sha256(module.canonical([account_id,owner,source]).encode()).hexdigest()[:32]
            mids[mid] = source
            marks[source] = {'arrival':time.time()}
            ingress.put({'message_id':source,'from_user_id':owner,'to_user_id':account_id,
                         'message_type':1,'message_state':2,'create_time_ms':time.time()*1000,
                         'context_token':'fixture-context','item_list':[{'type':1,'text_item':{'text':'synthetic'}}]})
        try:
            idle_start = count()
            time.sleep(2)
            idle_ops = count()-idle_start
            start_count = count()
            start_cpu, start = time.process_time(), time.time()
            rng = random.Random(731)
            if mode == 'single':
                for i in range(n):
                    submit(i)
                    finished.get(timeout=15)
                    time.sleep(rng.uniform(.06,.18))
            else:
                for i in range(n):
                    submit(i)
                    if mode == 'stream':
                        time.sleep(.2)
                for _ in range(n):
                    finished.get(timeout=60)
            # Wait until the final successful POST outcome is committed.
            deadline = time.monotonic()+10
            while True:
                with probe.lock:
                    rows = probe.db.execute("SELECT message_id,created_at,accepted_at,status,attempts FROM weixin_outbox").fetchall()
                if len(rows)==n and all(row['status']=='accepted' for row in rows) and all('reply_rpc_end' in m for m in marks.values()):
                    break
                if time.monotonic()>deadline or errors:
                    raise RuntimeError('synthetic_delivery_incomplete')
                time.sleep(.02)
            elapsed, cpu, db_ops = time.time()-start, time.process_time()-start_cpu, count()-start_count
            assert len(sent_order)==n and len(set(sent_order))==n
            assert len(callback_order)==n and len(set(callback_order))==n
            assert not errors
            assert all(row['attempts']==1 for row in rows)
            for row in rows:
                m = marks[mids[row['message_id']]]
                m['reply_commit'] = row['created_at']
                m['accepted'] = row['accepted_at']
            segments = {'end_to_end':('arrival','accepted'),'receive':('arrival','poll_return'),
                        'ingest':('poll_return','ingest_end'),'event_queue':('ingest_end','webhook_start'),
                        'webhook':('webhook_start','webhook_end'),'sim_dot_wait':('webhook_end','dot_start'),
                        'mcp_read':('dot_start','read_end'),'sim_model':('read_end','reply_start'),
                        'mcp_reply_commit_offset':('reply_start','reply_commit'),
                        'mcp_reply_rpc':('reply_start','reply_rpc_end'),
                        'send_queue':('reply_commit','send_start'),'weixin_api':('send_start','send_return'),
                        'outcome_write_offset':('send_return','accepted')}
            # Commit timestamp is captured just before its SQL INSERT, not when
            # COMMIT returns; the queue segment therefore includes DB commit.
            return {'scenario':mode,'samples':n,'seconds':round(elapsed,3),
                    'messages_per_second':round(n/elapsed,3),'cpu_seconds':round(cpu,4),
                    'peak_process_rss_kib':resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
                    'db_operations':db_ops,'idle_operations_2s':idle_ops,
                    'accepted':len(rows),'unique_callbacks':len(set(callback_order)),
                    'unique_sends':len(set(sent_order)), 'send_order_preserved':sent_order==[str(i) for i in range(n)],
                    'stage_stats':{name:stats([m[b]-m[a] for m in marks.values()]) for name,(a,b) in segments.items()},
                    'raw_samples_seconds':list(marks.values())}
        finally:
            stop.set()
            if hasattr(probe,'wake_all'):
                probe.wake_all()
            ingress.put(None)
            for t in threads+[dot]:
                t.join(3)
            if any(t.is_alive() for t in threads+[dot]):
                raise RuntimeError('benchmark_worker_shutdown_timeout')
            probe.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--source', type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument('--postgres', action='store_true')
    parser.add_argument('--rtt-ms', type=float, default=0)
    parser.add_argument('--network-ms', type=float, default=20)
    parser.add_argument('--model-ms', type=float, default=50)
    parser.add_argument('--single', type=int, default=24)
    parser.add_argument('--stream', type=int, default=30)
    parser.add_argument('--burst', type=int, default=24)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if not (1 <= args.single <= 200 and 1 <= args.stream <= 32 and 1 <= args.burst <= 32):
        parser.error('fixture counts must fit bounded queue')
    # Explicitly refuse any set real bridge configuration.
    if os.environ.get('BRIDGE_DATABASE_URL'):
        raise SystemExit('Refusing inherited BRIDGE_DATABASE_URL')
    threading.stack_size(1024*1024)
    root = args.source.resolve()
    sys.path.insert(0,str(root))
    from probe import probe as module
    result = {'backend':'postgres' if args.postgres else 'sqlite',
              'injected_db_delay_per_operation_ms':args.rtt_ms,
              'fake_network_delay_ms':args.network_ms,'fake_model_delay_ms':args.model_ms,
              'scenarios':[]}
    for mode, n in [('single',args.single),('stream',args.stream),('burst',args.burst)]:
        url, schema = None, None
        if args.postgres:
            import psycopg
            from psycopg.conninfo import conninfo_to_dict, make_conninfo
            base = os.environ['TEST_DATABASE_URL']
            options = conninfo_to_dict(base)
            if options.get('host') != '127.0.0.1' or options.get('hostaddr','127.0.0.1') != '127.0.0.1' or options.get('service'):
                raise SystemExit('Loopback fixture database required')
            schema = 'latency_'+uuid.uuid4().hex
            with psycopg.connect(base, autocommit=True) as admin:
                result['postgres_version'] = admin.execute('SHOW server_version').fetchone()[0]
                admin.execute('CREATE SCHEMA '+schema)
            url = make_conninfo(base,options='-c search_path='+schema)
        try:
            report = scenario(module,root,url,mode,n,args.rtt_ms/1000,args.network_ms/1000,args.model_ms/1000)
            result['scenarios'].append(report)
            print(json.dumps({k:v for k,v in report.items() if k!='raw_samples_seconds'}),flush=True)
        finally:
            if schema:
                with psycopg.connect(base,autocommit=True) as admin:
                    admin.execute('DROP SCHEMA '+schema+' CASCADE')
    args.output.write_text(json.dumps(result,indent=2)+'\n')


if __name__ == '__main__':
    main()
