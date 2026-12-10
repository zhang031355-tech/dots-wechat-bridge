# Latency optimization and measurement

This development branch is based on `cb11c5114d5ca07b5e2a796ee13234eacf79fcbd`.
It is a bridge optimization, not a model or OpenAI service configuration change.

## What changed

- Each of the three durable queue workers (event, media, sender) has its own
  in-memory wake hint. Producers signal only after the durable state commit.
  Workers clear before scanning, drain at most eight work items before a short
  yield, and scan periodically (one second) even without a hint. Retries and
  state written by external CLI processes therefore continue to work. The
  database, not the hint, determines which work is pending.
- Long polling still observes the existing 500 ms success gap and error backoff
  (1/30 s). It avoids polling account state during a future deadline.
- PostgreSQL validates session PID, nonce and advisory-lock ownership together,
  without caching successful checks. Related reads share a guard/transaction;
  SQLite retains its original connection and locking model.
- Commit reply authorization and idempotency in one transaction; do not fetch
  the inbox text, media metadata and reply state merely to check ownership.
  Claim a text send with its latest context before the network call, eliminating
  the separate pre-send transaction. The media preparation/revalidation path
  remains separate.
- Event enqueue has a deterministic rowid tiebreaker. The existing queue cap,
  retry limits, exponential delays, ack/final ordering, uncertain-send behavior,
  TLS/SSRF policy, authentication and single-instance guard remain in force.
  Outbound expiry is still checked on use; periodic cleanup runs every 5 s.
- No schema migration, extra persistent files, network connection pooling,
  higher concurrency settings or changes to the existing secret variables.

## Bounded runtime telemetry

The existing authenticated `get_probe_status` response now also exposes
`latency`: up to 256 recent samples per fixed stage, nearest-rank
P50/P95/P99 in milliseconds plus sample counts. These are process-local,
reset on restart, and contain no IDs, payloads, endpoint URLs or credentials.
No new public endpoint or persistent log is created. This is not a delivery
receipt or an end-to-end trace.

| Stage | Meaning |
|---|---|
| poll_http | Weixin HTTP poll, including intentional idle long-poll wait |
| inbound_commit | Nonempty, newly ingested batch transaction |
| inbound_age_at_event_queue | From upstream creation timestamp to event enqueue commit; includes transit, poll, ingest and clock differences; skip negative ages |
| event_queue_commit | Transaction that queues one or more owner events |
| callback_http | Attempt duration, including DNS/TLS/HTTP and failures |
| callback_outcome_commit | Processing and committing callback outcome |
| mcp_read / mcp_reply | Bridge RPC handling; excludes external Tunnel/model scheduling |
| send_queue_age | Time from reply enqueue mark to send attempt, including backoff, lock and media work |
| weixin_send_http | Upstream send request/response handling, including failures |
| send_outcome_commit | Processing and committing send outcome |

Different stage samples need not represent the same message. Do not sum
percentiles. HTTP 200 on the event callback is transport acceptance only.
Weixin API acceptance is not user delivery confirmation. The time after callback
acceptance up to RPC arrival is owned by OpenAI/Dot scheduling, reasoning and
tool invocation, and cannot be split by this bridge without platform traces.
MCP status access remains through the existing private tunnel.

## Synthetic reproduction

Use a fully isolated, disposable PostgreSQL database on loopback (example name
`bridge_test`), never the production DSN. All fixture messages, users, callback
responses and model waits are synthetic. Every test schema has a random name
and is dropped. There is no real Weixin or OpenAI callback.

```bash
python -m pip install -r requirements-cloud.lock
python -m unittest discover -s probe_tests
python scripts/generate-schema.py --check
# TEST_DATABASE_URL must refer to an isolated local test database.
python scripts/test-postgres.py
git worktree add --detach ../latency-baseline cb11c5114d5ca07b5e2a796ee13234eacf79fcbd
python scripts/latency-benchmark.py --source ../latency-baseline --postgres --rtt-ms 5 --output before.json
python scripts/latency-benchmark.py --postgres --rtt-ms 5 --output after.json
python scripts/pg-resource-check.py
python scripts/latency-resource-check.py --output approximate-limits.json
```

The benchmark invokes the real bridge implementation and the four worker loops
from each revision. It injects 5 ms per DB driver operation, 20 ms per mock
network operation, 50 ms synthetic reasoning, and uses a 250 ms mock long-poll
timeout. The single test sends 24 serial messages with 60–180 ms gaps after
each mock accepted send; stream sends 30 every 200 ms; burst sends 24 at once.
For these small populations P99 is essentially the maximum. Raw timestamps are
synthetic. `accepted_at` and outbox `created_at` are captured at SQL write
initiation; the runner also waits for every committed outcome. The report's
end-to-end statistic is arrival → accepted mark, not device receipt.
DB-operation counts include the instrumentation query and transaction boundaries.
The long-poll, network and model delays are controlled fixtures, not forecasts
of real OpenAI/Weixin latency.

The local resource approximation uses one core, a 256 MiB address-space limit
and a 10 ms/100 ms runnable duty cycle. It pauses I/O waits too: not the same
as a real 0.1 vCPU quota. The cloud CI workflow retains real official-runtime
container startup/health smoke and adds a synthetic benchmark under Docker
`--cpus=0.1 --memory=256m`. CI results must actually be observed before
claiming that exact resource gate passed.

## Dot execution plan (proposal only)

Keep the existing event/subscription and owner authorization. For a newly
delivered event, read the exact message and its reply state once; preserve
the required mirror of the original and any immutable committed slots. Use
one final `reply_weixin_message` for immediately answerable messages. Only
complex research, attachments or execution tasks warrant an advance ack then
a final. Do not repeatedly query status just to wait on an accepted result;
uncertain status must not trigger an automatic blind replay. Do not alter
task instructions, model settings, limits, subscriptions or production
configuration without user authorization.

## Deployment and rollback (not performed by this development branch)

1. Verify production control-plane status, actual deployed SHA, free allowance
   and cost before permitting a rollout. Ensure the current Tunnel is seen
   and bound/poll healthy; a public readyz alone is not sufficient.
2. Run all regressions and actual resource-limited container CI; inspect the
   branch/PR changes. Do not merge into a watched branch or enable automatic
   deployment.
3. Only after explicit user authorization, stop/replace the sole running app
   using the existing Docker configuration and the new reviewed commit.
   Keep 1 replica, 0.1 vCPU, 256 MiB, existing 0.2 vCPU / 256 MiB PostgreSQL,
   same URLs/keys/allowlist/healthcheck. Keep persistent database state; do
   not re-import the old seed or create any additional subscription.
4. Observe readyz, real authenticated MCP status, queue counts, latency
   aggregates and resource limit/oom measurements. User must separately
   authorize and perform any actual Weixin message acceptance test. Report
   both platform scheduling and bridge stages; never infer a device receipt
   from HTTP 200. Confirm the one existing subscription is preserved.
5. If regression, unhealthy tunnel, duplicate or resource pressure,
   stop candidate and confirm its session/worker lock released. Only under
   explicit approval deploy baseline `cb11c51` against the **current**
   PostgreSQL data, preserving all production secrets and state. Never roll
   back the database snapshot to pre-upgrade; never replay an uncertain send.
   Because this feature adds no schema changes, baseline reads the same state.
