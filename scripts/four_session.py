"""On-disk participant registry, concurrent acquisition and append-only camera import."""

import asyncio
import csv
from functools import lru_cache
from contextlib import contextmanager
from datetime import datetime
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import dual_capture
import ering_capture
import experiment_session as session
import marker_watch
import nano_sync
import pressure_capture

ROOT = session.DEFAULT_ROOT
SCRIPTS = Path(__file__).resolve().parent
NAMES = ("臂环", "戒指", "压力")
USB = {"臂环": "1A86:7523", "压力": "34BF:FF02"}
write = session.write_new_json


def _capture_versions():
    # The UI imports these once. New workers load them from disk on every trial.
    return tuple(session.sha256(SCRIPTS / (name + ".py")) for name in (
        "four_session", "four_modal", "marker_watch", "pressure_capture",
        "dual_capture", "experiment_session", "sichiray_capture", "ering_capture"))


_LOADED = _capture_versions()


def check_versions():
    if _capture_versions() != _LOADED:
        raise ValueError("采集程序已更新。请关闭工作台后重新打开，避免监测与录制版本不一致。")


def read(path):
    try:
        obj = session.read_json(path)
        return obj if isinstance(obj, dict) else {}
    except (OSError, ValueError):
        return {}


def stamp_id():
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def code(value):
    try:
        return session.identifier(value.strip())
    except ValueError:
        raise ValueError(
            "编号只能含英文、数字、短横线或下划线，长度为 1–64，不能用系统保留名。"
        ) from None


def names(folder):
    if not folder.is_dir():
        return []
    result = []
    for child in folder.iterdir():
        if child.is_dir() and child.resolve().parent == folder.resolve():
            try:
                if code(child.name) == child.name:
                    result.append(child.name)
            except ValueError:
                pass
    return sorted(result, reverse=True)


def next_trial(folder):
    return "T%03d" % (
        1 + max((int(x[1:]) for x in names(folder) if re.fullmatch("[Tt][0-9]+", x)), default=0)
    )


def register(root, subject, visit=None, note=""):
    subject = code(subject)
    ids = [subject] if visit is None else [subject, code(visit)]
    folder = session.create_episode_directory(root, ids)
    write(
        folder / ("participant.json" if visit is None else "visit.json"),
        dict(subject=subject, session=visit, created=session.stamp(), note=note.strip()),
    )
    return folder


def trials(root):
    for path in root.glob("*/*/*/episode.json"):
        ep = path.parent
        if not ep.resolve().is_relative_to(root.resolve()):
            continue
        item = read(path)
        if item.get("schema_version") == 1:
            yield ep, item


def cameras(ep):
    return sorted(
        (p.parent.name for p in (ep / "attachments/camera").glob("*/attachment.json")), reverse=True
    )


def camera_report(ep, camera):
    if not camera:
        return {}
    info = read(ep / "camera_derived" / code(camera) / "report.json")
    if info.get("mapping", {}).get("status") == "display_proxy_only" and not camera_clock_ok(ep, info):
        info["mapping"] = dict(status="rejected", reason="同步标记或时钟不一致")
    return info


def camera_clock_ok(ep, report):
    try:
        clock = read(ep / "dual_run/request.json").get("clock")
        return bool(
            clock
            and report["mapping"].get("clock") == clock
            and session.sha256(ep / "markers.jsonl") == report.get("marker_sha256")
        )
    except (KeyError, OSError):
        return False


@lru_cache(maxsize=8)
def _rechecked_frames(folder, fingerprint):
    return pressure_capture.verify_capture(folder)["valid_ad_replies"]


def review_messages(ep, issues):
    """Recheck only a legacy five-register rejection, never edit saved QC."""
    failure = "压力原始记录未通过校验"
    messages = list(issues)
    if failure not in messages:
        return messages
    folder = ep / "pressure_captures/P001"
    if read(folder / "report.json").get("ad_register_count") != 5:
        return messages
    try:
        files = [folder / name for name in ("report.json", "transactions.jsonl", "ad.csv")]
        fingerprint = tuple((p.stat().st_mtime_ns, p.stat().st_size) for p in files)
        count = _rechecked_frames(folder, fingerprint)
    except (OSError, ValueError, TypeError, KeyError, IndexError, csv.Error):
        return messages
    messages[messages.index(failure)] = f"五路压力重新校验通过（{count} 帧），已保留原校验记录。"
    return messages


def pressure_issues(ep):
    report = read(ep / "pressure_captures/P001/report.json")
    channels = read(ep / "workstation.json").get("finger_channels") or [1, 2, 3, 4, 5]
    issues = []
    if max(channels) > report.get("settings", {}).get("enabled_channels", 0):
        issues.append("压力板启用通道不足，请核对接线与通道号")
    if (report.get("longest_gap_ns") or 0) >= 2_000_000_000:
        issues.append("压力答帧间隔达到 2 秒，请重测")
    return issues


def serial_ports():
    from serial.tools.list_ports import comports

    found = {name: [] for name in USB}
    for port in comports():
        for key, vidpid in USB.items():
            if (
                port.vid is not None
                and port.pid is not None
                and f"{port.vid:04X}:{port.pid:04X}" == vidpid
            ):
                found[key].append(port.device)
    return found


def ring_default():
    path = session.PROJECT_ROOT / "config/host.local.yaml"
    if path.is_file():
        match = re.search(
            r'(?m)^\s*locator:\s*["\x27]?((?:[\da-fA-F]{2}:){5}[\da-fA-F]{2})',
            path.read_text(encoding="utf-8-sig"),
        )
        if match:
            return match[1]
    return ""


def scan():
    return asyncio.run(ering_capture.scan(5))["devices"]


def check_form(form, ports):
    for key in ("subject", "session", "trial"):
        code(form[key])
    if not form.get("consent") or not form["consent_scope"].strip() or not form["task"].strip():
        raise ValueError("请填写任务、同意范围并勾选本次授权确认。")
    if not re.fullmatch(r"(?:[\da-fA-F]{2}:){5}[\da-fA-F]{2}", form["address"]):
        raise ValueError("请扫描并选择戒指，或填写完整蓝牙地址。")
    for name, key in [("臂环", "port"), ("压力", "force")]:
        if form[key] not in ports[name]:
            raise ValueError(name + "接口未匹配，请刷新并重新选择。")
    if not form["seconds"].isdigit() or not 150 <= int(form["seconds"]) <= 3600:
        raise ValueError("录制上限须为 150–3600 秒，以便给首标预留 120 秒。")
    if form["ring_mount"] != "worn" and any(form["ring_" + x] != "unknown" for x in session.RING_FIELDS):
        raise ValueError("未佩戴时请将戒指手侧、手指和松紧选为未知。")
    if form["purpose"] != "engineering" and (
        form["ring_mount"] != "worn"
        or "unknown" in [form["wear_side"], form["ring_hand"], form["ring_finger"]]
    ):
        raise ValueError("试采和正式记录请填写臂环侧别、戒指佩戴手和手指。台架测试选设备检查。")
    mapping = form.get("channels", "").strip()
    if mapping and not re.fullmatch(r"[1-9](,[1-9]){4}", mapping):
        raise ValueError("从拇指到小指输入 5 个通道号，用英文逗号隔开。尚未确认请留空。")
    if mapping and len(set(mapping.split(","))) != 5:
        raise ValueError("五指的通道不能重复。")


@contextmanager
def exclusive(root):
    """OS releases the acquisition lock even when a GUI crashes."""
    root.mkdir(exist_ok=True, parents=True)
    with (root / ".capture.lock").open("a+b") as f:
        f.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError("另一窗口正在采集或整理本次记录。") from exc
        yield


def prepare(root, f):
    check_versions()
    args = SimpleNamespace(**f, root=root)
    if args.ring_mount == "unworn":
        args.notes = "未佩戴戒指。" + args.notes
        args.ring_mount = "unknown"
    ep = Path(session.create(args)["episode"])
    (ep / "dual_run").mkdir()
    write(
        ep / "workstation.json",
        dict(
            schema_version=1,
            retry_of=f.get("retry_of"),
            ring_mount=f["ring_mount"],
            finger_channels=[int(i) for i in f["channels"].split(",")] if f["channels"] else None,
            finger_order="thumb_to_little",
            camera="manual_nano",
            pressure="P001",
            arm="dual01",
            ring="dual01",
        ),
    )
    write(
        ep / "dual_run/request.json",
        dict(
            schema_version=1,
            origin=session.stamp(),
            clock=time.get_clock_info("perf_counter").implementation,
            requested_seconds=int(f["seconds"]),
            startup_allowance_seconds=0,
            max_ring_retries=4,
            synchronization="unverified",
            semantics="same PC receipt window, independently recorded video",
        ),
    )
    return ep


def commands(ep, f):
    python = [sys.executable, "-X", "utf8"]
    worker = python + [str(SCRIPTS / "dual_capture.py"), "_worker"]
    args = ["--episode", str(ep), "--capture-id", "dual01", "--seconds", f["seconds"]]
    return {
        "臂环": worker + ["capture", *args, "--port", f["port"], "--baud", "115200"],
        "戒指": worker
        + [
            "ring-capture",
            *args,
            "--address",
            f["address"],
            "--timeout",
            "10",
            "--retries",
            "4",
            "--replay-pages",
            "0",
        ],
        "压力": python
        + [
            str(SCRIPTS / "pressure_capture.py"),
            "--episode",
            str(ep),
            "--capture-id",
            "P001",
            "--seconds",
            f["seconds"],
            "--usb-id",
            USB["压力"],
            "--port",
            f["force"],
            "--poll-hz",
            "200",
        ],
    }


def mark(ep, label):
    return session.mark(SimpleNamespace(episode=ep, event=label, source="keyboard", notes=""))


class Run:
    def __init__(self, ep):
        self.ep = ep
        self.watch = marker_watch.Watch(ep)
        self.children = {}
        self.error = []
        self.stop_file = ep / "dual_run/stop.json"
        self.stop_at = None
        self.alarm = None
        self.received = set()
        self.phase = "连接中"
        self.lock = threading.Lock()

    def stop(self, reason="操作员停止"):
        with self.lock:
            if self.stop_at is None:
                write(self.stop_file, dict(reason=reason, **session.stamp()))
                self.stop_at = time.perf_counter()
                self.phase = "停止中"

    def warn(self, reason):
        if self.alarm is None:
            self.alarm = dict(reason=reason, repeat_required=True, **session.stamp())
            write(self.ep / "markers.alarm.json", self.alarm)

    def tick(self):
        now = time.perf_counter_ns()
        missing = self.watch.stale(now)
        statuses = {}
        for name in NAMES:
            proc = self.children.get(name)
            if proc and proc.poll() is not None:
                statuses[name] = "已结束" if not proc.returncode else "异常退出"
            elif name in missing:
                statuses[name] = "接收停顿" if name in self.received else "等待数据"
            else:
                statuses[name] = "接收中"
                self.received.add(name)
        if self.stop_at is None and self.phase in ("连接中", "录制中"):
            lost = [k for k in NAMES if statuses[k] in ("接收停顿", "异常退出", "已结束")]
            if "戒指中断" in missing or "戒指日志" in missing:
                lost.append("戒指数据边界")
            if lost:
                self.warn("、".join(lost) + " 出现中断")
            if self.watch.started is None and len(self.received) == 3 and not missing:
                self.watch.started = now
            if now >= self.watch.deadline:
                self.stop("达到时长上限")
        return statuses, max(0, (self.watch.deadline - now) // 10**9)

    def acquire(self, f):
        directory = self.ep / "dual_run"
        try:
            for name, cmd in commands(self.ep, f).items():
                with (directory / (name + ".log")).open("xb") as log:
                    self.children[name] = subprocess.Popen(
                        cmd,
                        stdout=log,
                        stderr=subprocess.STDOUT,
                        env=dict(os.environ, HMOTION_STOP_FILE=str(self.stop_file.resolve())),
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
            self.phase = "录制中"
            while any(p.poll() is None for p in self.children.values()):
                if self.stop_at is None and time.perf_counter_ns() >= self.watch.deadline:
                    self.stop("达到时长上限")
                if self.stop_at and time.perf_counter() - self.stop_at > 45:
                    raise TimeoutError("设备未及时退出，检查原件是否完整")
                time.sleep(0.15)
        except Exception as exc:
            self.error.append(str(exc))
        finally:
            for key, child in self.children.items():
                if child.poll() is None:
                    child.terminate()
                    child.wait(timeout=5)
                    self.error.append(key + " 被强制停止")
        self.phase = "整理中"
        outcome = dict(
            ended=session.stamp(),
            exit_codes={n: p.returncode for n, p in self.children.items()},
            errors=self.error,
        )
        write(directory / "capture_result.json", outcome)
        req = read(directory / "request.json")
        proc = dual_capture.process_episode(
            self.ep,
            "dual01",
            "dual01",
            "dual01",
            req["origin"]["host_monotonic_ns"],
            req["origin"]["host_utc_ns"],
        )
        end = read(self.stop_file).get("host_monotonic_ns", outcome["ended"]["host_monotonic_ns"])
        actual = (end - self.watch.start) / 1e9
        issues = dual_capture.quality_issues(proc, actual)
        issues.extend(pressure_issues(self.ep))
        if not proc.get("integrity", {}).get("modality_present", {}).get("fingertip_force"):
            issues.append("压力原始记录未通过校验")
        if any(outcome["exit_codes"].values()) or self.error:
            issues.append("设备采集未完整结束")
        if self.alarm:
            issues.append(self.alarm["reason"])
        outcome.update(
            quality_issues=issues,
            engineering_capture_ok=not issues,
            synchronization="unverified",
            actual_seconds=actual,
            completed=not self.error and not any(outcome["exit_codes"].values()),
        )
        write(directory / "result.json", outcome)
        self.phase = "已保存"
        return outcome


def import_video(ep, source, threshold=128):
    """Keep mismatches for independent playback. Never overwrite an earlier import."""
    ep = session.require_episode(ep)
    source = Path(source)
    if source.suffix.lower() != ".mp4" or not source.is_file():
        raise ValueError("请选择本试次的 MP4 文件")
    if not 1 <= threshold <= 254:
        raise ValueError("亮度阈值应在 1 到 254 之间")
    number = 1
    while any((ep / d / f"nano{number:02d}").exists() for d in ("attachments/camera", "camera_derived")):
        number += 1
    camera = f"nano{number:02d}"
    record = session.attach(
        SimpleNamespace(episode=ep, modality="camera", file=source, attachment_id=camera)
    )
    raw = Path(record["attachment"]) / record["raw_file"]
    log = ep / "markers.jsonl"
    if log.exists():
        run = read(ep / "dual_run/request.json")
        try:
            import json

            events = [json.loads(line) for line in log.read_text(encoding="utf8").splitlines()]
            if not events or any(
                e["clock"] != run["clock"] or e["host_monotonic_ns"] < run["origin"]["host_monotonic_ns"]
                for e in events
            ):
                log = None
        except (ValueError, KeyError, TypeError):
            log = None
    else:
        log = None
    result = nano_sync.analyze(raw, ep / "camera_derived" / camera, log, threshold)
    if record["sha256"] != result["sha256"]:
        raise ValueError("视频校验失败，请检查该试次附件")
    return camera, result


def audit(ep, camera=None):
    result = session.status(SimpleNamespace(episode=ep))
    verified = result["modality_present"]
    if camera:
        report = read(ep / "camera_derived" / code(camera) / "report.json")
        raw = read(ep / "attachments/camera" / camera / "attachment.json")
        ok = any(
            item["modality"] == "camera" and item["attachment_id"] == camera and item["raw_verified"]
            for item in result["attachments"]
        )
        if (report and report.get("sha256") != raw.get("sha256")) or not ok:
            raise ValueError("选中录像与分析文件校验不一致")
        if report.get("mapping", {}).get("status") == "display_proxy_only":
            if not camera_clock_ok(ep, report):
                raise ValueError("同步标记已变更，不能沿用本次视频时间映射")
    return verified
