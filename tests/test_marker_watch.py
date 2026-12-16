"""Offline checks for the optional three-stream guard."""
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import marker_watch as mw


class WatchTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.ep = Path(folder.name)
        (self.ep/'dual_run').mkdir()
        (self.ep/'dual_run/request.json').write_text(json.dumps({
            'clock': time.get_clock_info('perf_counter').implementation,
            'origin': {'host_monotonic_ns': 0}, 'requested_seconds': 180}))
        self.watch = mw.Watch(self.ep)

    def test_deadline_and_missing(self):
        self.assertFalse(self.watch.check(mw.NS, True)[0])
        with patch.object(self.watch, 'stale', return_value=[]):
            self.assertFalse(self.watch.check(61*mw.NS, True)[0])
        self.assertIsNone(self.watch.started)

    def test_receipt_gap_latches_and_rejects_partial_lines(self):
        for path, row in [
            ('captures/dual01/source/run/receive_chunks.jsonl',
             {'bytes': 2, 'host_receive_monotonic_ns': mw.NS}),
            ('ring_captures/dual01/raw_frames.jsonl', {'host_monotonic_ns': mw.NS, 'raw_hex': '01'}),
            ('ring_captures/dual01/events.jsonl', {'kind': 'connected'}),
            ('pressure_captures/P001/transactions.jsonl',
             {'register': 9, 'host_monotonic_ns': mw.NS, 'request_hex': '01030009000955ce',
              'response_hex': '010312286d58b52279736a7fbb5a894a8f45aa37a80323'})]:
            p = self.ep/path
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(row)+'\n{"unfinished"')
        with patch.object(mw.ering_protocol, 'decode_frame', return_value={'type': 17, 'flags': 0}):
            self.assertTrue(self.watch.check(mw.NS, True)[0])
            self.assertFalse(self.watch.check(3*mw.NS)[0])
        with patch.object(self.watch, 'stale', return_value=[]):
            self.assertFalse(self.watch.check(4*mw.NS)[0])
        self.assertEqual(self.watch.alarm['host_monotonic_ns'], 3*mw.NS)
