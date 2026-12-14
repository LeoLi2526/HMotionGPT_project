"""Compare simultaneous forearm/ring rotations. Never applies a gyro lag to EMG."""
import argparse
from bisect import bisect_left
import json
import math
from pathlib import Path
from statistics import median
from pc_time_map import read_csv, write_csv


def series(path, arm):
    times, values = [], []
    for row in read_csv(path):
        times.append(int(row["pc_relative_proxy_ns"])/1e9)
        if arm:
            values.append(math.hypot(*(int(row[k])-127 for k in ("gx", "gy", "gz"))))
        else:
            values.append(math.hypot(*(int(row[k+"_raw"]) for k in ("gx", "gy", "gz"))))
    if len(times) < 2 or any(not 0 < b-a < (.032 if arm else .009)
                            for a,b in zip(times, times[1:])):
        raise ValueError("discontinuous or non-monotonic input; use continuous 50/200 Hz segments")
    return times, values


def interp(t, pair):
    times, values = pair
    j = bisect_left(times, t)
    if j == len(times) or t < times[0]:
        raise ValueError("motion window outside overlap; include 0.6 s margins")
    if times[j] == t:
        return values[j]
    f = (t-times[j-1])/(times[j]-times[j-1])
    return values[j-1] + f*(values[j]-values[j-1])


def centered(points):
    m = sum(points)/len(points)
    norm = math.sqrt(sum((x-m)**2 for x in points))
    if norm < 1e-9:
        raise ValueError("constant motion trace")
    return [(x-m)/norm for x in points]


def compare(arm, ring, lo, hi):
    # Evaluate on a 5 ms analysis grid. Do not modify original sample timestamps.
    n = round((hi-lo)*200)
    if n < 400:
        raise ValueError("need at least two seconds per action group")
    x = centered([interp(lo+i/200, arm) for i in range(n)])
    y = [interp(lo+i/200, ring) for i in range(-120,n+120)]
    corr = {}
    for j in range(241):
        z = centered(y[j:j+n])
        corr[(j-120)*5] = sum(a*b for a,b in zip(x,z))
    best = max(corr, key=corr.get)
    if abs(best) == 600 or corr[best] < .65:
        raise ValueError("weak match or maximum on search boundary")
    return dict(start_s=lo, end_s=hi, best_shift_ms=best, best_corr=corr[best],
                unshifted_corr=corr[0]), corr


def evaluate(directory, cuts, reference=None):
    if len(cuts) < 4 or any(b <= a for a,b in zip(cuts,cuts[1:])):
        raise ValueError("supply at least three ordered motion windows")
    arm = series(directory/"arm_motion.csv", True)
    ring = series(directory/"ring.csv", False)
    output = directory/"motion_check.json"
    if output.exists() or (directory/"arm_motion_aligned.csv").exists():
        raise FileExistsError("use a new derive ID")
    if reference:
        with reference.open(encoding="utf-8") as f:
            model = json.load(f)
        if model["role"] != "calibration" or reference.resolve().parents[3] == directory.resolve().parents[2]:
            raise ValueError("use a separate calibration trial")
        shift = model["arm_motion_shift_ms"]
    matches = [compare(arm, ring, a, b) for a,b in zip(cuts,cuts[1:])]
    if not reference:
        shift = median(m["best_shift_ms"] for m,_ in matches)
    for m,curve in matches:
        m.update(residual_ms=m["best_shift_ms"]-shift, fixed_shift_corr=curve[shift])
    result = dict(role="holdout" if reference else "calibration",
                  calibration_trial=reference.resolve().parents[3].name if reference else None,
                  arm_motion_shift_ms=shift, grid_ms=5, windows=[m for m,_ in matches],
                  scope="gyro magnitude only; offset includes motion, filter and link latencies",
                  emg_shift_ms=None, absolute_error_ms=None)
    write_csv(directory/"arm_motion_aligned.csv",
              ["packet_index","pc_relative_proxy_ns","relative_to_ring_motion_ns","gx","gy","gz"],
              ((r["packet_index"],r["pc_relative_proxy_ns"],
                int(r["pc_relative_proxy_ns"])+round(shift*1e6),r["gx"],r["gy"],r["gz"])
                for r in read_csv(directory/"arm_motion.csv")))
    with output.open("x", encoding="utf8") as f:
        json.dump(result, f, indent=2)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--cuts", nargs="+", type=float, required=True)
    parser.add_argument("--reference", type=Path)
    args = parser.parse_args()
    print(json.dumps(evaluate(args.directory, args.cuts, args.reference)))
