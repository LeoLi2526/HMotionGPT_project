"""Manual example and simulated link only. No hardware access."""

import json
from pathlib import Path
import struct
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import experiment_session as session
import pressure_capture as board

# CMCU-05B Chinese manual, 2025-07-01 p.9
EXAMPLE = bytes.fromhex("01 03 12 28 6D 58 B5 22 79 73 6A 7F BB 5A 89 4A 8F 45 AA 37 A8 03 23")


class Link:
    def __init__(self, channels=9, reply=EXAMPLE):
        data = struct.pack(">BBB5H", 1, 3, 10, 1, 8, channels, 3, 0)
        self.config = data + board.crc(data)
        self.reply = reply
        self.sent = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def write(self, data):
        self.sent.append(data)
        self.pending = self.config if len(self.sent) == 1 else self.reply
        return len(data)

    def read(self, size):
        chunk, self.pending = self.pending[:size], self.pending[size:]
        return chunk


class PressureTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.episode = Path(temp.name)
        self.out = self.episode / "pressure_captures" / "P01"
        session.write_new_json(self.episode / "episode.json", {"schema_version": 1})

    def status(self):
        return session.status(SimpleNamespace(episode=self.episode))

    def capture(self, link):
        # Simulate 3 host polls at 5 ms intervals without relying on OS scheduling.
        clock = SimpleNamespace(now=100_000_000)
        def sleep(seconds):
            clock.now += round(seconds * 1e9)
        with patch.object(board.time, "perf_counter_ns", lambda: clock.now), \
                patch.object(board.time, "sleep", sleep):
            return board.record(self.out, lambda: link, 1, 0.015, 200)

    def test_manual_ad(self):
        self.assertEqual(board.request(1, board.AD), bytes.fromhex("01 03 00 09 00 09 55 CE"))
        self.assertEqual(board.decode(EXAMPLE, 1, 9),
                         (10349, 22709, 8825, 29546, 32699, 23177, 19087, 17834, 14248))
        for address, bank in [(0, board.AD), (248, board.CONFIG), (1, (0, 9))]:
            with self.assertRaises(ValueError):
                board.request(address, bank)
        self.assertIsNone(board.settings((1, 8, 9, 9, 0), 1)["configured_hz"])

    def test_log_replay_and_integrity(self):
        link = Link()
        report = self.capture(link)
        self.assertEqual(link.sent, [board.request(1, board.CONFIG)] + [board.request(1, board.AD)] * 3)
        self.assertEqual(report["settings"]["configured_hz"], 200)
        self.assertEqual(report["reply_hz"], 200)
        self.assertIsNone(report["independent_sample_hz"])
        self.assertIsNone(report["device_timestamp"])
        state = self.status()
        self.assertTrue(state["modality_present"]["fingertip_force"])
        self.assertFalse(state["pressure_captures"][0]["finger_map_verified"])
        self.assertFalse(state["hardware_sync_verified"])
        with self.assertRaises(FileExistsError):
            self.capture(Link())
        csv_file = self.out / "ad.csv"
        csv_file.write_bytes(csv_file.read_bytes().replace(b"10349", b"10348"))
        self.assertFalse(self.status()["modality_present"]["fingertip_force"])
        report["ad_sha256"] = session.sha256(csv_file)
        (self.out / "report.json").write_text(json.dumps(report), encoding="utf8")
        with self.assertRaisesRegex(ValueError, "replay mismatch"):
            board.verify_capture(self.out)

    def test_five_channels_and_watchdog(self):
        import marker_watch
        link = Link(channels=5, reply=bytes.fromhex("01030a000400050006000000110b7a"))
        report = self.capture(link)
        self.assertEqual(report["ad_register_count"], 5)
        self.assertEqual(link.sent[1:], [bytes.fromhex("01030009000555cb")] * 3)
        self.assertTrue(board.verify_capture(self.out)["raw_verified"])
        self.assertTrue((self.out / "ad.csv").read_text().splitlines()[0].endswith("ad_ch5"))
        row = json.loads((self.out / "transactions.jsonl").read_text().splitlines()[1])
        self.assertTrue(marker_watch.live_pressure(row))
        row["request_hex"] = board.request(1, board.AD).hex()
        self.assertFalse(marker_watch.live_pressure(row))

    def test_inactive_channels_and_legacy(self):
        self.assertNotIn("fingertip_force", self.status()["modality_present"])
        self.capture(Link(channels=4))
        state = self.status()
        self.assertTrue(state["pressure_captures"][0]["raw_verified"])
        self.assertIn("fingertip_force", state["missing_modalities"])

    def test_stop_on_corruption_and_save(self):
        link = Link(reply=EXAMPLE[:-1] + b"\x00")
        report = self.capture(link)
        self.assertEqual(len(link.sent), 2)
        self.assertFalse(report["complete"])
        self.assertEqual(report["error"], "bad_crc")
        self.assertEqual(report["valid_ad_replies"], 0)
        raw = (self.out / "transactions.jsonl").read_text(encoding="utf8").splitlines()
        self.assertEqual(json.loads(raw[-1])["response_hex"], link.reply.hex())
        self.assertFalse(self.status()["modality_present"]["fingertip_force"])

    def test_wrong_station_exception_and_timeout(self):
        exception = bytes.fromhex("01 83 02")
        with self.assertRaisesRegex(ValueError, "modbus_exception_2"):
            board.decode(exception + board.crc(exception), 1, 9)
        with self.assertRaisesRegex(ValueError, "wrong_address"):
            board.decode(EXAMPLE, 2, 9)
        with self.assertRaisesRegex(ValueError, "bad_function_or_length"):
            board.decode(EXAMPLE, 1, 5)
        report = self.capture(Link(reply=b""))
        self.assertEqual(report["error"], "timeout_or_short")

    def test_port_mismatch_never_opens(self):
        port = SimpleNamespace(device="COM13", vid=1, pid=2)
        ports = SimpleNamespace(comports=lambda: [port])
        with patch.dict(sys.modules, {"serial": SimpleNamespace(),
                                      "serial.tools": SimpleNamespace(list_ports=ports)}):
            with self.assertRaisesRegex(ValueError, "VID:PID"):
                board.checked_serial("COM13", "0001:0003")
