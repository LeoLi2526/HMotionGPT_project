"""Local four-modal acquisition workstation. No hardware is opened on launch."""

import json
import os
from pathlib import Path
import queue
import sys
import threading
import time
import tkinter as tk
from tkinter import ttk, messagebox, filedialog, simpledialog

import four_session as fs
from four_replay import Replay

BG, INK, MUTED, TEAL, NAVY = "#f1f5f9", "#142d41", "#526a7c", "#087f75", "#10293c"
WHITE, LINE, RED, GOLD = "#ffffff", "#d9e4eb", "#b53932", "#a06014"
FONT = "Microsoft YaHei UI"
OPTIONS = {
    "purpose": {"设备检查": "engineering", "试采": "pilot", "正式记录": "research"},
    "wear_side": {"未知": "unknown", "右前臂": "right", "左前臂": "left"},
    "ring_mount": {"未知": "unknown", "已佩戴": "worn", "未佩戴": "unworn", "裸板": "bare_board"},
    "ring_hand": {"未知": "unknown", "右手": "right", "左手": "left"},
    "ring_finger": dict(
        zip(
            ["未知", "拇指", "食指", "中指", "无名指", "小指"],
            ["unknown", "thumb", "index", "middle", "ring", "little"],
        )
    ),
    "ring_fit": {"未知": "unknown", "稳固": "stable", "偏松": "loose"},
    "ring_power": {"未知": "unknown", "电池": "battery", "有线": "tethered"},
}


def label(parent, text, size=10, color=INK, bold=False, **kw):
    return tk.Label(
        parent,
        text=text,
        fg=color,
        bg=parent.cget("bg"),
        font=(FONT, size, "bold" if bold else "normal"),
        anchor="w",
        **kw,
    )


def button(parent, title, fn, primary=False, danger=False):
    bg, fg = (TEAL, WHITE) if primary else ("#e7eff4", INK)
    if danger:
        bg, fg = "#ffe9e6", RED
    return tk.Button(
        parent,
        text=title,
        command=fn,
        font=(FONT, 10, "bold"),
        cursor="hand2",
        bg=bg,
        fg=fg,
        relief="flat",
        bd=0,
        padx=13,
        pady=7,
        activebackground="#0b6c66" if primary else "#d6e6ec",
        activeforeground=fg,
        disabledforeground="#90a3b3",
    )


def card(parent):
    return tk.Frame(parent, bg=WHITE, highlightthickness=1, highlightbackground=LINE, padx=16, pady=12)


def minutes(seconds):
    return f"{int(seconds)//60:02d}:{int(seconds)%60:02d}"


def trial_state(ep):
    result = fs.read(ep / "dual_run/result.json")
    if (ep / "markers.alarm.json").exists() or result.get("quality_issues"):
        return "需复核"
    if not result:
        return "其他记录"
    return "待核对" if fs.cameras(ep) else "待导入"


class App:
    def __init__(self, root, storage=fs.ROOT):
        self.root, self.storage = root, storage
        self.busy = False
        self.run = self.flash = self.selected = None
        self.retry = None
        self.messages = queue.Queue()
        self.alarmed = False
        self.fields, self.vars, self.locked = {}, {}, []
        self.rows = {}
        root.title("HMotion   /   四模态采集工作台")
        root.configure(bg=BG)
        root.geometry(
            f"{min(1330,root.winfo_screenwidth()-60)}x{min(860,root.winfo_screenheight()-100)}"
        )
        root.minsize(980, 620)
        root.protocol("WM_DELETE_WINDOW", self.exit)
        root.report_callback_exception = self.fault
        root.option_add("*TCombobox*Listbox.font", (FONT, 10))
        style = ttk.Style(root)
        style.theme_use("clam")
        style.configure("TEntry", padding=5, fieldbackground=WHITE, bordercolor=LINE)
        style.configure("TCombobox", padding=5, arrowsize=13, bordercolor=LINE)
        style.map("TCombobox", fieldbackground=[("readonly", WHITE)])
        style.configure(
            "Treeview", background=WHITE, fieldbackground=WHITE, font=(FONT, 10), rowheight=35
        )
        style.configure("Treeview.Heading", font=(FONT, 10, "bold"), padding=6)
        style.map("Treeview", background=[("selected", "#d2f0ed")], foreground=[("selected", INK)])
        top = tk.Frame(root, bg=NAVY, padx=20, pady=9)
        top.pack(fill="x")
        label(top, "HMotion", 18, WHITE, True).pack(side="left", padx=(0, 7))
        label(top, "四模态采集", 11, "#a7c4d3").pack(side="left", padx=(0, 32))
        self.nav = []
        for i, title in enumerate(["采集工作台", "被试与试次", "同步回放"]):
            b = button(top, title, lambda i=i: self.page(i))
            b.pack(side="left", padx=3)
            self.nav.append(b)
        self.head = label(top, "本机存储", 10, "#a4e3da")
        self.head.pack(side="right")
        self.foot = label(root, "", 10, MUTED)
        self.foot.pack(side="bottom", fill="x", padx=18, pady=(0, 7))
        self.pages = [tk.Frame(root, bg=BG) for _ in range(3)]
        self.build_form(self.pages[0])
        self.build_library(self.pages[1])
        self.build_replay(self.pages[2])
        self.reload()
        self.refresh_ports()
        self.page(0)
        self.timer = root.after(100, self.poll)
        root.bind("<Destroy>", self.cleanup, add="+")

    def cleanup(self, event):
        if event.widget is self.root and self.timer:
            self.root.after_cancel(self.timer)
            self.timer = None

    def fault(self, kind, exc, tb):
        import traceback

        traceback.print_exception(kind, exc, tb)
        messagebox.showerror("未完成操作", str(exc), parent=self.root)

    def say(self, text, error=False):
        self.foot.config(text=text.replace("\n", " ")[:106], fg=RED if error else MUTED)

    def page(self, index):
        if self.busy:
            return
        if index != 2:
            self.replay.close()
        for i, p in enumerate(self.pages):
            p.pack_forget()
            self.nav[i].configure(bg=TEAL if index == i else NAVY, fg=WHITE if index == i else "#bad0dd")
        self.pages[index].pack(fill="both", expand=True, padx=16, pady=12)
        if index == 1:
            self.reload()
        if index == 2:
            self.open_replay()

    def field(self, parent, key, title, r, c=0, span=1, choices=None, value="", edit=False):
        box = tk.Frame(parent, bg=WHITE)
        box.grid(row=r, column=c, columnspan=span, sticky="ew", padx=5, pady=3)
        label(box, title, 9, MUTED).pack(fill="x")
        var = tk.StringVar(self.root, value)
        self.vars[key] = var
        if key in OPTIONS:
            choices = list(OPTIONS[key])
            var.set(choices[0])
        kw = dict(textvariable=var, width=9, font=(FONT, 10))
        if choices is None:
            w = ttk.Entry(box, **kw)
        else:
            w = ttk.Combobox(box, values=choices, state="normal" if edit else "readonly", **kw)
        w.pack(fill="x", pady=(2, 0))
        if isinstance(w, ttk.Combobox):
            w.bind("<MouseWheel>", lambda _: "break")
        self.fields[key] = w
        self.locked.append((w, str(w["state"])))
        return w

    def build_form(self, page):
        canvas = tk.Canvas(page, bg=BG, highlightthickness=0)
        scroll = ttk.Scrollbar(page, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        canvas.pack(fill="both", expand=True)
        body = tk.Frame(canvas, bg=BG)
        win = canvas.create_window((0, 0), window=body, anchor="nw")

        def resize(e=None):
            canvas.itemconfigure(win, width=canvas.winfo_width())
            canvas.configure(scrollregion=canvas.bbox("all"))

        canvas.bind("<Configure>", resize)
        body.bind("<Configure>", resize)

        def wheel(e):
            if canvas.winfo_ismapped() and body.winfo_height() > canvas.winfo_height():
                canvas.yview_scroll(-int(e.delta / 120), "units")

        self.root.bind("<MouseWheel>", wheel)
        self.form_canvas = canvas
        body.columnconfigure(0, weight=10, uniform="main")
        body.columnconfigure(1, weight=11, uniform="main")
        left = card(body)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 7))
        for i in range(3):
            left.columnconfigure(i, weight=1, uniform="ids")
        label(left, "01    试次登记", 13, INK, True).grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, 6)
        )
        self.visit_btn = button(left, "新场次", self.new_visit)
        self.visit_btn.grid(row=0, column=2, sticky="e")
        self.locked.append((self.visit_btn, "normal"))
        self.field(left, "subject", "被试编号 · 可新填", 1, choices=[], edit=True)
        self.field(left, "session", "场次 · 可新填", 1, 1, choices=[], value=fs.stamp_id(), edit=True)
        self.field(left, "trial", "试次编号", 1, 2, value="T001")
        for key in ("subject", "session"):
            for event in ("<<ComboboxSelected>>", "<FocusOut>"):
                self.fields[key].bind(event, lambda e, k=key: self.changed(k))
        self.last_subject = ""
        self.last_session = self.get("session")
        self.field(left, "task", "任务名称", 2, 0, 2)
        self.field(left, "purpose", "记录类型", 2, 2)
        self.field(left, "wear_side", "臂环位置", 3)
        self.field(left, "ring_mount", "戒指状态", 3, 1)
        self.field(left, "ring_power", "戒指供电", 3, 2)
        for i, (key, t) in enumerate(
            [("ring_hand", "佩戴手"), ("ring_finger", "手指"), ("ring_fit", "松紧")]
        ):
            self.field(left, key, t, 4, i)
        self.field(left, "channels", "拇指至小指通道 · 未确认留空", 5, 0, 2)
        self.field(left, "ring_orientation", "朝向 · 选填", 5, 2)
        self.field(left, "notes", "备注 · 机位、接线、动作要求等", 6, 0, 3)
        self.field(left, "consent_scope", "同意范围", 7, 0, 2)
        self.field(left, "seconds", "上限（秒）", 7, 2, value="300")
        self.consent = tk.BooleanVar(value=False)
        check = tk.Checkbutton(
            left,
            text="已核对本次采集同意与使用范围",
            font=(FONT, 10),
            bg=WHITE,
            variable=self.consent,
            fg=INK,
            activebackground=WHITE,
        )
        check.grid(row=8, column=0, columnspan=3, sticky="w", pady=5)
        self.locked.append((check, "normal"))
        self.info = label(left, "换人、重戴或跨时段时新建场次。", 9, MUTED)
        self.info.grid(row=9, column=0, columnspan=3, sticky="w")
        right = tk.Frame(body, bg=BG)
        right.grid(row=0, column=1, sticky="nsew", padx=(7, 1))
        dev = card(right)
        dev.pack(fill="x")
        dev.columnconfigure(0, weight=1, uniform="c")
        dev.columnconfigure(1, weight=1, uniform="c")
        label(dev, "02    连接设备", 13, INK, True).grid(row=0, column=0, sticky="w")
        refresh = button(dev, "刷新串口", self.refresh_ports)
        refresh.grid(row=0, column=1, sticky="e")
        self.locked.append((refresh, "normal"))
        self.field(dev, "port", "前臂肌电  /  CH340", 1, choices=[])
        self.field(dev, "force", "指尖压力  /  CMCU", 1, 1, choices=[])
        self.field(
            dev, "address", "戒指 BLE · 可手填地址", 2, 0, choices=[], edit=True, value=fs.ring_default()
        )
        scan = button(dev, "扫描附近戒指", self.scan)
        scan.grid(row=2, column=1, sticky="se", pady=3)
        self.locked.append((scan, "normal"))
        label(dev, "Nano 独立录像。启动采集后，等三路收数再拍首标。", 9, MUTED).grid(
            row=3, column=0, columnspan=2, sticky="w", pady=(7, 0)
        )
        live = card(right)
        live.pack(fill="both", expand=True, pady=(12, 0))
        header = tk.Frame(live, bg=WHITE)
        header.pack(fill="x")
        label(header, "03    同步采集", 13, INK, True).pack(side="left")
        self.clock = label(header, "待开始", 12, TEAL, True)
        self.clock.pack(side="right")
        row = tk.Frame(live, bg=WHITE)
        row.pack(fill="x", pady=9)
        self.tiles = {}
        self.ages = {}
        for i, k in enumerate((*fs.NAMES, "Nano")):
            row.columnconfigure(i, weight=1, uniform="tile")
            tile = tk.Frame(row, bg=BG, padx=6, pady=6)
            tile.grid(row=0, column=i, sticky="ew", padx=2)
            label(tile, k, 9, MUTED).pack()
            self.tiles[k] = label(tile, "待连接" if i < 3 else "手动录像", 10, INK, True)
            self.tiles[k].pack()
            self.ages[k] = label(tile, "—" if i < 3 else "拍完后导入", 9, MUTED)
            self.ages[k].pack()
        self.banner = label(
            live, "连接后立即保存三路原始数据。", 10, TEAL, True, wraplength=410, justify="left"
        )
        self.banner.pack(fill="x", pady=(0, 8))
        controls = tk.Frame(live, bg=WHITE)
        controls.pack(fill="x")
        self.start_btn = button(controls, "连接并采集", self.start, True)
        self.flash_btn = button(controls, "拍摄首标", self.open_flash)
        self.note_btn = button(controls, "记事件", self.event)
        self.stop_btn = button(controls, "停止保存", self.stop, danger=True)
        for i, b in enumerate((self.start_btn, self.flash_btn, self.note_btn, self.stop_btn)):
            controls.columnconfigure(i, weight=1)
            b.grid(row=0, column=i, sticky="ew", padx=2)
            if i:
                b.config(state="disabled")
        self.log = tk.Listbox(
            live, height=4, font=(FONT, 9), bg=WHITE, fg=MUTED, bd=0, highlightthickness=0
        )
        self.log.pack(fill="both", expand=True, pady=(9, 0))
        self.log.insert("end", "录制完成后，前往「被试与试次」导入 MP4。")

    def get(self, k):
        return self.vars[k].get().strip()

    def new_visit(self):
        self.vars["session"].set(fs.stamp_id())
        self.changed("session", True)

    def changed(self, key, force=False):
        if self.busy:
            return
        subject, visit = self.get("subject"), self.get("session")
        if key == "subject" and (force or subject != self.last_subject):
            self.last_subject = subject
            self.fields["session"]["values"] = (
                fs.names(self.storage / subject) if subject in fs.names(self.storage) else []
            )
            self.vars["consent_scope"].set("")
            self.vars["task"].set("")
            self.new_visit()
        elif key == "session" and (force or visit != self.last_session):
            self.last_session = visit
            self.retry = None
            self.consent.set(False)
            for k in ("notes", "channels", "ring_orientation"):
                self.vars[k].set("")
            for k in OPTIONS:
                self.vars[k].set(next(iter(OPTIONS[k])))
            self.vars["trial"].set("T001")
            self.info.config(text="换人、重戴或跨时段时新建场次。")
            if subject in fs.names(self.storage) and visit in fs.names(self.storage / subject):
                self.vars["trial"].set(fs.next_trial(self.storage / subject / visit))

    def refresh_ports(self):
        ports = fs.serial_ports()
        for name, k in [("臂环", "port"), ("压力", "force")]:
            self.fields[k]["values"] = ports[name]
            if self.get(k) not in ports[name]:
                self.vars[k].set(ports[name][0] if len(ports[name]) == 1 else "")
        self.say("已按 USB 标识筛选串口。请关闭占用设备的厂商软件，压力板保持在数据查看页。")

    def scan(self):
        def found(devices):
            values = [d["address"] for d in devices]
            self.fields["address"]["values"] = values
            if len(values) == 1 and not self.get("address"):
                self.vars["address"].set(values[0])
            self.say(f"发现 {len(values)} 枚戒指。请核对地址，已配对的戒指也可手填。")

        self.background(fs.scan, found, "扫描戒指中，约 5 秒…")

    def freeze(self, busy):
        self.busy = busy
        self.tree.state(["disabled" if busy else "!disabled"])
        if not busy and self.selected:
            self.restore_selection()
        for w, normal in self.locked:
            w.configure(state="disabled" if busy else normal)
        for b in [self.start_btn, *self.nav]:
            b.config(state="disabled" if busy else "normal")

    def background(self, work, done, text):
        if self.busy:
            return
        self.freeze(True)
        self.say(text)

        def perform():
            try:
                result = work()
                self.messages.put((done, result, None))
            except Exception as error:
                self.messages.put((done, None, error))

        threading.Thread(target=perform, daemon=False).start()

    def event(self):
        if not self.run or self.run.stop_at:
            return
        t = fs.mark(self.run.ep, "手动事件")
        self.record("手动事件已保存", t["host_monotonic_ns"])

    def record(self, msg, now=None):
        elapsed = ((now or time.perf_counter_ns()) - self.run.watch.start) / 1e9
        self.log.insert("end", f"{elapsed:7.2f} s    {msg}")
        self.log.see("end")

    def start(self):
        if self.busy:
            return
        self.changed("subject")
        self.changed("session")
        f = {k: self.get(k) for k in self.vars}
        f.update({k: values[f[k]] for k, values in OPTIONS.items()})
        f.update(consent=self.consent.get(), retry_of=self.retry)
        fs.check_form(f, fs.serial_ports())
        if self.retry and self.retry.split("/")[:2] != [f["subject"], f["session"]]:
            raise ValueError("重测关联与当前被试场次不一致。")
        self.guard = fs.exclusive(self.storage)
        self.guard.__enter__()
        try:
            ep = fs.prepare(self.storage, f)
            self.run = fs.Run(ep)
        except FileExistsError:
            self.guard.__exit__(None, None, None)
            raise ValueError("本次编号已有记录。请改用新的试次编号，原数据已保留。") from None
        except Exception:
            self.guard.__exit__(None, None, None)
            raise
        self.alarmed = False
        self.groups = 0
        self.last = {}
        self.log.delete(0, "end")
        self.head.config(text=f"{f['subject']}   /   {f['trial']}")
        self.banner.config(text="正在连接，等三路收到数据再开始拍摄。", fg=TEAL)
        self.record("已创建独立试次")
        self.stop_btn.config(state="normal")
        self.note_btn.config(state="normal")
        self.flash_btn.config(text="拍摄首标", state="disabled")
        self.tiles["Nano"].config(text="手动录像", fg=MUTED)
        self.form_canvas.yview_moveto(1)
        self.background(
            lambda: self.run.acquire(f),
            self.saved,
            "正在记录。Nano 开录后点击「拍摄首标」，结束前再拍尾标。",
        )

    def stop(self):
        if self.run and not self.run.stop_at:
            if self.groups < 2 and not messagebox.askyesno(
                "标记未完成", "还没拍全首尾标记。仍然停止并保留已有数据？", parent=self.root
            ):
                return
            if self.run and not self.run.stop_at:
                self.run.stop()

    def poll(self):
        self.timer = None
        try:
            if self.run:
                try:
                    self.monitor()
                except OSError as exc:
                    self.banner.config(text="记录监测异常，请停止检查存储设备。", fg=RED)
                    self.say(str(exc), True)
            while not self.messages.empty():
                done, result, error = self.messages.get_nowait()
                self.freeze(False)
                if self.run:
                    self.saved(result or {})
                elif not error:
                    done(result)
                if error:
                    self.say(str(error), True)
                    messagebox.showerror("操作未完成", str(error), parent=self.root)
        finally:
            if self.root.winfo_exists():
                self.timer = self.root.after(250, self.poll)

    def monitor(self):
        run = self.run
        status, left = run.tick()
        for name, s in status.items():
            latest = run.watch.latest.get(name)
            age = (time.perf_counter_ns() - latest[0]) / 1e9 if latest else None
            self.ages[name].config(text=f"{age:.2f} 秒前" if age is not None else "—")
            if self.last.get(name) != s:
                self.tiles[name].config(text=s, fg=TEAL if s == "接收中" else GOLD)
                self.record(name + "  " + s)
        self.last = status
        if run.alarm and not self.alarmed:
            self.alarmed = True
            self.record(run.alarm["reason"])
            self.root.bell()
        alert = run.alarm
        info = "请停止动作并重测 · " + alert["reason"] if alert else "等待三路接收"
        ready = all(s == "接收中" for s in status.values())
        self.clock.config(text="剩余 " + minutes(left))
        closing = run.stop_at is not None or run.phase in ("整理中", "已保存")
        if closing:
            info = "正在保存原件与核对时间，请稍候…"
            self.stop_btn.config(state="disabled")
            self.note_btn.config(state="disabled")
        elif not alert:
            if self.groups == 2:
                info = "两组标记已保存。请停录 Nano，再点击停止保存。"
            elif self.groups == 1:
                info = "动作结束后，请让 Nano 对准屏幕拍尾标。"
            elif left < 120:
                info = "不足 120 秒，请停止保存并新建试次。"
            elif ready:
                info = "已收到三路数据。请先开启 Nano 录像，再拍首标。"
        enabled = self.groups == 1 or (self.groups == 0 and ready and left >= 120 and not alert)
        self.flash_btn.config(
            state="normal" if enabled and not closing and not self.flash else "disabled"
        )
        self.banner.config(text=info, fg=RED if alert else TEAL)
        if self.flash:
            self.flash_status.config(
                text=info + "    " + minutes(left), fg="#ffb29f" if alert else "#94eadc"
            )
            if closing:
                self.hide_flash()

    def saved(self, outcome):
        self.hide_flash()
        run = self.run
        self.guard.__exit__(None, None, None)
        self.run = None
        self.search.set("")
        self.selected = run.ep
        self.retry = None
        self.consent.set(False)
        self.head.config(text="本机存储")
        for w in (self.note_btn, self.stop_btn, self.flash_btn):
            w.config(state="disabled")
        self.vars["trial"].set(fs.next_trial(run.ep.parent))
        self.clock.config(text="已结束")
        self.banner.config(text="记录位于试次库。请核对质量，并导入本轮视频。", fg=TEAL)
        for k in fs.NAMES:
            self.tiles[k].config(text="已停止", fg=MUTED)
            self.ages[k].config(text="—")
        self.page(1)
        self.say(
            "记录已保留。请核对缺口与录像，必要时点击「重测此试次」。",
            not outcome.get("engineering_capture_ok"),
        )

    def open_flash(self):
        if self.flash or not self.run or self.groups >= 2:
            return
        win = self.flash = tk.Toplevel(self.root, bg="#111a22")
        win.attributes("-fullscreen", True)
        win.grab_set()
        win.focus_force()
        self.flashing = False
        self.flash_title = label(win, "对准中央黑框，按空格开始。Esc 返回", 18, WHITE, True)
        self.flash_title.place(relx=0.5, rely=0.1, anchor="center")
        self.patch = tk.Frame(win, bg="black")
        self.patch.place(relx=0.5, rely=0.5, anchor="center", relwidth=0.58, relheight=0.58)
        self.flash_status = label(win, "", 13, WHITE)
        self.flash_status.place(relx=0.5, rely=0.89, anchor="center")
        win.bind("<space>", self.trigger)
        win.bind("<Escape>", lambda _: self.hide_flash() if not self.flashing else None)
        win.protocol("WM_DELETE_WINDOW", lambda: self.hide_flash() if not self.flashing else None)

    def hide_flash(self):
        if self.flash:
            self.flash.destroy()
            self.flash = None

    def trigger(self, event=None):
        if not self.run or self.flashing or self.groups >= 2 or self.run.stop_at:
            return
        if not self.groups:
            now = time.perf_counter_ns()
            ok, msg = self.run.watch.check(now, trigger=True)
            if self.run.watch.alarm:
                self.run.warn("、".join(self.run.watch.alarm["missing"]) or "录制到期")
            if not ok or self.run.alarm or self.run.watch.deadline - now < 120 * 10**9:
                self.flash_title.config(text="暂不能开始，按 Esc 返回检查设备")
                return
        self.flashing = True
        self.flash_title.config(text="保持镜头对准中央")
        self.flash.after(850, self.edge, 0)

    def edge(self, i):
        if not self.flash or not self.run:
            return
        before = time.perf_counter_ns()
        self.patch.config(bg="white" if i % 2 == 0 else "black")
        self.patch.update_idletasks()
        data = dict(
            group=self.groups,
            edge=i,
            request_ns=before,
            host_monotonic_ns=time.perf_counter_ns(),
            host_utc_ns=time.time_ns(),
            clock=time.get_clock_info("perf_counter").implementation,
        )
        with (self.run.ep / "markers.jsonl").open(
            "x" if not (i or self.groups) else "a", encoding="utf8"
        ) as f:
            f.write(json.dumps(data) + "\n")
        if i < 5:
            self.flash.after(fs.nano_sync.PATTERNS[self.groups][i], self.edge, i + 1)
            return
        self.groups += 1
        self.record("首标完成" if self.groups == 1 else "尾标完成")
        self.tiles["Nano"].config(text=f"标记 {self.groups}/2", fg=TEAL)
        self.flash_btn.config(text="拍摄尾标" if self.groups == 1 else "标记完成")
        self.flashing = False
        self.flash_title.config(
            text=(
                "标记完成。开始任务，结束后对准黑框按空格。Esc 返回"
                if self.groups == 1
                else "尾标完成。保持两秒后停止录像，按 Esc 返回。"
            )
        )
        if self.groups == 1:
            self.flash.unbind("<space>")
            self.flash.after(1200, lambda: self.flash.bind("<space>", self.trigger))

    def build_library(self, page):
        bar = tk.Frame(page, bg=BG)
        bar.pack(fill="x", pady=(0, 9))
        label(bar, "试次库", 15, INK, True).pack(side="left", padx=(0, 18))
        self.search = tk.StringVar()
        filterbox = ttk.Entry(bar, textvariable=self.search, font=(FONT, 10), width=24)
        filterbox.pack(side="left")
        self.search.trace_add("write", lambda *_: self.reload())
        label(bar, "  搜索被试、场次或任务", 9, MUTED).pack(side="left")
        self.archive_buttons = []
        for title, fn in [("登记被试", self.add_subject), ("刷新", self.reload)]:
            b = button(bar, title, fn)
            b.pack(side="right", padx=3)
            self.archive_buttons.append(b)
        area = tk.Frame(page, bg=BG)
        area.pack(fill="both", expand=True)
        box = tk.Frame(area, bg=WHITE)
        box.pack(side="left", fill="both", expand=True, padx=(0, 10))
        cols = ["subject", "session", "trial", "task", "state"]
        self.tree = ttk.Treeview(box, columns=cols, show="headings", selectmode="browse", height=10)
        for field, title, width in zip(
            cols, ["被试", "场次", "试次", "任务", "状态"], [102, 157, 66, 143, 80]
        ):
            self.tree.heading(field, text=title)
            self.tree.column(field, width=width, anchor="center", minwidth=45)
        sc = ttk.Scrollbar(box, command=self.tree.yview)
        self.tree.configure(yscrollcommand=sc.set)
        sc.pack(side="right", fill="y")
        self.tree.pack(fill="both", expand=True)
        self.tree.bind("<<TreeviewSelect>>", self.choose)
        for seq in ("<ButtonPress-1>", "<KeyPress>", "<B1-Motion>"):
            self.tree.bind(seq, lambda _: "break" if self.busy else None)
        self.tree.bind("<Double-1>", lambda _: self.page(2) if not self.busy else None)
        side = card(area)
        side.pack(side="right", fill="y")
        self.detail_head = label(side, "选择试次", 13, INK, True)
        self.detail_head.pack(fill="x")
        self.camera = ttk.Combobox(side, width=17, state="readonly", font=(FONT, 10))
        self.camera.pack(fill="x", pady=6)
        self.camera.bind("<<ComboboxSelected>>", lambda _: self.describe())
        self.details = tk.Text(
            side,
            bg=WHITE,
            fg=INK,
            font=(FONT, 10),
            wrap="word",
            width=43,
            height=10,
            bd=0,
            padx=1,
            pady=7,
            spacing3=5,
        )
        self.details.pack(fill="both", expand=True)
        for buttons in [
            [("导入 MP4 并对时", self.attach), ("同步回放", lambda: self.page(2))],
            [("校验原件", self.verify), ("打开目录", self.folder)],
            [("同场次下一条", self.continue_visit), ("重测此试次", lambda: self.continue_visit(True))],
        ]:
            line = tk.Frame(side, bg=WHITE)
            line.pack(fill="x", pady=3)
            for i, (title, fn) in enumerate(buttons):
                b = button(line, title, fn, primary=title == "同步回放")
                b.pack(side="left", expand=True, fill="x", padx=2)
                self.archive_buttons.append(b)
        self.locked.extend((b, "normal") for b in self.archive_buttons)
        self.locked.extend([(filterbox, "normal"), (self.camera, "readonly")])

    def reload(self):
        if self.busy:
            return
        self.fields["subject"]["values"] = fs.names(self.storage)
        if self.get("subject") in fs.names(self.storage):
            self.fields["session"]["values"] = fs.names(self.storage / self.get("subject"))
        query = self.search.get().lower().strip()
        self.tree.delete(*self.tree.get_children())
        self.rows.clear()
        chosen = None
        for ep, meta in sorted(
            fs.trials(self.storage),
            key=lambda p: p[1].get("created", {}).get("host_utc_ns", 0),
            reverse=True,
        ):
            values = (*ep.parts[-3:], meta.get("task", ""), trial_state(ep))
            if query and query not in " ".join(values).lower():
                continue
            item = self.tree.insert("", "end", values=values)
            self.rows[item] = ep
            if ep == self.selected:
                chosen = item
        if self.rows:
            chosen = chosen or next(iter(self.rows))
            self.tree.selection_set(chosen)
            self.tree.see(chosen)
        self.choose()

    def restore_selection(self):
        for key, path in self.rows.items():
            if path == self.selected:
                if self.tree.selection() != (key,):
                    self.tree.selection_set(key)
                break

    def choose(self, event=None):
        items = self.tree.selection()
        ep = self.rows.get(items[0]) if items else None
        if self.busy:
            self.restore_selection()
            return
        previous = self.camera.get() if self.selected == ep else ""
        self.selected = ep
        ids = fs.cameras(ep) if ep else []
        self.camera["values"] = ids
        self.camera.set(previous if previous in ids else ids[0] if ids else "")
        self.describe()

    def describe(self):
        ep = self.selected
        lines = []
        self.detail_head.config(text="选择试次")
        if ep:
            self.detail_head.config(text=("  /  ".join(ep.parts[-3::2]))[:34])
            meta = fs.read(ep / "episode.json")
            result = fs.read(ep / "dual_run/result.json")
            arm = fs.read(ep / "derived/dual01/qc.json")
            ring = fs.read(ep / "ring_derived/dual01/qc.json")
            pressure = fs.read(ep / "pressure_captures/P001/report.json")
            info = fs.read(ep / "workstation.json")
            created = meta.get("created", {}).get("host_utc_ns", 0)
            if created:
                lines.append(time.strftime("%Y-%m-%d   %H:%M:%S", time.localtime(created / 1e9)))
            lines.append("任务   " + meta.get("task", ""))
            if info.get("retry_of"):
                lines.append("重测自   " + info["retry_of"])
            lines.extend(
                [
                    "肌电   %s 行      IMU   %s 组"
                    % (arm.get("valid_rows", "—"), ring.get("imu_samples", "—")),
                    "压力   %s 帧    ·    AD 原值" % pressure.get("valid_ad_replies", "—"),
                ]
            )
            if info.get("finger_channels"):
                lines.append("拇指至小指   " + str(info["finger_channels"]))
            cam = fs.camera_report(ep, self.camera.get())
            mapping = cam.get("mapping", {})
            if cam:
                lines.append(f"视频   {cam.get('frames')} 帧    ·    {cam.get('nominal_rate')} fps")
            if mapping.get("status") == "display_proxy_only":
                err = " / ".join(f"{x/1e6:+.2f}" for x in mapping.get("held_out_rising_residual_ns", []))
                lines.extend(["首尾配对成功   ·   仅标记之间映射", "留出事件残差   " + err + " ms"])
            elif self.camera.get():
                lines.append("视频仅独立播放   " + mapping.get("reason", "未配对"))
            else:
                lines.append("等待本试次 Nano 视频")
            issues = fs.review_messages(ep, result.get("quality_issues", []))
            if trial_state(ep) == "需复核":
                alarm = fs.read(ep / "markers.alarm.json")
                lines.append("⚠  需复核或重测   " + alarm.get("reason", "采集存在异常"))
            pc = fs.read(ep / "dual_derived/dual01/pc_map/mapping.json")
            lines.append("肌电与戒指   " + ("设备钟估计" if pc else "电脑接收时间参考"))
            lines.append("同步精度未验证。压力按电脑接收时间。")
            if meta.get("notes"):
                lines.append("备注   " + meta["notes"])
            if issues:
                overlap = "receive overlap below 80 percent of requested duration"
                lines.append("检查记录\n" + "\n".join(
                    "臂环与戒指共同接收时长不足本次记录的 80%" if i == overlap else str(i)
                    for i in issues))
        self.details.config(state="normal")
        self.details.delete("1.0", "end")
        self.details.insert("end", "\n".join(lines) or "没有匹配记录。可以登记新被试。")
        self.details.config(state="disabled")

    def add_subject(self):
        value = simpledialog.askstring("登记被试", "被试编号（如 P001），无需填写姓名", parent=self.root)
        if value:
            pid = fs.code(value)
            fs.register(self.storage, pid)
            self.reload()
            self.vars["subject"].set(pid)
            self.changed("subject", True)
            self.page(0)
            self.say("被试已登记。核对佩戴信息和同意范围后可开始采集。")

    def continue_visit(self, retry=False):
        if not self.selected:
            return
        ep = self.selected
        m = fs.read(ep / "episode.json")
        info = fs.read(ep / "workstation.json")
        sub, visit, _ = ep.parts[-3:]
        self.vars["subject"].set(sub)
        self.changed("subject", True)
        self.vars["session"].set(visit)
        self.changed("session", True)
        self.vars["task"].set(m.get("task", ""))
        self.vars["consent_scope"].set(m.get("consent_scope", ""))
        self.vars["channels"].set(",".join(map(str, info.get("finger_channels") or [])))
        wear = m.get("ring_wear", {})
        context = m.get("acquisition_context", {})
        for key, options in OPTIONS.items():
            value = m.get(key, context.get(key, wear.get(key.removeprefix("ring_"))))
            if key == "ring_mount":
                value = info.get(key, value)
            self.vars[key].set(next((k for k, v in options.items() if v == value), next(iter(options))))
        self.vars["ring_orientation"].set(
            wear.get("orientation", "") if wear.get("orientation") != "unknown" else ""
        )
        if retry:
            self.retry = "/".join(ep.parts[-3:])
        self.info.config(
            text=("重测 " + ep.name + "，保留上次记录。" if retry else "沿用同一场次。")
            + "请重新核对佩戴和同意范围。"
        )
        self.form_canvas.yview_moveto(0)
        self.page(0)

    def folder(self):
        if self.selected:
            os.startfile(self.selected)

    def verify(self):
        ep, camera = self.selected, self.camera.get()
        if ep:

            def done(result):
                messagebox.showinfo(
                    "原件存在性与校验",
                    "\n".join(
                        f"{name}    {'已核验' if result.get(key) else '缺失或需复核'}"
                        for key, name in [
                            ("armband", "臂环"),
                            ("ring", "戒指"),
                            ("fingertip_force", "压力"),
                            ("camera", "视频"),
                        ]
                    )
                    + "\n\n数据存在不代表采集连续或同步合格。",
                    parent=self.root,
                )

            self.background(lambda: fs.audit(ep, camera), done, "校验存档中…")

    def attach(self):
        ep = self.selected
        if not ep:
            return
        path = filedialog.askopenfilename(
            title="选择本试次的 Nano 原始 MP4", filetypes=[("Nano MP4", "*.mp4")], parent=self.root
        )
        if not path:
            return
        if not messagebox.askokcancel(
            "核对归属",
            "  /  ".join(ep.parts[-3:])
            + "\n"
            + Path(path).name
            + "\n\n请确认录像属于此试次。程序将复制文件并保留已有附件。",
            parent=self.root,
        ):
            return

        def done(pair):
            cam, report = pair
            self.selected = ep
            self.reload()
            self.camera.set(cam)
            self.describe()
            paired = report["mapping"]["status"] == "display_proxy_only"
            self.say(
                (
                    "已归档并生成逐帧电脑时间估计。仅标记范围内有效。"
                    if paired
                    else "已归档，未能配对标记。请核对试次与画面，可独立预览。"
                ),
                not paired,
            )

        self.background(
            lambda: fs.import_video(ep, path),
            done,
            "正在复制并校验原件、解码视频和匹配两组标记，请稍候…",
        )

    def build_replay(self, page):
        bar = tk.Frame(page, bg=BG)
        bar.pack(fill="x", pady=(0, 4))
        self.replay_head = label(bar, "", 11, INK, True)
        self.replay_head.pack(side="left")
        button(bar, "返回试次库", lambda: self.page(1)).pack(side="right")
        self.replay = Replay(page)
        self.replay.pack(fill="both", expand=True)

    def open_replay(self):
        self.replay.close()
        if self.selected:
            ep = self.selected
            self.replay_head.config(
                text=("   /   ".join(ep.parts[-3:]) + "     " + trial_state(ep))[:77]
            )
            self.replay.load(ep, self.camera.get() or None)
            self.say("回放仅供核对数据。时钟估计及接收时间均不代表已验证的物理同步。")
        else:
            self.replay_head.config(text="请先在试次库选择记录")

    def exit(self):
        if self.run:
            self.stop()
            self.say("正在停止并保存，完成后可关闭窗口。")
        elif self.busy:
            self.say("请等本次处理完成后再关闭。")
        else:
            self.replay.close()
            self.root.destroy()


def main():
    root = tk.Tk()
    if "--smoke" in sys.argv:
        root.withdraw()
    app = App(root)
    if "--smoke" in sys.argv:
        root.update()
        out = fs.ROOT.parent / "workstation_smoke.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps({"episodes": len(app.rows), "pages": len(app.pages)}), encoding="utf8")
        root.destroy()
    else:
        root.mainloop()


if __name__ == "__main__":
    main()
