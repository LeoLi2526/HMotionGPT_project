"""Synthetic screen transitions. No claim about physical latency."""
import csv
import importlib.util
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import nano_sync as sync


def fixture():
    start = 23_000_000_000
    edges = [510, 830, 1330, 1980, 2760, 3200, 9510, 10160, 10940, 11260, 11760, 12200]
    events = [{"group": i//6, "edge": i % 6, "clock": "simulated",
               "host_monotonic_ns": start + t * 1_000_000} for i, t in enumerate(edges)]
    frames = [(i, i*20_000_000, 20_000_000, 230 if sum(t <= i*20 for t in edges) % 2 else 20)
              for i in range(640)]
    return start, events, frames


class OpticalTest(unittest.TestCase):
    def test_estimate_and_holdout(self):
        start, events, frames = fixture()
        result = sync.match(frames, events)
        self.assertLessEqual(abs(result["pc_at_video_zero_ns"] - start), 10_000_000)
        self.assertFalse(result["absolute_latency_verified"])
        events[2]["host_monotonic_ns"] += 15_000_000
        altered = sync.match(frames, events)
        self.assertEqual(altered["scale"], result["scale"])
        self.assertEqual(altered["held_out_rising_residual_ns"][0]
                         - result["held_out_rising_residual_ns"][0], 15_000_000)
        events[2]["host_monotonic_ns"] += 60_000_000
        with self.assertRaises(ValueError):
            sync.match(frames, events)

    def test_reject_missing_or_ambiguous(self):
        _, events, frames = fixture()
        for subset, log in [(frames[:300], events), (frames, events[:6]),
                            (frames + frames, events)]:
            with self.assertRaises(ValueError):
                sync.match(subset, log)

    @unittest.skipUnless(importlib.util.find_spec("av"), "optional PyAV")
    def test_video_and_unpaired_csv(self):
        import av
        _, events, frames = fixture()
        with TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / "fixture.mp4"
            with av.open(str(path), "w") as movie:
                stream = movie.add_stream("mpeg4", rate=50)
                stream.codec_context.width, stream.codec_context.height = 96, 64
                for index, _, _, brightness in frames:
                    frame = av.VideoFrame(96, 64, "yuv420p")
                    frame.pts = index
                    for k, plane in enumerate(frame.planes):
                        plane.update(bytes([brightness if not k else 128]) * plane.buffer_size)
                    movie.mux(stream.encode(frame))
                movie.mux(stream.encode())
            log = root / "log.jsonl"
            log.write_text("".join(json.dumps(e) + "\n" for e in events))
            for name, source in [("paired", log), ("unpaired", None)]:
                report = sync.analyze(path, root / name, source)
                self.assertEqual(report["frames"], 640)
                self.assertEqual(report["max_step_ns"], 20_000_000)
                with (root / name / "frames.csv").open() as data:
                    rows = list(csv.DictReader(data))
                self.assertFalse(rows[0]["pc_monotonic_proxy_ns"])
                self.assertFalse(rows[-1]["pc_monotonic_proxy_ns"])
                self.assertEqual(bool(rows[300]["pc_monotonic_proxy_ns"]), source is not None)
            log.write_text("")
            self.assertEqual(sync.analyze(path, root / "bad", log)["mapping"]["status"], "rejected")
