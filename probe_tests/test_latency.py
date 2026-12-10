import json
import unittest

from probe.latency import LatencyWindow, WINDOW


class LatencyTests(unittest.TestCase):
    def test_bounded_fixed_stage_aggregate(self):
        window = LatencyWindow()
        for i in range(WINDOW + 10):
            window.observe('mcp_read', i / 1000)
        window.observe('fixture-private-identifier', 1)
        window.observe('mcp_read', float('nan'))
        window.observe('mcp_read', -1)
        result = window.snapshot()
        self.assertEqual(result['stages']['mcp_read'], {
            'n': WINDOW, 'p50_ms': 137.0, 'p95_ms': 253.0, 'p99_ms': 263.0})
        self.assertNotIn('fixture-private-identifier', json.dumps(result))
        self.assertEqual(result['scope'], 'current_process')
