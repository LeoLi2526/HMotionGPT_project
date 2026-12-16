"""Offline replay checks. The optional local T005 fixture is only opened for reading."""
import json
import sys
import tempfile
import threading
import time
import tkinter as tk
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import four_replay as replay

T005 = ROOT / "data/episodes/DEVICECHECK/20261216_TRI/T005"
ORIGIN = 1234567890123


class Fixtures(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.put("dual_run/request.json", {"clock":"sim", "origin": {"host_monotonic_ns": ORIGIN}})
        self.put("captures/dual01/source/test/metadata.json", {"clock":"sim"})
        self.put("ring_captures/dual01/capture.json", {"metadata":{"clock":"sim"}})
        self.put("pressure_captures/P001/report.json", {"clock":"sim","settings":{"enabled_channels":9}})

    def put(self, path, content):
        file = self.root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf8")

    def read(self, camera=None):
        return replay._read(self.root, camera, threading.Event())

    def signals(self):
        for name, (_, path, clock, columns) in replay.SOURCES.items():
            data = ["row_index,receipt_index,sample_index," + clock + "," + ",".join(columns)]
            for i, t in enumerate((10, 15, 20, 25, 300)):
                data.append(f"{i},1,{i},{ORIGIN+t*1000000}," + ",".join([str(i)]*len(columns)))
            self.put(path, "\n".join(data))

    def camera(self, name, paired=False):
        import av
        folder = "attachments/camera/" + name
        self.put(folder + "/attachment.json", {"raw_file": "clip.mp4"})
        path = self.root / folder / "clip.mp4"
        with av.open(str(path), mode="w") as out:
            stream = out.add_stream("mpeg4", rate=50)
            stream.codec_context.width, stream.codec_context.height = 64, 48
            for i in range(6):
                frame = av.VideoFrame(64, 48, "rgb24")
                plane = frame.planes[0]
                plane.update(bytes([i*40])*plane.buffer_size)
                for packet in stream.encode(frame):
                    out.mux(packet)
            for packet in stream.encode():
                out.mux(packet)
        with av.open(str(path)) as movie:
            pts = [f.pts for f in movie.decode(video=0)]
        base = "camera_derived/" + name
        import hashlib
        self.put("markers.jsonl","fixture")
        self.put(base + "/report.json", {"frames": 6, "marker_sha256":hashlib.sha256(b'fixture').hexdigest(),
                                         "mapping": {"clock":"sim",
            "status": "display_proxy_only" if paired else "unpaired"}})
        data = ["frame_index,pts,video_relative_ns,pc_monotonic_proxy_ns"]
        for i, p in enumerate(pts):
            t = i*20000000
            pc = ORIGIN+t if i in (1, 2, 4) else ""
            data.append(f"{i},{p},{t},{pc}")
        self.put(base + "/frames.csv", "\n".join(data))


class DataTests(Fixtures):
    def test_paired_ascii_receipts_keep_times_and_real_breaks(self):
        _, path, clock, columns = replay.SOURCES["emg"]
        data = ["row_index,column_count,clock_segment," + clock + "," + ",".join(columns)]
        ms = [0, 3, 30, 33, 60, 63, 90, 93, 120, 123, 300, 303, 330, 333]
        for i, t in enumerate(ms):
            data.append(f"{i},8,{int(i>=12)},{ORIGIN+t*1000000}," + ",".join([str(i)]*8))
        self.put(path, "\n".join(data))
        track = self.read()[0]["emg"]
        self.assertEqual(track.times, [t*1000000 for t in ms])
        self.assertEqual(track.breaks, {10, 12})
        self.assertEqual(track.current(20000000), (1,)*8)
        self.assertIsNone(track.current(180000000))
        self.assertIsNone(track.current(315000000))
        self.assertEqual(replay._display_gap(track.times), 7500000)

    def test_unknown_origin_or_clock_cannot_share_axis(self):
        self.signals()
        self.put("ring_captures/dual01/capture.json", {})
        self.assertNotIn("ring",self.read()[0])
        self.put("dual_run/request.json",{"clock":"sim"})
        self.assertFalse(self.read()[0])

    def test_changed_log_and_pressure_order(self):
        self.camera("v",True)
        self.put("markers.jsonl","different markers")
        self.assertFalse(self.read("v")[2].mapped)
        self.put("workstation.json",dict(finger_channels=[2,4,6,8,9]))
        self.put("pressure_captures/P001/ad.csv",
                 "host_monotonic_ns,"+",".join(f"ad_ch{i}" for i in range(1,10))+
                 f"\n{ORIGIN},1,2,3,4,5,6,7,8,9\n")
        self.assertEqual(self.read()[0]["pressure"].rows,[(2,4,6,8,9)])
        self.put("pressure_captures/P001/report.json",dict(clock='sim', settings=dict(enabled_channels=5)))
        self.assertNotIn("pressure",self.read()[0])
        self.put("pressure_captures/P001/report.json",dict(clock='other'))
        self.assertNotIn("pressure",self.read()[0])

    def test_pc_map_and_partial_fallback(self):
        self.signals()
        base = "dual_derived/dual01/pc_map/"
        self.put(base+"mapping.json", {"clock":"sim","origin_ns": ORIGIN, "status": "estimated"})
        self.put(base+"emg.csv", "row_index,pc_packet_proxy_ns,nominal_from_first_ns\n" +
                 "".join(f"{i},1000000,{i*2000000}\n" for i in range(5)))
        self.put(base+"ring.csv", "receipt_index,sample_index,pc_relative_proxy_ns\n" +
                 "".join(f"1,{i},{i*5000000}\n" for i in range(5)))
        tracks, errors, video, origin = self.read()
        self.assertEqual(errors, {})
        self.assertIsNone(video)
        self.assertEqual(origin, ORIGIN)
        self.assertEqual(tracks["emg"].times[1], 3000000)
        self.put(base+"mapping.json", {"clock":"other","origin_ns": ORIGIN,"status":"estimated"})
        self.assertIn("接收代理",self.read()[0]["emg"].source)
        (self.root/base/"mapping.json").unlink()
        self.assertIn("接收代理",self.read()[0]["ring"].source)
        self.put(base+"mapping.json", {"clock":"sim","origin_ns": ORIGIN,"status":"estimated"})
        self.assertEqual(tracks["ring"].times[1], 5000000)
        self.assertIn("接收代理", tracks["pressure"].source)
        self.assertIn(4, tracks["pressure"].breaks)
        self.assertIsNone(tracks["pressure"].current(80000000))
        self.put(base+"ring.csv", "receipt_index,sample_index,pc_relative_proxy_ns\n1,0,0\n")
        self.assertIn("接收代理", self.read()[0]["ring"].source)
        self.put(base+"mapping.json", {"origin_ns": 42, "status": "estimated"})
        self.assertEqual(self.read()[0]["emg"].times[1], 15000000)

    def test_camera_choice_and_gaps(self):
        self.camera("a")
        self.camera("b", True)
        video = self.read()[2]
        self.assertEqual(video.name, "b")
        self.assertEqual(video.index(20000000), 1)
        for t in (0, 19999999, 60000000, 80000001):
            self.assertIsNone(video.index(t))
        self.assertEqual(video.index(60000000, True), 3)
        self.assertFalse(video.continuous(2, 4, False))
        self.assertTrue(video.continuous(2, 4, True))
        self.assertFalse(self.read("a")[2].mapped)
        self.put("dual_run/request.json", {})
        self.assertFalse(self.read("b")[2].mapped)


class TkTests(Fixtures):
    @classmethod
    def setUpClass(cls):
        # One Tcl interpreter, as in the desktop shell. Only replace the child frame.
        try:
            cls.tk = tk.Tk()
        except tk.TclError as exc:
            raise unittest.SkipTest(str(exc))
        cls.addClassCleanup(cls.tk.destroy)
        cls.tk.geometry("960x570+10000+10000")

    def setUp(self):
        super().setUp()
        self.widget = replay.Replay(self.tk)
        self.addCleanup(self.widget.destroy)
        self.widget.pack(fill="both", expand=True)
        self.tk.update()

    def until(self, condition):
        deadline = time.monotonic()+15
        while not condition():
            self.tk.update()
            if time.monotonic() > deadline:
                self.fail(self.widget.status["text"]+" / "+self.widget.screen["text"])
            time.sleep(.005)

    def test_independent_play_and_reload(self):
        self.signals()
        self.camera("single")
        w = self.widget
        w.load(self.root)
        self.until(lambda: w._ready)
        self.assertFalse(w.independent)
        self.assertIsNone(w._photo)
        w.mode.invoke()
        self.until(lambda: w._photo is not None)
        first = w._photo.get(10, 10)
        w._step(1)
        self.until(lambda: w._shown and w._shown[0] == 1)
        self.assertGreater(w._photo.get(10, 10)[0], first[0])
        w._speed()
        w._toggle()
        self.until(lambda: not w.playing)
        self.assertEqual(w.pos, w.end)
        worker = w._thread
        w.close()
        worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertIsNone(w._after)
        w.load(self.root)
        w.load(self.root/"empty")
        self.until(lambda: w._ready)
        self.assertIsNone(w.video)
        self.assertFalse(w.tracks)
        self.assertIsNone(w._photo)

    def test_cancel_during_load(self):
        entered = threading.Event()

        def wait_for_close(root, camera, stop):
            entered.set()
            stop.wait(3)

        w = self.widget
        with patch.object(replay, "_read", wait_for_close):
            w.load(self.root)
            self.until(entered.is_set)
            worker = w._thread
            w.close()
            w.close()
            worker.join(1)
            self.assertFalse(worker.is_alive())
        self.signals()
        w.load(self.root)
        self.until(lambda: w._ready)
        self.assertEqual(len(w.tracks), 3)
        self.assertIsNone(w.video)

    @unittest.skipUnless((T005/"attachments/camera/nano01/raw.mp4").is_file(), "local T005 absent")
    def test_t005_read_only(self):
        w = self.widget
        w.load(T005)
        self.assertFalse(w._ready)
        self.until(lambda: w._photo is not None)
        self.assertEqual((w._shown[0], w.pos), (133, 48705665764))
        self.assertEqual(len(w.video.mapped), 2013)
        self.assertEqual({k: len(v.rows) for k, v in w.tracks.items()},
                         {"emg": 168310, "ring": 12030, "pressure": 66983})
        self.assertTrue(w.tracks["ring"].breaks)
        self.assertGreater(w._photo.width(), 300)
        w._step(1)
        self.until(lambda: w._shown and w._shown[0] == 134)
        w._seek(w.video.mapped[-1]+1)
        self.assertIsNone(w._photo)
        w._seek(w.video.mapped[-1])
        self.until(lambda: w._shown and w._shown[0] == w.video.indices[-1])
        w._jump()
        self.until(lambda: w._shown and w._shown[0] == 133)
        w._toggle()
        self.until(lambda: w._shown and w._shown[0] > 133)
        w._toggle()
        self.assertFalse(w.playing)


if __name__ == "__main__":
    unittest.main()
