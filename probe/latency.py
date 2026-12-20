"""Private in-process latency summaries. No message IDs, text, URLs or secrets."""
from collections import deque
from math import ceil, isfinite
from threading import Lock

STAGES = (
    'poll_http', 'inbound_commit', 'inbound_age_at_event_queue',
    'event_queue_commit', 'callback_http', 'callback_outcome_commit',
    'mcp_read', 'mcp_reply', 'send_queue_age', 'weixin_send_http',
    'send_outcome_commit', 'send_first_attempt_age', 'send_retry_age',
)
WINDOW = 256


class LatencyWindow:
    def __init__(self):
        self._lock = Lock()
        self._samples = {name: deque(maxlen=WINDOW) for name in STAGES}

    def observe(self, stage, seconds):
        if stage not in self._samples or not isfinite(seconds) or seconds < 0:
            return
        with self._lock:
            self._samples[stage].append(seconds * 1000)

    def snapshot(self):
        with self._lock:
            samples = {name: tuple(values) for name, values in self._samples.items()}
        result = {}
        for name, values in samples.items():
            if values:
                ordered = sorted(values)
                result[name] = {'n': len(ordered), **{
                    key: round(ordered[ceil(p * len(ordered)) - 1], 3)
                    for key, p in [('p50_ms', .5), ('p95_ms', .95), ('p99_ms', .99)]}}
        return {'window_per_stage': WINDOW, 'scope': 'current_process', 'stages': result}
