"""PC-relative, receipt-envelope clock fits, never absolute sampling truth."""
import csv
import json
import statistics


def affine(points):
    """Device and PC times are integer ns. Estimate rate from 5 s low-delay anchors."""
    if len(points) < 3 or any(x <= u or y < v for (u, v), (x, y) in zip(points, points[1:])):
        raise ValueError("insufficient anchors or clock regression")
    x0 = points[0][0]
    blocks = {}
    for x, y in points:
        blocks.setdefault((x-x0)//5_000_000_000, []).append((x, y))
    anchors = [min(block, key=lambda p: p[1]-p[0]) for block in blocks.values()
               if block[-1][0]-block[0][0] >= 2_000_000_000]
    if len(anchors) < 3:
        raise ValueError("need at least three usable clock blocks")
    mx, my = (statistics.mean(axis) for axis in zip(*anchors))
    scale = sum((x-mx)*(y-my) for x, y in anchors) / sum((x-mx)**2 for x, y in anchors)
    if not .98 < scale < 1.02:
        raise ValueError("implausible clock rate or counter unit")
    offset = min(y-round((x-x0)*scale) for x, y in points)
    residuals = sorted(y-offset-round((x-x0)*scale) for x,y in points)
    return dict(scale=scale, device_origin_ns=x0, pc_relative_origin_ns=offset,
                device_end_ns=points[-1][0], anchor_blocks=len(anchors),
                receipt_excess_p95_ms=residuals[int(.95*(len(residuals)-1))]/1e6)


def project(model, x):
    return model["pc_relative_origin_ns"] + round((x-model["device_origin_ns"])*model["scale"])


def read_csv(path):
    with path.open(encoding="utf-8", newline="") as f:
        yield from csv.DictReader(f)


def write_csv(path, fields, rows):
    with path.open("x", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(fields)
        w.writerows(rows)


def build(arm_dir, imu_csv, events_file, destination, origin, clock):
    packets = list(read_csv(arm_dir / "packets.csv"))
    if not packets or any(r["clock_segment"] != "0" for r in packets):
        raise ValueError("missing or interrupted arm segment")
    arm = affine([(int(r["packet_tick"])*10**6, int(r["host_receive_completion_monotonic_ns"])-origin)
                  for r in packets])
    # The last sample in each live batch is an upper-bound constraint on sampling time.
    batches = {}
    previous = None
    segment = None
    for r in read_csv(imu_csv):
        key = (r["capture_id"], r["time_epoch"], r["sample_config_id"])
        if segment is None:
            segment = key
        if key != segment or r["replay"] != "0" or r["context"] != "ble":
            raise ValueError("multiple clock/config segments or non-live samples")
        sample = int(r["device_time_us"])
        period = int(r["period_us"])
        if period <= 0 or previous is not None and not 0 < sample-previous < 2*period:
            raise ValueError("IMU time discontinuity")
        previous = sample
        batches[r["receipt_index"]] = (sample*1000, int(r["host_monotonic_ns"])-origin)
    ring = affine(list(batches.values()))
    with events_file.open(encoding="utf8") as f:
        sync = [e for e in map(json.loads, f) if e["kind"] == "time_sync"
                and str(e["capture_id"]) == segment[0]]
    diagnostics = []
    for e in sync:
        mid = (e["host_receive_monotonic_ns"] + e["host_send_monotonic_ns"])//2 - origin
        dm = (e["device_tx_us"] + e["device_rx_us"])*500
        diagnostics.append(dict(rtt_ms=e["host_round_trip_ns"]/1e6,
                                midpoint_minus_projection_ms=(mid-project(ring, dm))/1e6))
    report = dict(status="estimated", synchronization="unverified", origin_ns=origin, clock=clock,
                  arm=arm, ring=ring, time_sync=diagnostics, error_ms=None,
                  method="5 s low-delay blocks, affine slope, latest causal intercept. "
                         "Unknown fixed latency. Arm tick assumed ms. EMG packet phase unverified. "
                         "No gesture shift applied. Do not treat these estimates as UTC.")
    destination.mkdir(exist_ok=False)
    write_csv(destination / "arm_motion.csv", ["packet_index","pc_relative_proxy_ns","gx","gy","gz"],
              ((r["packet_index"],project(arm,int(r["packet_tick"])*10**6),r["gx"],r["gy"],r["gz"])
               for r in packets))
    # Report a packet time and within-packet position separately, without fabricating EMG phase.
    write_csv(destination / "emg.csv", ["row_index","pc_packet_proxy_ns","nominal_from_first_ns"],
              ((r["row_index"],project(arm,int(r["packet_tick"])*10**6),
                round(int(r["sample_index"])*2_000_000*arm["scale"]))
               for r in read_csv(arm_dir / "rows.csv")))
    write_csv(destination / "ring.csv",
              ["receipt_index","sample_index","pc_relative_proxy_ns","gx_raw","gy_raw","gz_raw",
               "ax_raw","ay_raw","az_raw","device_time_us","host_monotonic_ns","host_utc_ns"],
              ((r["receipt_index"],r["sample_index"],project(ring,int(r["device_time_us"])*1000),
                r["gx_raw"],r["gy_raw"],r["gz_raw"],r["ax_raw"],r["ay_raw"],r["az_raw"],
                r["device_time_us"],r["host_monotonic_ns"],r["host_utc_ns"]) for r in read_csv(imu_csv)))
    (destination / "mapping.json").write_text(json.dumps(report, indent=2), encoding="utf8")
    return report
