"""No hardware or system pairing changes."""
import asyncio
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from ering_reconnect import LiveWindow
import ering_capture


def frame(start, gen=4):
    return dict(type=17, flags=0, capture_id=gen, sequence=1, sample_config_id=6,
                decoded=dict(first_sample_us=start, count=15, period_us=5000))


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.events = []
        recorder = Mock()
        recorder.event.side_effect = lambda kind, **d: self.events.append(dict(kind=kind, **d))
        self.w = LiveWindow(recorder, 30, 3)

    async def test_reconnect_logs_host_and_device_times_separately(self):
        async def connect(w):
            if w.attempt == 1:
                raise TimeoutError()
            w.start_live()
            if w.attempt == 2:
                w.received(frame(0), 100)
                raise ConnectionError("lost")
            w.received(frame(9000000), 7000000100)

        with patch("ering_reconnect.asyncio.sleep", new_callable=AsyncMock):
            await self.w.run(connect, (TimeoutError, ConnectionError))
        self.assertEqual(self.w.segment, 2)
        boundary, = [e for e in self.events if e["kind"] == "imu_boundary"]
        self.assertEqual(boundary["host_receive_interval_s"], 7)
        self.assertEqual(boundary["nominal_boundary_delta_us"], 8925000)
        self.assertTrue(boundary["reconnected"])
        self.assertIsNone(boundary["missing_samples"])

    async def test_jitter_reset_and_replay(self):
        w = self.w
        w.start_live()
        w.received(frame(0), 1)
        w.received(frame(75032), 2)
        w.received(dict(frame(900000), flags=2), 3)
        self.assertEqual(w.gaps, 0)
        w.received(frame(0, gen=5), 4)
        self.assertIsNone(self.events[-1]["nominal_boundary_delta_us"])
        w.received(dict(type=19, decoded=dict(reason=3, stream_id=0), capture_id=5), 5)
        self.assertEqual(self.events[-1]["kind"], "device_gap")

    async def test_missing_live_data_triggers_timeout(self):
        async def silent(_):
            self.w.last_live -= 5
        link = Mock(observe=silent)
        with self.assertRaises(ConnectionError):
            await self.w.observe(link)

    async def test_bounded_no_retry_protocol_failure_or_cancel(self):
        with patch("ering_reconnect.asyncio.sleep", new_callable=AsyncMock):
            attempt = AsyncMock(side_effect=ConnectionError())
            with self.assertRaises(ConnectionError):
                await self.w.run(attempt, (ConnectionError,))
            self.assertEqual(attempt.await_count, 4)
            for exc in (ValueError, asyncio.CancelledError):
                attempt = AsyncMock(side_effect=exc())
                with self.assertRaises(exc):
                    await self.w.run(attempt, (ConnectionError,))
                self.assertEqual(attempt.await_count, 1)

    async def test_replay_never_implicitly_retried(self):
        with self.assertRaises(ValueError):
            await ering_capture.capture("unused", "synthetic", 2, replay_pages=1, retries=1)
