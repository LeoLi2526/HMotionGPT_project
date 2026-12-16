"""Smoke tests for the shell, with no hardware or visible flashes."""

import json
import sys
import tempfile
import time
import tkinter as tk
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import four_modal as ui
from test_four_session import form


class DesktopTests(unittest.TestCase):
    def setUp(self):
        self.storage = Path(self.enterContext(tempfile.TemporaryDirectory()))
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(str(exc))
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        self.enterContext(
            patch.object(ui.fs, "serial_ports", return_value={"臂环": ["COM1"], "压力": ["COM2"]})
        )
        self.enterContext(patch.object(ui.fs, "ring_default", return_value=form()["address"]))
        self.app = ui.App(self.root, self.storage)
        self.root.update()

    def test_history_busy_and_retry(self):
        a = self.app
        e1 = ui.fs.prepare(self.storage, form())
        e2 = ui.fs.prepare(self.storage, dict(form(), subject="P002"))
        a.selected = e1
        a.page(1)
        self.root.update()
        a.freeze(True)
        a.tree.selection_set(next(k for k, v in a.rows.items() if v == e2))
        self.root.update()
        self.assertEqual(a.selected, e1)
        self.assertEqual(a.rows[a.tree.selection()[0]], e1)
        a.freeze(False)
        a.continue_visit(True)
        self.assertEqual(a.get("subject"), "P001")
        self.assertEqual(a.get("trial"), "T002")
        self.assertFalse(a.consent.get())
        self.assertEqual(a.retry, "P001/S1/T001")
        a.new_visit()
        self.assertIsNone(a.retry)

    def test_control_flow(self):
        a = self.app
        a.vars["subject"].set("P001")
        a.changed("subject")
        a.vars["task"].set("bench")
        a.vars["consent_scope"].set("engineering")
        a.consent.set(True)

        def fake(run, f):
            while not run.stop_file.exists() and time.perf_counter_ns() - run.watch.start < 5e9:
                time.sleep(0.02)
            return {"engineering_capture_ok": False}

        with patch.object(ui.fs.Run, "acquire", fake), patch.object(
            ui.fs.marker_watch.Watch, "stale", return_value=[]
        ):
            a.start()
            ep = a.run.ep
            a.monitor()
            a.event()
            self.assertEqual(len(list((ep / "events").glob("*.json"))), 1)
            a.run.warn("test")
            a.monitor()
            self.assertTrue(a.alarmed)
            with patch.object(ui.messagebox, "askyesno", return_value=True):
                a.stop()
            start = time.monotonic()
            while a.run and time.monotonic() - start < 3:
                self.root.update()
                time.sleep(0.025)
            self.assertIsNone(a.run)
            self.assertEqual(a.selected, ep)
            self.assertFalse(a.busy)
            self.assertFalse(a.consent.get())
            self.assertTrue((ep / "dual_run/stop.json").exists())

    def test_trigger_only_interruption(self):
        from unittest.mock import Mock
        a = self.app
        ep = ui.fs.prepare(self.storage, form())
        a.run = ui.fs.Run(ep)
        a.groups = 0
        a.flashing = False
        a.flash_title = Mock()
        with patch.object(a.run.watch, "stale", side_effect=[[], ["戒指"], []]):
            a.run.tick()
            a.trigger()
            a.run.tick()
        self.assertTrue(a.run.alarm["repeat_required"])
        self.assertTrue((ep / "markers.alarm.json").exists())
        self.assertFalse((ep / "markers.jsonl").exists())
        a.run = None

    def test_both_marker_trains_without_display(self):
        from unittest.mock import Mock

        a = self.app
        ep = ui.fs.prepare(self.storage, form())
        a.run = ui.fs.Run(ep)
        a.groups = 0
        a.flashing = False
        a.flash = a.flash_title = a.patch = Mock()
        calls = []

        def schedule(ms, fn, *args):
            calls.append(ms)
            if args:
                fn(*args)

        a.flash.after.side_effect = schedule
        with patch.object(a.run.watch, "stale", return_value=[]):
            a.trigger()
            a.trigger()
            a.trigger()
        events = [json.loads(row) for row in (ep / "markers.jsonl").read_text().splitlines()]
        self.assertEqual(
            [(e["group"], e["edge"]) for e in events], [(g, i) for g in range(2) for i in range(6)]
        )
        self.assertEqual(calls, [850, 320, 500, 650, 780, 440, 1200, 850, 650, 780, 320, 500, 440])
        self.assertEqual(a.groups, 2)
        a.flash = a.run = None
