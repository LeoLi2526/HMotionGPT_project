"""Read-only episode replay. Tk owns all widgets; one worker owns the PyAV container."""
from __future__ import annotations

import csv
from four_session import camera_clock_ok, read
from experiment_session import verify_chunks
import json
import threading
import time
import tkinter as tk
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from pathlib import Path
from queue import Empty, Queue
from statistics import median

NS = 1_000_000_000
BG, INK, TEAL, MUTED = "#f1f5f9", "#142d41", "#087f75", "#50687b"
FONT = "Microsoft YaHei UI"
BAD_DATA = (OSError, ValueError, KeyError, TypeError, IndexError, csv.Error)
SOURCES = {
    "emg": ("前臂肌电  ·  原始读数", "derived/dual01/rows.csv",
            "host_receive_completion_monotonic_ns", [f"value_{i}" for i in range(1, 9)]),
    "ring": ("戒指 IMU  ·  原始计数", "ring_derived/dual01/imu.csv",
             "host_monotonic_ns", [f"{a}_raw" for a in ("ax", "ay", "az", "gx", "gy", "gz")]),
    "pressure": ("薄膜压力  ·  AD 原值（未定标）", "pressure_captures/P001/ad.csv",
                 "host_monotonic_ns", [f"ad_ch{i}" for i in range(1, 6)]),
}


def _json(path):
    obj = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(obj, dict):
        raise ValueError("invalid metadata")
    return obj


@dataclass
class Track:
    times: list
    rows: list
    breaks: set
    source: str
    gap: int = 0
    labels: tuple = ()

    def current(self, t):
        i = bisect_right(self.times, t) - 1
        if i < 0 or t > self.times[-1] or t - self.times[i] > self.gap:
            return None
        if i + 1 in self.breaks and t != self.times[i]:
            return None
        return self.rows[i]


def _mapped(folder, name, origin, keys, stop):
    # pc_time_map writes relative nanoseconds, indexed by the original sample keys.
    meta = folder / "mapping.json"
    info = _json(meta)
    clock = read(folder.parents[2]/'dual_run/request.json').get('clock')
    if not clock or info.get('clock') != clock or info["origin_ns"] != origin or info["status"] != "estimated":
        raise ValueError("incompatible map")
    times = []
    with (folder / (name + ".csv")).open(encoding="utf-8-sig", newline="") as f:
        for i, row in enumerate(csv.DictReader(f)):
            if stop.is_set():
                raise InterruptedError
            if name == "emg":
                key = row["row_index"]
                t = int(row["pc_packet_proxy_ns"]) + int(row["nominal_from_first_ns"])
            else:
                key = (row["receipt_index"], row["sample_index"])
                t = int(row["pc_relative_proxy_ns"])
            if key != keys[i] or (times and t <= times[-1]):
                raise ValueError("invalid map sequence")
            times.append(t)
    if len(times) != len(keys):
        raise ValueError("partial map")
    return times


def _display_gap(times, ascii_receipts=False):
    """A drawing threshold only. Never resample or change the receipt times."""
    steps = [b-a for a, b in zip(times, times[1:]) if b > a]
    if not steps:
        return 0
    gap = int(2.5 * median(steps))
    if ascii_receipts and len(times) >= 7:
        # Text lines often arrive in pairs (e.g. 3,27,3,27 ms). A median
        # of individual steps can be dominated by the fast half. Measure
        # the pair span as well, without bridging explicit stream breaks.
        spans = [b-a for a, b in zip(times, times[2:]) if b > a]
        gap = max(gap, int(1.5 * median(spans)))
    return gap


def _track(root, name, origin, stop):
    _, path, timestamp, columns = SOURCES[name]
    labels = ()
    clock = read(root / 'dual_run/request.json').get('clock')
    if name == 'pressure':
        info = read(root / 'pressure_captures/P001/report.json')
        selection = read(root / 'workstation.json').get('finger_channels')
        if selection:
            enabled = info.get('settings', {}).get('enabled_channels', 9)
            if len(set(selection)) != 5 or len(selection) != 5 or not all(1 <= c <= enabled for c in selection):
                raise ValueError("pressure channels unavailable")
            columns = [f'ad_ch{c}' for c in selection]
            labels = tuple(f'{finger}·{c}' for finger,c in zip('拇食中环小',selection))
    elif name == 'ring':
        info = read(root / 'ring_captures/dual01/capture.json').get('metadata',{})
    else:
        metadata = next(root.glob('captures/dual01/source/*/metadata.json'), None)
        info = read(metadata) if metadata else {}
        if metadata:
            verify_chunks(metadata.parent/'receive_chunks.jsonl', info)
    if origin is None or not clock or info.get('clock') != clock:
        raise ValueError("incompatible receipt clock")
    times, rows, keys, breaks = [], [], [], set()
    previous = None
    ascii_receipts = name == "emg"
    with (root / path).open(encoding="utf-8-sig", newline="") as f:
        for i, row in enumerate(csv.DictReader(f)):
            if stop.is_set():
                raise InterruptedError
            t = int(row[timestamp]) - (origin or 0)
            if times and t < times[-1]:
                raise ValueError("clock regression")
            if name == "emg":
                keys.append(row.get("row_index"))
                ascii_receipts &= row.get("column_count") == "8" and not row.get("packet_tick")
                segment = row.get("clock_segment")
            elif name == "ring":
                keys.append((row.get("receipt_index"), row.get("sample_index")))
                segment = (row.get("capture_id"), row.get("time_epoch"), row.get("sample_config_id"))
                if previous and row.get("device_time_us") and row.get("period_us"):
                    delta = int(row["device_time_us"]) - int(previous["device_time_us"])
                    if not 0 < delta < 2 * int(row["period_us"]):
                        breaks.add(i)
            else:
                segment = None
            if previous and segment != last_segment:
                breaks.add(i)
            previous, last_segment = row, segment
            times.append(t)
            rows.append(tuple(int(row[k]) for k in columns))
    if not rows:
        raise ValueError("no data")
    source = "电脑接收代理"
    folder = root / "dual_derived/dual01/pc_map"
    if origin is not None and keys and (folder / f"{name}.csv").is_file():
        try:
            times = _mapped(folder, name, origin, keys, stop)
            ascii_receipts = False
            source = "电脑包时估计 + 包内标称时间" if name == "emg" else "电脑时间估计"
        except BAD_DATA:
            source += "（映射无效）"
    # Display heuristic only. Keep coincident batch receipts at exactly the same x.
    gap = _display_gap(times, ascii_receipts)
    if ascii_receipts:
        source = "八列文本 · " + source
    breaks.update(i for i in range(1, len(times)) if times[i]-times[i-1] > gap)
    return Track(times, rows, breaks, source, gap, labels)


@dataclass
class Video:
    name: str
    path: Path
    pts: list
    local: list
    mapped: list
    indices: list
    step: int

    def continuous(self, first, last, independent):
        """Never carry a preview across a blank row or a discontinuity."""
        if not 0 <= last-first <= 10:
            return False
        if not independent:
            offset = bisect_left(self.indices, first)
            if self.indices[offset:offset+last-first+1] != list(range(first, last+1)):
                return False
            for j in range(offset, offset+last-first):
                if self.mapped[j+1]-self.mapped[j] > 2*self.step:
                    return False
        return all(self.local[j+1]-self.local[j] <= 2*self.step for j in range(first, last))

    def index(self, t, independent=False):
        axis = self.local if independent else self.mapped
        if not axis or not axis[0] <= t <= axis[-1]:
            return None
        i = bisect_right(axis, t) - 1
        if t != axis[i] and (axis[i+1]-axis[i] > 2 * self.step or
                             (not independent and self.indices[i+1] != self.indices[i]+1)):
            return None
        return i if independent else self.indices[i]


def _video(root, name, origin, stop):
    if not name or Path(name).name != name or name in (".", ".."):
        raise ValueError("bad camera id")
    folder = root / "attachments/camera" / name
    meta = _json(folder / "attachment.json")
    raw = meta["raw_file"]
    if Path(raw).name != raw or not (folder / raw).is_file():
        raise ValueError("missing local video")
    path = folder / raw
    derived = root / "camera_derived" / name
    report = _json(derived / "report.json") if (derived / "report.json").exists() else {}
    if report.get("sha256") and meta.get("sha256") != report["sha256"]:
        raise ValueError("video mismatch")
    pts, local, mapped, indices = [], [], [], []
    mapping = report.get("mapping") or {}
    paired = (origin is not None and mapping.get("status") == "display_proxy_only"
              and camera_clock_ok(root, report))
    edges = mapping.get("marker_video_ns")
    table = derived / "frames.csv"
    if table.exists():
        with table.open(encoding="utf-8-sig", newline="") as f:
            for i, row in enumerate(csv.DictReader(f)):
                if stop.is_set():
                    raise InterruptedError
                p, t = int(row["pts"]), int(row["video_relative_ns"])
                if int(row["frame_index"]) != i or (pts and (p <= pts[-1] or t <= local[-1])):
                    raise ValueError("invalid frame table")
                pts.append(p)
                local.append(t)
                if paired and row.get("pc_monotonic_proxy_ns") and (not edges or edges[0] <= t <= edges[-1]):
                    pc = int(row["pc_monotonic_proxy_ns"]) - origin
                    if mapped and pc <= mapped[-1]:
                        raise ValueError("invalid video clock")
                    mapped.append(pc)
                    indices.append(i)
    else:
        # Newly imported MP4, before marker analysis. Packet PTS can be in decode order.
        import av
        with av.open(str(path)) as movie:
            stream = movie.streams.video[0]
            for packet in movie.demux(stream):
                if stop.is_set():
                    raise InterruptedError
                if packet.pts is not None:
                    pts.append(packet.pts)
            pts.sort()
            local = [round((p-pts[0])*stream.time_base*NS) for p in pts]
    if not pts or report.get("frames", len(pts)) != len(pts):
        raise ValueError("incomplete video")
    step = int(median(b-a for a, b in zip(local, local[1:]))) if len(local) > 1 else NS
    return Video(name, path, pts, local, mapped, indices, step)


def _read(root, camera_id, stop):
    try:
        origin = int(_json(root / "dual_run/request.json")["origin"]["host_monotonic_ns"])
    except BAD_DATA:
        origin = None
    tracks, errors = {}, {}
    for name in SOURCES:
        if stop.is_set():
            return
        try:
            tracks[name] = _track(root, name, origin, stop)
        except FileNotFoundError:
            errors[name] = "无记录"
        except BAD_DATA:
            errors[name] = "数据不可用"
    video = None
    names = [camera_id] if camera_id else sorted(
        p.parent.name for p in (root / "attachments/camera").glob("*/attachment.json"))
    for name in names:
        if stop.is_set():
            return
        try:
            candidate = _video(root, name, origin, stop)
        except BAD_DATA + (AttributeError,):
            errors["video"] = "视频或帧表不可用"
            continue
        if video is None or candidate.mapped:
            video = candidate
        if video.mapped:
            break
    return tracks, errors, video, origin


def _ppm(frame, width, height):
    scale = min(width / frame.width, height / frame.height)
    w, h = max(1, int(frame.width*scale)), max(1, int(frame.height*scale))
    plane = frame.reformat(width=w, height=h, format="rgb24").planes[0]
    data = memoryview(plane)
    stride = plane.line_size
    return f"P6\n{w} {h}\n255\n".encode() + b"".join(
        data[y*stride:y*stride+w*3] for y in range(h))


class _Decoder:
    def __init__(self, movie):
        self.movie = movie
        self.stream = movie.streams.video[0]
        self.stream.codec_context.thread_type = "AUTO"
        self.stream.codec_context.thread_count = 4
        self.frames = self.last = None

    def get(self, pts, width, height, stop):
        if (self.last is None or pts < self.last.pts or
                (pts-self.last.pts) * self.stream.time_base > 1):
            self.movie.seek(pts, stream=self.stream, backward=True)
            self.frames = self.movie.decode(self.stream)
            self.last = None
        while self.last is None or self.last.pts < pts:
            if stop.is_set():
                return
            self.last = next(self.frames)
        if self.last.pts != pts or self.last.is_corrupt:
            raise ValueError("PTS mismatch")
        return _ppm(self.last, width, height)


def _worker(root, camera_id, stop, requests, results):
    movie = None
    try:
        data = _read(root, camera_id, stop)
        if stop.is_set():
            return
        results.put(("ready", data))
        video = data[2]
        if not video:
            return
        import av
        movie = av.open(str(video.path))
        decoder = _Decoder(movie)
        while not stop.is_set():
            request = requests.get()
            if request is None:
                break
            index, w, h = request
            try:
                pixels = decoder.get(video.pts[index], w, h, stop)
            except (OSError, ValueError, StopIteration, TypeError):
                decoder = _Decoder(movie)
                pixels = None
            results.put(("frame", (request, pixels)))
    except Exception as exc:
        results.put(("error", type(exc).__name__))
    finally:
        if movie is not None:
            movie.close()


def _label(parent, text="", size=13, color=INK):
    return tk.Label(parent, text=text, bg="white", fg=color, anchor="w",
                    font=(FONT, -size), padx=8, pady=4)


def _button(parent, text, command, primary=False):
    return tk.Button(parent, text=text, command=command, relief="flat", bd=0,
                     padx=12, pady=6, font=(FONT, -14), cursor="hand2",
                     bg=TEAL if primary else "#e4f1f0", fg="white" if primary else TEAL,
                     activebackground="#bce5df", activeforeground=INK)


def _plot(canvas, name, track, error, t):
    canvas.delete("all")
    w, h = canvas.winfo_width(), canvas.winfo_height()
    if w < 140 or h < 65:
        return

    def label(x, y, text, color=INK, anchor="w"):
        canvas.create_text(x, y, text=text, anchor=anchor, font=(FONT, -12), fill=color)

    label(9, 14, SOURCES[name][0])
    label(w-10, 14, track.source if track else error, MUTED, "e")
    if not track:
        return
    current = track.current(t)
    left, right = 46, w-64
    middle = (left+right)/2
    canvas.create_line(middle, 29, middle, h-5, fill="#dd8245")
    lo, hi = bisect_left(track.times, t-NS), bisect_right(track.times, t+NS)
    columns = SOURCES[name][3]
    height = (h-34)/len(columns)
    xs = [middle+(s-t)*(right-left)/(2*NS) for s in track.times[lo:hi]]
    cuts = [0] + [i-lo for i in range(lo+1, hi) if i in track.breaks] + [hi-lo]
    for j, key in enumerate(columns):
        y = 29 + height*(j+.5)
        title = track.labels[j] if track.labels else (key[:2] if name == "ring" else f"CH{j+1}")
        label(9, y, title, MUTED)
        label(w-10, y, str(current[j]) if current else "—", INK, "e")
        canvas.create_line(left, y, right, y, fill="#edf2f6")
        if hi == lo:
            continue
        values = [r[j] for r in track.rows[lo:hi]]
        low, high = min(values), max(values)
        factor = .78*height/max(1, high-low)
        mid = (low+high)/2
        color = TEAL if j % 2 == 0 else "#326cb1"
        for a, b in zip(cuts, cuts[1:]):
            coords = []
            for k in range(a, b):
                coords.extend((xs[k], y-(values[k]-mid)*factor))
            if b-a == 1:
                coords.extend((xs[a]+1, coords[-1]))
            canvas.create_line(*coords, fill=color)


class Replay(tk.Frame):
    def __init__(self, parent):
        super().__init__(parent, bg=BG)
        self._after = self._stop = self._thread = None
        self._photo = self.video = None
        self.tracks, self.errors = {}, {}
        self.playing = self.independent = False
        self.pos = self.start = self.end = 0
        self.speed = 1
        self.columnconfigure(0, weight=10, uniform="panels")
        self.columnconfigure(1, weight=11, uniform="panels")
        for i, weight in enumerate((8, 6, 5), 1):
            self.rowconfigure(i, weight=weight, uniform="charts")
        self.status = _label(self, "请选择试次", 14)
        self.status.grid(row=0, column=0, sticky="ew", padx=4, pady=4)
        _label(self, "光标前后各 1 秒  ·  各行独立缩放  ·  右侧为最近原值  ·  空档不插补",
               12, MUTED).grid(row=0, column=1, sticky="ew", padx=4, pady=4)
        panel = tk.Frame(self, bg="white")
        panel.grid(row=1, rowspan=3, column=0, sticky="nsew", padx=4, pady=4)
        self.title = _label(panel, "视频", 14)
        self.title.pack(fill="x")
        self.mode = _button(panel, "独立预览", self._switch)
        self.mode.pack(side="bottom", fill="x", padx=8, pady=6)
        self.caption = _label(panel, "", 12, MUTED)
        self.caption.pack(side="bottom", fill="x")
        viewport = tk.Frame(panel, bg=INK)
        viewport.pack(fill="both", expand=True, padx=8)
        viewport.pack_propagate(False)
        self.screen = tk.Label(viewport, bg=INK, fg="white", font=(FONT, -14), text="暂无视频", bd=0)
        self.screen.pack(fill="both", expand=True)
        viewport.bind("<Configure>", self._resize)
        self.plots = {}
        for i, name in enumerate(SOURCES, 1):
            c = tk.Canvas(self, bg="white", highlightthickness=0, width=1, height=1)
            c.grid(row=i, column=1, sticky="nsew", padx=4, pady=4)
            self.plots[name] = c
        self.bar = tk.Canvas(self, bg="white", height=32, highlightthickness=0, cursor="hand2")
        self.bar.grid(row=4, columnspan=2, sticky="ew", padx=4, pady=(4, 0))
        for event in ("<Button-1>", "<B1-Motion>"):
            self.bar.bind(event, self._drag)
        controls = tk.Frame(self, bg="white")
        controls.grid(row=5, columnspan=2, sticky="ew", padx=4, pady=(0, 4))
        self.play = _button(controls, "播放", self._toggle, True)
        self.speed_button = _button(controls, "1×", self._speed)
        self.jump = _button(controls, "映射起点", self._jump)
        for button in (self.play, _button(controls, "上一步", lambda: self._step(-1)),
                       _button(controls, "下一步", lambda: self._step(1)),
                       self.speed_button, self.jump):
            button.pack(side="left", padx=4, pady=5)
        self.clock = _label(controls, "", 14)
        self.clock.pack(side="right")
        self.bind("<Destroy>", self._destroy)
        self.bind("<Configure>", self._resize)
        self.close()

    def _destroy(self, event):
        if event.widget is self:
            self.close()

    def _resize(self, event):
        self._dirty = True

    def close(self):
        if self._after is not None:
            self.after_cancel(self._after)
            self._after = None
        if self._stop:
            self._stop.set()
            self._requests.put(None)
            self._stop = self._thread = self._results = self._requests = None
        self.playing = self.independent = self._busy = self._ready = False
        self.video = self._photo = self._shown = self._wanted = None
        self.tracks, self.errors = {}, {}
        self.pos = self.start = self.end = 0
        if self.screen.winfo_exists():
            self.screen.configure(image="", text="暂无视频")
            self.caption.configure(text="")
            self.title.configure(text="视频")
            self.mode.configure(state="disabled", text="独立预览")
            self.jump.configure(state="disabled")
            self.play.configure(text="播放")
            self.status.configure(text="请选择试次")
            self.clock.configure(text="")
            for c in (*self.plots.values(), self.bar):
                c.delete("all")

    def load(self, episode: Path, camera_id: str | None = None):
        self.close()
        self.status.configure(text="正在读取试次…")
        self._stop, self._requests, self._results = threading.Event(), Queue(), Queue()
        self._thread = threading.Thread(target=_worker, daemon=True, name="four-replay",
                                        args=(Path(episode), camera_id, self._stop,
                                              self._requests, self._results))
        self._thread.start()
        self._after = self.after(15, self._poll)

    def _poll(self):
        self._after = None
        try:
            while True:
                kind, value = self._results.get_nowait()
                if kind == "ready":
                    self.tracks, self.errors, self.video, self.origin = value
                    self._ready = True
                    self._axis(bool(self.video and not self.video.mapped and not self.tracks))
                elif kind == "frame":
                    self._busy = False
                    request, pixels = value
                    if request == self._wanted or (self.playing and self._wanted and
                            self.video.continuous(request[0], self._wanted[0], self.independent)):
                        self._shown = request
                        self._photo = tk.PhotoImage(master=self, data=pixels, format="ppm") if pixels else None
                        self.screen.configure(image=self._photo or "", text="此帧解码失败")
                        i = request[0]
                        self.caption.configure(text=f"帧号 {i}    ·    视频时间 {self.video.local[i]/NS:.3f} 秒")
                    self._dirty = True
                else:
                    self.status.configure(text=f"读取失败（{value}）")
                    self._busy = True
                    self.screen.configure(image="", text="无法读取视频")
        except Empty:
            pass
        if self.playing:
            self._advance()
        if self._ready and self._dirty:
            self._dirty = False
            self._draw()
        self._after = self.after(25, self._poll)

    def _axis(self, independent):
        self.independent = independent
        video = self.video
        self.axis = (video.local if independent else video.mapped) if video else []
        self.start = min([0] + [s.times[0] for s in self.tracks.values()] + self.axis[:1]) if not independent else 0
        self.end = max([0] + self.axis[-1:] + ([] if independent else [s.times[-1] for s in self.tracks.values()]))
        self._seek(self.axis[0] if self.axis else self.start)
        self._clear("")
        self.mode.configure(text="返回电脑时间轴" if independent else "独立预览完整视频",
                            state="normal" if video and (video.mapped or self.tracks) else "disabled")
        self.jump.configure(state="normal" if video and video.mapped else "disabled")
        basis = "试次电脑时间" if self.origin is not None else "缺少试次时钟原点"
        self.status.configure(text="独立视频时间  ·  未联动信号" if independent else
                              (basis+"  ·  绝对同步未验证" if self.tracks or self.axis else "无可回放记录"))
        detail = "独立预览" if independent else ("屏幕标记映射估计" if self.axis else "未配对")
        self.title.configure(text=f"{video.name}  ·  {detail}" if video else "视频")

    def _switch(self):
        self._axis(not self.independent)

    def _jump(self):
        self._axis(False)

    def _seek(self, t):
        self.playing = False
        self.play.configure(text="播放")
        self.pos = max(self.start, min(t, self.end))
        self._dirty = True
        if self._ready:
            self._sync_frame()

    def _drag(self, event):
        if self._ready:
            self._seek(self.start + round((self.end-self.start)*(event.x-14)/max(1, self.bar.winfo_width()-28)))

    def _step(self, direction):
        if not self._ready:
            return
        if self.axis and self.axis[0] <= self.pos <= self.axis[-1]:
            i = bisect_right(self.axis, self.pos) if direction > 0 else bisect_left(self.axis, self.pos)-1
            if 0 <= i < len(self.axis):
                self._seek(self.axis[i])
                return
        self._seek(self.pos + direction*20_000_000)

    def _toggle(self):
        if not self._ready or self.end <= self.start:
            return
        if self.playing:
            self._seek(self.pos)
            return
        if self.pos == self.end:
            self._seek(self.start)
        self.playing = True
        self._last = time.perf_counter_ns()
        self.play.configure(text="暂停")

    def _advance(self):
        now = time.perf_counter_ns()
        self.pos += round((now-self._last)*self.speed)
        self._last = now
        self._dirty = True
        if self.pos >= self.end:
            self._seek(self.end)

    def _speed(self):
        speeds = (.25, .5, 1, 1.5, 2)
        self.speed = speeds[(speeds.index(self.speed)+1) % len(speeds)]
        self.speed_button.configure(text=f"{self.speed:g}×")

    def _clear(self, message):
        self.screen.configure(image="", text=message)
        self.caption.configure(text="")
        self._photo = self._shown = self._wanted = None

    def _sync_frame(self):
        if not self.video:
            self._clear(self.errors.get("video", "无视频记录"))
            return
        i = self.video.index(self.pos, self.independent)
        if i is None:
            self._clear("当前时间无映射帧" if self.axis else "未配对，请选择独立预览")
            return
        w, h = self.screen.winfo_width(), self.screen.winfo_height()
        if min(w, h) < 10:
            return
        request = (i, w, h)
        if self._shown != request:
            if not self.playing or (self._shown and not self.video.continuous(
                    self._shown[0], i, self.independent)):
                self._clear("正在定位视频帧…")
            if not self._busy:
                self._requests.put(request)
                self._busy = True
        self._wanted = request

    def _draw(self):
        self._sync_frame()
        # The decoder can lag the playback clock. Render cursor and values at
        # the displayed frame's timestamp while playing, skipping late frames.
        cursor = self.pos
        if self.playing and self._photo and not self.independent:
            cursor = self.axis[bisect_left(self.video.indices, self._shown[0])]
        for name, canvas in self.plots.items():
            _plot(canvas, name, None if self.independent else self.tracks.get(name),
                  "独立预览" if self.independent else self.errors.get(name), cursor)
        self.clock.configure(text=f"{cursor/NS:.3f}  /  {self.end/NS:.3f} 秒")
        bar = self.bar
        bar.delete("all")
        width = max(1, bar.winfo_width()-28)

        def x(t):
            return 14 + width*(t-self.start)/max(1, self.end-self.start)

        bar.create_line(14, 16, width+14, 16, fill="#d5e1eb", width=6)
        if self.axis:
            bar.create_line(x(self.axis[0]), 16, x(self.axis[-1]), 16, fill=TEAL, width=6)
        p = x(cursor)
        bar.create_oval(p-7, 9, p+7, 23, fill=INK, outline="white")
