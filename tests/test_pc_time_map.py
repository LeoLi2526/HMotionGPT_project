"""Synthetic checks only. No connected devices required."""
import math
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import pc_time_map as pc
import sichiray_hex as hx
from check_shared_motion import compare, series


def packet(tick):
    return bytes.fromhex("aaaa5f") + tick.to_bytes(4, "big") + bytes(range(9)) + bytes(range(80)) + b"PU"


class PCMapTests(unittest.TestCase):
    def test_decode_fragments_and_packet_gap(self):
        data = b"xx" + b"".join(packet(i) for i in [100,120,140,180]) + b"z"
        frames = hx.packets(data)
        self.assertTrue(hx.recognized(frames))
        self.assertFalse(hx.recognized(hx.packets(b"2000 2000\n" * 42)))
        chunks = [dict(host_receive_monotonic_ns=n,host_receive_utc_ns=n+20) for n in (10,11)]
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp)
            bad, parts, count = hx.decode(data, frames, chunks,[0,101],out)
            self.assertEqual((len(bad),len(parts),count),(1,2,2))
            self.assertEqual(bad[0]["tick_delta"],40)
            rows = list(pc.read_csv(out/"rows.csv"))
            self.assertEqual(len(rows),40)
            self.assertEqual(rows[9]["value_8"],"79")
            self.assertEqual(rows[9]["completion_chunk_index"],"0")
            self.assertEqual(rows[10]["completion_chunk_index"],"1")
            self.assertEqual(rows[-1]["clock_segment"],"1")

    def test_affine_handles_drift_large_clocks_and_jitter(self):
        base = 1234567891234567
        pts = [(base + i*20_000_000, 42 + i*19_900_000 + (i%250)*1000)
               for i in range(1000)]
        model = pc.affine(pts)
        self.assertAlmostEqual(model["scale"], .995)
        self.assertEqual(pc.project(model, base),42)
        self.assertTrue(all(pc.project(model,x)<=y for x,y in pts))
        for bad in [pts[:100],pts+pts,pts+[(base+30000000000,0)]]:
            with self.assertRaises(ValueError):
                pc.affine(bad)

    def test_motion_offset_sign_and_no_extrapolation(self):
        times = [i/200 for i in range(2000)]
        def wave(t):
            return 2+math.cos(t*t)+.1*math.sin(t*3)
        arm = times, [wave(t-.14) for t in times]
        ring = times, [wave(t) for t in times]
        group,_ = compare(arm,ring,2,8)
        self.assertEqual(group["best_shift_ms"],-140)
        with self.assertRaises(ValueError):
            compare(arm,ring,0,8)
        with self.assertRaises(ValueError):
            compare((times,[0]*2000),ring,2,8)

    def test_gap_not_interpolated(self):
        with tempfile.TemporaryDirectory() as temp:
            f=Path(temp)/"arm_motion.csv"
            pc.write_csv(f,["pc_relative_proxy_ns","gx","gy","gz"],
                         [[0,127,127,127],[40000000,130,130,130]])
            with self.assertRaises(ValueError):
                series(f,True)
