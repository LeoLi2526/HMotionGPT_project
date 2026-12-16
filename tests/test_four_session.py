import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import four_session as mod


def form():
    return dict(
        subject="P001",
        session="S1",
        trial="T001",
        consent=True,
        consent_scope="test",
        task="cup",
        address=":".join(["00"] * 6),
        port="COM1",
        force="COM2",
        seconds="300",
        wear_side="right",
        ring_mount="unworn",
        ring_hand="unknown",
        ring_finger="unknown",
        ring_fit="unknown",
        ring_orientation="",
        ring_power="unknown",
        purpose="engineering",
        notes="",
        channels="",
    )


class Sessions(unittest.TestCase):
    def test_changed_worker_does_not_create_trial(self):
        with patch.object(mod, "_capture_versions", return_value=("new",)):
            with self.assertRaisesRegex(ValueError, "已更新"):
                mod.prepare(self.root, dict(self.f, trial="T002"))
        self.assertFalse((self.ep.parent/"T002").exists())

    def test_review_preserves_failures_and_checks_current_five_channel_data(self):
        from test_pressure_capture import Link
        folder = self.ep / "pressure_captures/P001"
        link = Link(channels=5, reply=bytes.fromhex("01030a000400050006000000110b7a"))
        mod.pressure_capture.record(folder, lambda: link, 1, 0.015, 200)
        issues = ["other", "压力原始记录未通过校验"]
        revised = mod.review_messages(self.ep, issues)
        self.assertEqual(revised[0], "other")
        self.assertIn("重新校验通过", revised[1])
        self.assertEqual(issues[1], "压力原始记录未通过校验")
        with (folder/"ad.csv").open("a") as f:
            f.write("corruption\n")
        self.assertEqual(mod.review_messages(self.ep, issues), issues)

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.f = form()
        self.ep = mod.prepare(self.root, self.f)

    def test_saved_gaps_and_receipt_index(self):
        folder = self.ep / "pressure_captures/P001"
        folder.mkdir(parents=True)
        mod.write(
            folder / "report.json", dict(longest_gap_ns=2_500_000_000, settings=dict(enabled_channels=9))
        )
        self.assertTrue(mod.pressure_issues(self.ep))
        idx = self.ep / "receipt.jsonl"
        idx.write_bytes(b"one")
        metadata = dict(receive_chunks_sha256=mod.session.sha256(idx))
        idx.write_bytes(b"two")
        with self.assertRaises(ValueError):
            mod.session.verify_chunks(idx, metadata)

    def test_registry(self):
        self.assertEqual(mod.next_trial(self.ep.parent), "T002")
        with self.assertRaises(FileExistsError):
            mod.prepare(self.root, self.f)
        with self.assertRaises(ValueError):
            mod.register(self.root, "../bad")
        mod.register(self.root, "P002")
        visit = mod.register(self.root, "P002", "S1")
        self.assertEqual(mod.next_trial(visit), "T001")
        mod.prepare(self.root, dict(self.f, subject="P002"))
        self.assertEqual(len(list(mod.trials(self.root))), 2)
        self.assertEqual(mod.read(self.ep / "workstation.json")["ring_mount"], "unworn")

    def test_validate(self):
        ids = {"臂环": ["COM1"], "压力": ["COM2"]}
        mod.check_form(self.f, ids)
        for override in [
            dict(consent=False),
            dict(port="COM2"),
            dict(purpose="pilot"),
            dict(channels="1,1,2,3,4"),
            dict(seconds="10"),
            dict(ring_hand="left"),
        ]:
            with self.assertRaises(ValueError):
                mod.check_form(dict(self.f, **override), ids)
        for key, cmd in mod.commands(self.ep, self.f).items():
            self.assertIn(str(self.ep), cmd)
            if key != "压力":
                mod.session.parser().parse_args(cmd[cmd.index("_worker") + 1 :])

    def test_lock_stop_alarm(self):
        with mod.exclusive(self.root):
            with self.assertRaises(RuntimeError):
                with mod.exclusive(self.root):
                    self.fail()
        run = mod.Run(self.ep)
        with patch.object(run.watch, "stale", side_effect=[[], ["戒指"], []]):
            run.tick()
            self.assertFalse(run.alarm)
            run.tick()
            run.tick()
            self.assertTrue(run.alarm["repeat_required"])
        run.stop()
        run.stop()
        self.assertTrue(run.stop_file.exists())

    def test_archive_without_pair(self):
        src = self.root / "test.mp4"
        src.write_bytes(b"inert")
        with patch.object(
            mod.nano_sync, "analyze", return_value={"sha256": mod.session.sha256(src)}
        ) as m:
            first, _ = mod.import_video(self.ep, src)
            self.assertIsNone(m.call_args.args[2])
            second, _ = mod.import_video(self.ep, src)
        self.assertNotEqual(first, second)
        self.assertEqual(len(mod.cameras(self.ep)), 2)
        self.assertTrue(mod.audit(self.ep)["camera"])
        self.assertFalse(mod.audit(self.ep)["ring"])
