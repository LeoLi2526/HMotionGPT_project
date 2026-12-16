"""Pair two coded screen markers with decoded video presentation timestamps."""
import argparse
import csv
import json
from pathlib import Path
import statistics
import time

import experiment_session as session

NS = 1_000_000_000
# Alternating light and dark durations, in milliseconds. Last edge returns to dark.
PATTERNS = ((320, 500, 650, 780, 440), (650, 780, 320, 500, 440))


def show(path, watch=None):
    import tkinter as tk
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf8") as stream:
        root = tk.Tk()
        root.title("Nano sync")
        root.attributes("-fullscreen", True)
        root.configure(bg="#151515")
        label = tk.Label(root, text="Nano 已开始录像后按空格，结束任务后再按一次。Esc 退出",
                         fg="white", bg="#151515", font=("", 18))
        label.place(relx=.5, rely=.12, anchor="center")
        patch = tk.Frame(root, bg="black")
        patch.place(relx=.5, rely=.5, anchor="center", relwidth=.55, relheight=.55)
        root.bind("<Escape>", lambda _: root.destroy())
        finished = False
        alarm_saved = False
        if watch:
            status = tk.Label(root, bg="#151515", font=("", 17))
            status.place(relx=.5, rely=.88, anchor="center")

            def save_alarm():
                nonlocal alarm_saved
                if watch.alarm and not alarm_saved:
                    alarm_saved = True
                    root.bell()
                    try:
                        with path.with_suffix(".alarm.json").open("x", encoding="utf8") as log:
                            json.dump(watch.alarm, log, ensure_ascii=False)
                    except OSError:
                        label.configure(text="报警记录未能保存，请保留原件并重测")

            def refresh():
                if finished:
                    return
                ok, text = watch.check(time.perf_counter_ns())
                status.configure(text=text, fg="#80e7ac" if ok else "#ff997f")
                save_alarm()
                root.after(400, refresh)
            refresh()

        def edge(group, index):
            nonlocal finished
            before = time.perf_counter_ns()
            patch.configure(bg="white" if index % 2 == 0 else "black")
            root.update_idletasks()
            after = time.perf_counter_ns()
            event = {"group": group, "edge": index, "request_ns": before,
                     "host_monotonic_ns": after, "host_utc_ns": time.time_ns(),
                     "clock": time.get_clock_info("perf_counter").implementation}
            stream.write(json.dumps(event) + "\n")
            stream.flush()
            if index < 5:
                root.after(PATTERNS[group][index], edge, group, index + 1)
            elif group == 0:
                label.configure(text="开始任务。结束后重新对准中央黑框，按空格")
                root.after(1000, arm, 1)
            else:
                if watch:
                    finished = True
                    watch.check(after)
                    status.configure(text="本轮需重测，保留原件" if watch.latched else "请离线核对连续性")
                    save_alarm()
                label.configure(text="标记结束，保持一秒后停止录像。Esc 退出")

        def arm(group):
            def trigger(_):
                if watch and group == 0 and not watch.check(time.perf_counter_ns(), trigger=True)[0]:
                    return
                root.unbind("<space>")
                label.configure(text="请保持镜头对准中央黑框")
                root.after(1000, edge, group, 0)
            root.bind("<space>", trigger)
        arm(0)
        root.mainloop()


def scan(path):
    import av
    frames = []
    with av.open(str(path)) as movie:
        video = movie.streams.video[0]
        info = {"sha256": session.sha256(path), "codec": video.codec_context.name,
                "size": [video.codec_context.width, video.codec_context.height],
                "time_base": str(video.time_base), "nominal_rate": str(video.average_rate),
                "declared_frames": video.frames, "container_creation": movie.metadata.get("creation_time"),
                "quicktime_creation": movie.metadata.get("com.apple.quicktime.creationdate")}
        for frame in movie.decode(video=0):
            if frame.pts is None or frame.is_corrupt or frame.time_base != video.time_base:
                raise ValueError("Missing PTS, corrupt frame or changed time base")
            if not frames:
                origin = frame.pts
            t = round((frame.pts - origin) * frame.time_base * NS)
            # Small central region. Keep raw luma estimates for troubleshooting.
            small = frame.reformat(width=64, height=36, format="gray")
            plane = small.planes[0]
            buf = memoryview(plane)
            y = sum(sum(buf[i * plane.line_size + 28:i * plane.line_size + 36])
                    for i in range(16, 20)) / 32
            frames.append((frame.pts, t, round((frame.duration or 0) * frame.time_base * NS), y))
    if len(frames) < 2:
        raise ValueError("Insufficient video frames")
    steps = [b[1] - a[1] for a, b in zip(frames, frames[1:])]
    if min(steps) <= 0 or (info["declared_frames"] and info["declared_frames"] != len(frames)):
        raise ValueError("Non-increasing PTS or incomplete decode")
    info.update(frames=len(frames), last_pts_ns=frames[-1][1],
                min_step_ns=min(steps), max_step_ns=max(steps),
                median_step_ns=statistics.median(steps))
    return info, frames


def match(frames, events, threshold=128):
    if [(e["group"], e["edge"]) for e in events] != [(g, i) for g in range(2) for i in range(6)]:
        raise ValueError("Both markers required in the same log")
    pc = [e["host_monotonic_ns"] for e in events]
    if any(b <= a for a, b in zip(pc, pc[1:])) or len({e["clock"] for e in events}) != 1:
        raise ValueError("Inconsistent PC log")
    crossings = []
    for a, b in zip(frames, frames[1:]):
        if (a[3] >= threshold) != (b[3] >= threshold):
            crossings.append(((a[1] + b[1]) // 2, b[3] >= threshold, b[1] - a[1]))
    found = []
    for g, pattern in enumerate(PATTERNS):
        candidates = []
        for j in range(len(crossings) - 5):
            block = crossings[j:j+6]
            if not block[0][1] or max(c[2] for c in block) > 50_000_000:
                continue
            if all(abs((b[0] - a[0]) / 1e6 - dt) <= 100
                   for a, b, dt in zip(block, block[1:], pattern)):
                candidates.append(block)
        if len(candidates) != 1:
            raise ValueError(f"Marker {g}: expected one pattern, found {len(candidates)}")
        found.extend(candidates[0])
    x = [v[0] for v in found]
    if x[6] <= x[5]:
        raise ValueError("Overlapping markers")
    # Fit on outer rising edges only. Middle rising edges are held out.
    train = [0, 4, 6, 10]
    xm = statistics.mean(x[i] for i in train)
    ym = statistics.mean(pc[i] for i in train)
    scale = sum((x[i]-xm)*(pc[i]-ym) for i in train) / sum((x[i]-xm)**2 for i in train)
    zero = round(ym-scale*xm)
    errors = [pc[i] - (zero + round(scale*t)) for i, t in enumerate(x)]
    if not .98 < scale < 1.02 or max(map(abs, errors)) > 50_000_000:
        raise ValueError("Marker mismatch or excessive timing residual")
    return {"status": "display_proxy_only", "pc_at_video_zero_ns": zero, "scale": scale,
            "marker_video_ns": x, "marker_pc_ns": pc, "clock": events[0]["clock"],
            "fit_indices": train, "edge_residual_ns": errors,
            "held_out_rising_residual_ns": [errors[2], errors[8]],
            "absolute_latency_verified": False}


def analyze(video, out, log=None, threshold=128):
    info, frames = scan(video)
    mapping = {"status": "unpaired"}
    if log:
        events = [json.loads(line) for line in log.read_text(encoding="utf8").splitlines()]
        info["marker_sha256"] = session.sha256(log)
        info["threshold"] = threshold
        try:
            mapping = match(frames, events, threshold)
        except ValueError as exc:
            mapping = {"status": "rejected", "reason": str(exc)}
    info["mapping"] = mapping
    out.mkdir(parents=True, exist_ok=False)
    with (out / "frames.csv").open("x", encoding="utf8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["frame_index", "pts", "video_relative_ns", "duration_ns", "center_luma",
                         "pc_monotonic_proxy_ns"])
        for i, (pts, t, duration, y) in enumerate(frames):
            pc = ""
            if mapping["status"] == "display_proxy_only":
                edges = mapping["marker_video_ns"]
                if edges[0] <= t <= edges[-1]:
                    pc = mapping["pc_at_video_zero_ns"] + round(mapping["scale"] * t)
            writer.writerow([i, pts, t, duration, y, pc])
    session.write_new_json(out / "report.json", info)
    return info


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    p = modes.add_parser("mark")
    p.add_argument("--log", type=Path, required=True)
    p.add_argument("--watch-episode", type=Path, help="Live dual01 + P001 on this host")
    p = modes.add_parser("analyze")
    p.add_argument("--video", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--log", type=Path)
    p.add_argument("--threshold", type=int, default=128)
    args = parser.parse_args()
    if args.mode == "mark":
        watch = None
        if args.watch_episode:
            from marker_watch import Watch
            if args.log.resolve().parent != args.watch_episode.resolve():
                parser.error("Place the marker log in the watched episode")
            watch = Watch(args.watch_episode)
        show(args.log, watch)
        return 0
    info = analyze(args.video, args.out, args.log, args.threshold)
    print(json.dumps(info, indent=2))
    return int(info["mapping"]["status"] == "rejected")


if __name__ == "__main__":
    raise SystemExit(main())
