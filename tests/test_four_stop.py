"""Offline operator-stop tests using the existing synthetic transports."""
import asyncio
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from test_ering_capture import FakeClient, imu
from test_pressure_capture import Link
from test_sichiray_capture import FakePort
import ering_capture as ring
import ering_store
import experiment_session as session
import pressure_capture as pressure
import sichiray_capture as arm


class StopTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.flag = self.root / "operator.stop"
        self.enterContext(patch.dict(os.environ, HMOTION_STOP_FILE=str(self.flag)))

    def test_throttled_and_latched(self):
        stop = arm.OperatorStop.from_env()
        with patch.object(Path, "is_file", side_effect=[False, True]) as probe, \
                patch.object(time, "perf_counter_ns", return_value=0) as clock:
            for _ in range(1000):
                self.assertFalse(stop.requested())
            clock.return_value = 50_000_000
            self.assertTrue(stop.requested())
            clock.return_value *= 2
            self.assertTrue(stop.requested())
            self.assertEqual(probe.call_count, 2)

    def record_arm(self, data):
        session.write_new_json(self.root / "episode.json", {"schema_version": 1})
        port = FakePort([data[:9], data[9:]])
        read = port.read
        def receive(n):
            chunk = read(n)
            if not port.pieces:
                self.flag.touch()
                time.sleep(0.055)
            return chunk
        port.read = receive
        serial = SimpleNamespace(serial_for_url=lambda *a, **kw: port, SerialException=OSError,
                                 EIGHTBITS=8, PARITY_NONE="N", STOPBITS_ONE=1)
        args = SimpleNamespace(episode=self.root, capture_id="dual01", port="COM1", baud=115200,
                               seconds=5, derive_id="decode")
        with patch.object(arm, "require_serial", return_value=serial):
            result = session.capture(args)
        self.assertFalse(port.is_open)
        source, meta, saved = session.capture_source(self.root, args.capture_id)
        self.assertEqual(result, saved)
        self.assertTrue(result["operator_stop"])
        self.assertTrue(0 < result["actual_seconds"] < 1)
        self.assertEqual(result["actual_seconds"], meta["actual_seconds"])
        self.assertEqual((source / "serial_raw.bin").read_bytes(), data)
        self.assertEqual(session.sha256(source / "receive_chunks.jsonl"), meta["receive_chunks_sha256"])
        return args, result

    def test_arm_last_read_preserved_and_decodable(self):
        packets = b"".join(b"\xaa\xaa\x5f" + t.to_bytes(4, "big") + bytes(90) + b"\x55"
                           for t in (0, 20, 40))
        args, result = self.record_arm(packets)
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(session.derive(args)["valid_rows"], 30)

    def test_partial_arm_not_success(self):
        _, result = self.record_arm(b"fragment")
        self.assertEqual(result["exit_code"], 1)
        self.assertIn("No complete", result["error"])

    def test_pressure_finishes_exchange_and_replays(self):
        out = self.root / "P001"
        link = Link()
        write = link.write
        def send(data):
            if len(link.sent) == 4:
                self.flag.touch()
            return write(data)
        link.write = send
        report = pressure.record(out, lambda: link, 1, 5, 200)
        self.assertTrue(report["complete"] and report["operator_stop"])
        self.assertTrue(0 < report["actual_seconds"] < 1)
        self.assertEqual(pressure.verify_capture(out)["valid_ad_replies"], len(link.sent) - 1)
        self.assertGreaterEqual(report["valid_ad_replies"], 4)

    def test_pressure_error_cannot_become_success(self):
        class Corrupt(Link):
            def write(inner, data):
                if len(inner.sent) == 2:
                    self.flag.touch()
                    inner.reply = bytes(23)
                return super().write(data)
        report = pressure.record(self.root / "P001", Corrupt, 1, 5, 200)
        self.assertFalse(report["complete"])
        self.assertEqual(report["valid_ad_replies"], 1)
        self.assertEqual(report["error"], "bad_crc")

    def test_prestop_no_pressure_io(self):
        self.flag.touch()
        report = pressure.record(self.root / "P001", lambda: self.fail("opened port"), 1, 5, 1)
        self.assertTrue(report["operator_stop"])
        self.assertFalse(report["complete"])
        self.assertEqual(report["actual_seconds"], 0)

    async def record_ring(self, client=None, retries=3, scan=None):
        out = self.root / f"ring{retries}"
        if client:
            emit = client.write_gatt_char
            async def send(*args, **kwargs):
                await emit(*args, **kwargs)
                if client.requests == [1, 2, 3, 5, 0x30, 4]:
                    asyncio.get_running_loop().call_later(0.06, self.flag.touch)
            client.write_gatt_char = send
        scanner = SimpleNamespace(find_device_by_address=AsyncMock(side_effect=scan, return_value="fake"))
        transport = AsyncMock()
        transport.__aenter__.return_value = client
        with patch.object(ring, "software_identity", return_value={}), \
                patch.object(ring, "bleak_types", return_value=(lambda *a, **kw: transport, scanner)):
            report = await asyncio.wait_for(ring.capture(out, "fake", 10, retries=retries), 2)
        self.assertTrue(ering_store.verify_capture(out)["raw_verified"])
        self.assertEqual(report["metadata"], session.read_json(out / "capture.json")["metadata"])
        self.assertTrue(report["metadata"]["operator_stop"])
        return report

    async def test_ring_stop_runs_live_off_final_sync_and_unsubscribe(self):
        for retries in (0, 3):
            with self.subTest(retries=retries):
                client = FakeClient()
                report = await self.record_ring(client, retries)
                self.assertEqual(report["exit_code"], 0, report["error"])
                self.assertEqual(report["live_imu_samples"], 1)
                self.assertTrue(0 < report["metadata"]["actual_seconds"] < 1)
                self.assertEqual(client.requests[-4:], [4, 2, 5, 0x30])
                self.assertTrue(client.stopped)
                self.flag.unlink()

    async def test_ring_zero_live_batches(self):
        class Silent(FakeClient):
            def emit(self, raw):
                if raw[3] != 0x11:
                    super().emit(raw)
        client = Silent()
        report = await self.record_ring(client)
        self.assertEqual(report["exit_code"], 1)
        self.assertEqual(report["live_imu_samples"], 0)
        self.assertTrue(client.stopped)

    async def test_stop_during_discovery_cancels_scan(self):
        cancelled = asyncio.Event()
        async def scan(*a, **kw):
            self.flag.touch()
            try:
                await asyncio.sleep(30)
            finally:
                cancelled.set()
        report = await self.record_ring(scan=scan)
        self.assertTrue(cancelled.is_set())
        self.assertEqual(report["exit_code"], 1)
        self.assertEqual(report["metadata"]["actual_seconds"], 0)

    async def test_stop_during_backoff_preserves_link_failure(self):
        async def scan(*a, **kw):
            asyncio.get_running_loop().call_later(0.05, self.flag.touch)
            raise ConnectionError("lost")
        report = await self.record_ring(scan=scan)
        self.assertIn("lost", report["error"])
        self.assertEqual(report["metadata"]["recovery"]["attempts"], 1)

    async def test_stop_during_reconnect_does_not_pass_on_prior_samples(self):
        async def connect(window):
            if window.attempt == 1:
                window.start_live()
                window.received(ring.protocol.decode_frame(imu()), time.perf_counter_ns())
                raise ConnectionError("dropped during live")
            window.stage = "connect"
            self.flag.touch()
            await asyncio.sleep(30)
        events = []
        recorder = SimpleNamespace(event=lambda kind, **kw: events.append(kind))
        window = ring.LiveWindow(recorder, 10, 3)
        with self.assertRaisesRegex(RuntimeError, "during BLE connect"):
            await asyncio.wait_for(window.run(connect, (ConnectionError,)), 3)
        self.assertTrue(window.stop.triggered)
        self.assertEqual(window.segment, 1)
        self.assertIn("link_failure", events)
        self.assertNotIn("window_closed", events)

    async def test_closing_error_wins_over_stop(self):
        class Faulty(FakeClient):
            async def stop_notify(self, uuid):
                self.emit_bad_crc(imu(4))
        report = await self.record_ring(Faulty())
        self.assertEqual(report["exit_code"], 1)
        self.assertEqual(report["invalid_frames"], 1)
