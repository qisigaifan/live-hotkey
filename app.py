"""app.py — 直播素材快捷键（视频号 / 快手 / 小红书 三平台）主界面。

快捷键正常使用时只旁听、不拦截；录制快捷键时临时吞掉按键，
避免触发其他直播平台的内置快捷键。

三个平台同时连接：
- 视频号：内置 OBS 插件 fl_control.dll（本地 TCP 控制端口）
- 快手直播伴侣 / 小红书直播助手：Electron 应用，需以 --inspect 受控模式启动
"""

from __future__ import annotations

import os
import queue
import sys
import threading
import time
import tkinter as tk
from dataclasses import dataclass, field
from pathlib import Path
from tkinter import font as tkfont
from tkinter import messagebox, ttk

import config as cfgmod
import hotkeys
from hotkeys import (
    Binding,
    CaptureCancelled,
    Combo,
    HookStatus,
    HotkeyCaptured,
    HotkeyPressed,
)
from platforms import (
    KS_PORTS,
    KS_PROC,
    PLATFORM_ORDER,
    PLATFORM_TITLE,
    XHS_PORTS,
    XHS_PROC,
    AdapterError,
    ItemInfo,
    KsAdapter,
    Snapshot,
    UnavailableError,
    XhsAdapter,
    WxAdapter,
    ensure_shortcuts_patched,
    restore_shortcuts,
    list_processes,
)
from plugin_install import find_plugin_dir, install_plugin, resource_root

import autostart

FONT = "Microsoft YaHei UI"

BG = "#f3f5f7"
WHITE = "#ffffff"
TEXT = "#1f2329"
MUTED = "#646a73"
LINE = "#e5e6eb"
GREEN = "#07c160"
GREEN_DARK = "#06ad56"
GREEN_SOFT = "#eef9f2"
RED = "#e34d59"
RED_SOFT = "#fff1f0"
AMBER = "#c77700"
AMBER_SOFT = "#fff7e6"
ROW_ALT = "#fafbfc"
PILL_BG = "#f2f3f5"


@dataclass
class PlatformCtrl:
    pid: str
    title: str
    adapter: object
    managed_launch: bool = False
    snapshot: Snapshot | None = None
    scene_key: str | None = None
    scene_name: str = ""
    scene_choices: list[tuple[str, str, str]] = field(default_factory=list)
    item_map: dict[str, ItemInfo] = field(default_factory=dict)
    visible: dict[str, bool] = field(default_factory=dict)
    status: str = "connecting"  # connecting | connected | unavailable | error
    err: str = ""
    err_code: str = ""
    port: int | None = None
    refresh_event: threading.Event = field(default_factory=threading.Event)
    last_logged_state: str = ""

    @property
    def connected(self) -> bool:
        return self.status == "connected"


class App:
    def __init__(self, root: tk.Tk, cfg_path: Path) -> None:
        self.root = root
        self.cfg_path = cfg_path
        self.cfg, warn = cfgmod.load_config(cfg_path)

        self.scale = 1.0
        try:
            self.scale = max(1.0, root.winfo_fpixels("1i") / 96.0)
        except Exception:
            pass

        opts = self.cfg.get("options", {})
        adapters = {
            "wx": WxAdapter(),
            "ks": KsAdapter(exe_override=str(opts.get("ks_exe") or "")),
            "xhs": XhsAdapter(exe_override=str(opts.get("xhs_exe") or "")),
        }
        self.ctrls: dict[str, PlatformCtrl] = {}
        for pid in PLATFORM_ORDER:
            ad = adapters[pid]
            self.ctrls[pid] = PlatformCtrl(
                pid=pid,
                title=PLATFORM_TITLE[pid],
                adapter=ad,
                managed_launch=bool(getattr(ad, "managed_launch", False)),
            )
        self.active_pid = "wx"

        self.rows: dict[str, dict] = {}
        self.rows_key_sig: tuple = ()
        self.capture: tuple[str, str] | None = None  # (pid, item_key)

        self.stop_event = threading.Event()
        self.ui_queue: queue.Queue = queue.Queue()
        self.command_queue: queue.Queue = queue.Queue()

        self.log_visible = False
        self.notice_pid: str | None = None
        self.shortcut_event = threading.Event()
        self._shortcut_notify_pending = False

        self.hook = hotkeys.KeyboardHook()
        self._setup_style()
        self._build_ui()
        self._set_window_icon()

        if warn:
            self.log(warn)

        ok = self.hook.start()
        if not ok:
            self.log("键盘钩子启动失败：请检查安全软件是否拦截全局键盘钩子。")

        for pid in PLATFORM_ORDER:
            threading.Thread(
                target=self._poll_worker, args=(self.ctrls[pid],),
                daemon=True, name=f"Poll-{pid}",
            ).start()
        threading.Thread(target=self._command_worker, daemon=True, name="Commands").start()
        threading.Thread(target=self._startup_repair, daemon=True, name="StartupRepair").start()
        threading.Thread(target=self._sync_autostart, daemon=True, name="AutoStartSync").start()
        threading.Thread(
            target=self._patch_shortcuts_worker, daemon=True, name="ShortcutPatch"
        ).start()

        self.root.after(40, self._poll_hook_events)
        self.root.after(40, self._drain_ui)
        self.root.after(250, self._refresh_all)
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

        self.log("快捷键需要手动设置：点击每个素材右侧的「更改」录制；同一个快捷键可以绑定多个素材（可跨平台）。")
        self.log("正常使用时快捷键不会拦截按键；只有录制过程会临时拦截。")
        self.log("三个平台可同时连接：顶部标签切换查看素材，快捷键对三个平台同时生效。")
        self.log("若直播助手处于前台时快捷键无效，请以管理员身份运行本工具。")

    # ---------------------------------------------------------------- 外观
    def _w(self, n: int) -> int:
        return int(n * self.scale)

    def _setup_style(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure(".", font=(FONT, 10))
        style.configure("TFrame", background=BG)
        style.configure("TLabel", background=BG, foreground=TEXT)
        style.configure("TButton", font=(FONT, 9), padding=(self._w(10), self._w(5)))
        style.configure(
            "Accent.TButton",
            background=GREEN,
            foreground="white",
            borderwidth=0,
            focusthickness=0,
            padding=(self._w(14), self._w(6)),
        )
        style.map(
            "Accent.TButton",
            background=[
                ("disabled", "#b7e6c8"),
                ("pressed", GREEN_DARK),
                ("active", GREEN_DARK),
            ],
            foreground=[("disabled", "white")],
        )
        style.configure(
            "Ghost.TButton",
            background=PILL_BG,
            foreground=TEXT,
            borderwidth=0,
            focusthickness=0,
            padding=(self._w(12), self._w(5)),
        )
        style.map(
            "Ghost.TButton",
            background=[("active", "#e6e8eb"), ("pressed", "#dcdfe3")],
        )
        style.configure(
            "Small.TButton",
            font=(FONT, 9),
            padding=(self._w(9), self._w(3)),
            background=PILL_BG,
            foreground=TEXT,
            borderwidth=0,
            focusthickness=0,
        )
        style.map("Small.TButton", background=[("active", "#e6e8eb")])
        style.configure(
            "TCombobox",
            fieldbackground=WHITE,
            background=WHITE,
            foreground=TEXT,
            padding=self._w(6),
        )
        style.map(
            "TCombobox",
            fieldbackground=[("readonly", WHITE)],
            foreground=[("readonly", TEXT)],
        )
        style.configure(
            "TCheckbutton", background=WHITE, foreground=TEXT, font=(FONT, 9)
        )
        style.map("TCheckbutton", background=[("active", WHITE)])

        for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont"):
            try:
                tkfont.nametofont(name).configure(family=FONT, size=10)
            except Exception:
                pass

    def _set_window_icon(self) -> None:
        try:
            ico = resource_root() / "assets" / "app.ico"
            if ico.exists():
                self.root.iconbitmap(default=str(ico))
        except Exception:
            pass

    def _build_ui(self) -> None:
        self.root.title("直播素材快捷键")
        self.root.configure(bg=BG)
        self.root.geometry(f"{self._w(1040)}x{self._w(720)}")
        self.root.minsize(self._w(880), self._w(600))

        container = tk.Frame(self.root, bg=BG)
        container.pack(fill="both", expand=True, padx=self._w(16), pady=self._w(12))

        # ---------------- 顶部品牌卡片
        header = tk.Frame(container, bg=WHITE)
        header.pack(fill="x")
        hpad = tk.Frame(header, bg=WHITE)
        hpad.pack(fill="x", padx=self._w(18), pady=self._w(14))

        logo = tk.Label(
            hpad,
            text="▶",
            bg=GREEN,
            fg="white",
            font=(FONT, 13, "bold"),
            padx=self._w(9),
            pady=self._w(4),
        )
        logo.pack(side="left")

        title_box = tk.Frame(hpad, bg=WHITE)
        title_box.pack(side="left", padx=(self._w(12), 0))
        tk.Label(
            title_box,
            text="直播素材快捷键",
            bg=WHITE,
            fg=TEXT,
            font=(FONT, 15, "bold"),
            anchor="w",
        ).pack(anchor="w")
        tk.Label(
            title_box,
            text="视频号 · 快手 · 小红书 — 最小化 / 被遮挡也能切换 · 不抢焦点 · 不移动鼠标",
            bg=WHITE,
            fg=MUTED,
            font=(FONT, 9),
            anchor="w",
        ).pack(anchor="w")

        self.conn_pill = tk.Label(
            hpad,
            text="● 连接中",
            bg=PILL_BG,
            fg=MUTED,
            font=(FONT, 9),
            padx=self._w(10),
            pady=self._w(4),
        )
        self.conn_pill.pack(side="right")

        # ---------------- 平台标签卡片
        tabs_card = tk.Frame(container, bg=WHITE)
        tabs_card.pack(fill="x", pady=(self._w(10), 0))
        tabs_bar = tk.Frame(tabs_card, bg=WHITE)
        tabs_bar.pack(fill="x", padx=self._w(14), pady=self._w(8))

        self.tab_widgets: dict[str, dict] = {}
        for pid in PLATFORM_ORDER:
            ctrl = self.ctrls[pid]
            tab = tk.Frame(tabs_bar, bg=WHITE, cursor="hand2")
            tab.pack(side="left", padx=(0, self._w(6)))
            dot = tk.Label(
                tab, text="●", bg=WHITE, fg=MUTED, font=(FONT, 9),
                padx=self._w(4), pady=self._w(6),
            )
            dot.pack(side="left")
            name = tk.Label(
                tab, text=ctrl.title, bg=WHITE, fg=TEXT, font=(FONT, 10),
                padx=self._w(6), pady=self._w(6),
            )
            name.pack(side="left")
            for w in (tab, dot, name):
                w.bind("<Button-1>", lambda _e, p=pid: self._set_active(p))
            self.tab_widgets[pid] = {"tab": tab, "dot": dot, "name": name}

        # ---------------- 工具栏卡片
        bar_card = tk.Frame(container, bg=WHITE)
        bar_card.pack(fill="x", pady=(self._w(10), 0))
        bar = tk.Frame(bar_card, bg=WHITE)
        bar.pack(fill="x", padx=self._w(18), pady=self._w(12))

        tk.Label(bar, text="场景", bg=WHITE, fg=MUTED, font=(FONT, 9)).pack(side="left")
        self.scene_var = tk.StringVar()
        self.scene_combo = ttk.Combobox(
            bar, textvariable=self.scene_var, state="readonly", width=22
        )
        self.scene_combo.pack(side="left", padx=(self._w(8), self._w(6)))
        self.scene_combo.bind("<<ComboboxSelected>>", self._on_scene_selected)

        ttk.Button(
            bar, text="刷新", style="Ghost.TButton", command=self._manual_refresh
        ).pack(side="left")

        tk.Label(
            bar,
            text="快捷键需逐个点击每行的「更改」手动设置，不会自动分配",
            bg=WHITE,
            fg=MUTED,
            font=(FONT, 9),
        ).pack(side="right")

        # ---------------- 提示条（未受控启动/未连接时显示）
        self.notice_card = tk.Frame(container, bg=AMBER_SOFT)
        npad = tk.Frame(self.notice_card, bg=AMBER_SOFT)
        npad.pack(fill="x", padx=self._w(18), pady=self._w(8))
        self.notice_label = tk.Label(
            npad, text="", bg=AMBER_SOFT, fg=AMBER, font=(FONT, 9),
            anchor="w", justify="left",
        )
        self.notice_label.pack(side="left", fill="x", expand=True)
        self.notice_btn = ttk.Button(
            npad, text="", style="Accent.TButton", command=self._on_notice_action
        )
        self.notice_btn.pack(side="right", padx=(self._w(10), 0))

        # ---------------- 素材表格卡片
        table_card = tk.Frame(container, bg=WHITE)
        self.table_card = table_card
        table_card.pack(fill="both", expand=True, pady=(self._w(10), 0))

        canvas_wrap = tk.Frame(table_card, bg=WHITE)
        canvas_wrap.pack(fill="both", expand=True, padx=(self._w(18), 0), pady=(self._w(8), 0))
        self.list_area = canvas_wrap
        self.canvas = tk.Canvas(canvas_wrap, bg=WHITE, highlightthickness=0)
        vsb = ttk.Scrollbar(canvas_wrap, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=vsb.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")

        self.rows_frame = tk.Frame(self.canvas, bg=WHITE)
        self.rows_window = self.canvas.create_window(
            (0, 0), window=self.rows_frame, anchor="nw"
        )
        self.rows_frame.bind(
            "<Configure>",
            lambda _e: self.canvas.configure(scrollregion=self.canvas.bbox("all")),
        )
        self.canvas.bind(
            "<Configure>",
            lambda e: self.canvas.itemconfigure(self.rows_window, width=e.width),
        )

        # 表头
        self.header_row = self._make_row_frame(WHITE)
        self.header_row.pack(fill="x")
        self._fill_row_grid(
            self.header_row,
            [
                ("素材", "w", MUTED, (FONT, 9)),
                ("快捷键", "w", MUTED, (FONT, 9)),
                ("状态", "w", MUTED, (FONT, 9)),
                ("操作", "e", MUTED, (FONT, 9)),
            ],
            pad_top=0,
            pad_bottom=self._w(4),
        )

        self.list_frame = tk.Frame(self.rows_frame, bg=WHITE)
        self.list_frame.pack(fill="x", pady=(self._w(2), self._w(8)))

        # ---------------- 底部状态栏
        footer = tk.Frame(container, bg=WHITE)
        footer.pack(fill="x", pady=(self._w(10), 0))
        fpad = tk.Frame(footer, bg=WHITE)
        fpad.pack(fill="x", padx=self._w(18), pady=self._w(8))

        self.status_label = tk.Label(
            fpad,
            text="正在连接直播助手…",
            bg=WHITE,
            fg=MUTED,
            font=(FONT, 9),
            anchor="w",
            justify="left",
        )
        self.status_label.pack(side="left", fill="x", expand=True)

        for text, cmd in (
            ("设置", self.open_settings),
            ("详情", self.toggle_details),
            ("修复视频号插件", self.on_repair_plugin),
            ("帮助", self.open_help),
        ):
            link = tk.Label(
                fpad,
                text=text,
                bg=WHITE,
                fg=GREEN,
                font=(FONT, 9),
                cursor="hand2",
            )
            link.pack(side="right", padx=(self._w(12), 0))
            link.bind("<Button-1>", lambda _e, c=cmd: c())

        self.log_frame = tk.Frame(container, bg=WHITE)
        self.log_text = tk.Text(
            self.log_frame,
            height=7,
            bg=ROW_ALT,
            fg=MUTED,
            relief="flat",
            font=(FONT, 9),
            wrap="word",
            padx=self._w(10),
            pady=self._w(6),
        )
        self.log_text.pack(side="left", fill="both", expand=True)
        log_sb = ttk.Scrollbar(
            self.log_frame, orient="vertical", command=self.log_text.yview
        )
        log_sb.pack(side="right", fill="y")
        self.log_text.configure(yscrollcommand=log_sb.set, state="disabled")
        self.log_text.bind("<MouseWheel>", self._on_log_wheel)

        # 鼠标滚轮：素材列表区域滚动列表；详情日志滚动日志
        self.root.bind_all("<MouseWheel>", self._on_mousewheel, add="+")

    def _make_row_frame(self, bg: str) -> tk.Frame:
        f = tk.Frame(self.rows_frame, bg=bg)
        f.grid_columnconfigure(0, weight=1)
        f.grid_columnconfigure(1, minsize=self._w(168))
        f.grid_columnconfigure(2, minsize=self._w(96))
        f.grid_columnconfigure(3, minsize=self._w(270))
        return f

    def _fill_row_grid(self, row: tk.Frame, cells, pad_top=0, pad_bottom=0) -> None:
        for col, (text, sticky, fg, font) in enumerate(cells):
            lbl = tk.Label(
                row,
                text=text,
                bg=row.cget("bg"),
                fg=fg,
                font=font,
                anchor="w" if sticky == "w" else "e",
            )
            px = (self._w(12), self._w(8)) if col == 0 else (self._w(4), self._w(4))
            lbl.grid(
                row=0,
                column=col,
                sticky="we" if sticky == "w" else "e",
                padx=px,
                pady=(pad_top, pad_bottom),
            )

    # ---------------------------------------------------------------- 日志
    def log(self, msg: str) -> None:
        line = f"[{time.strftime('%H:%M:%S')}] {msg}\n"
        if sys.stdout is not None:
            try:
                print(line, end="", flush=True)
            except Exception:
                pass
        try:
            self.log_text.configure(state="normal")
            self.log_text.insert("end", line)
            self.log_text.see("end")
            self.log_text.configure(state="disabled")
        except Exception:
            pass
        short = msg.replace("\n", " ")
        if len(short) > 100:
            short = short[:97] + "…"
        try:
            self.status_label.configure(text=short)
        except Exception:
            pass

    def _wheel_step(self, event) -> int:
        delta = int(event.delta / 120)
        if delta == 0:
            delta = 1 if event.delta > 0 else -1
        return -delta

    def _on_mousewheel(self, event):
        """指针在素材列表区域（列表/滚动条/行）时，用滚轮滚动列表。"""
        try:
            w = self.root.winfo_containing(event.x_root, event.y_root)
        except Exception:
            w = None
        node = w
        target = getattr(self, "list_area", None)
        while node is not None:
            if node is target:
                self.canvas.yview_scroll(self._wheel_step(event), "units")
                return "break"
            node = getattr(node, "master", None)
        return None

    def _on_log_wheel(self, event):
        self.log_text.yview_scroll(self._wheel_step(event), "units")
        return "break"

    def toggle_details(self) -> None:
        self.log_visible = not self.log_visible
        if self.log_visible:
            self.log_frame.pack(fill="x", padx=self._w(18), pady=(0, self._w(12)))
        else:
            self.log_frame.pack_forget()

    def post(self, fn, *args) -> None:
        self.ui_queue.put((fn, args))

    def _drain_ui(self) -> None:
        try:
            while True:
                fn, args = self.ui_queue.get_nowait()
                try:
                    fn(*args)
                except Exception as exc:  # noqa: BLE001
                    self.log(f"界面任务异常：{exc!r}")
        except queue.Empty:
            pass
        self.root.after(40, self._drain_ui)

    # ------------------------------------------------------------ 后台线程
    def _poll_interval(self) -> float:
        try:
            interval = float(
                self.cfg.get("options", {}).get("poll_interval_ms", 2000)
            ) / 1000.0
        except Exception:
            interval = 2.0
        return max(0.6, min(10.0, interval))

    def _poll_worker(self, ctrl: PlatformCtrl) -> None:
        while not self.stop_event.is_set():
            try:
                snap = ctrl.adapter.list_snapshot()
                self.post(self._apply_snapshot, ctrl.pid, snap)
            except UnavailableError as exc:
                self.post(self._on_unavailable, ctrl.pid, str(exc), exc.code)
            except Exception as exc:  # noqa: BLE001
                self.post(self._on_error, ctrl.pid, str(exc))
            ctrl.refresh_event.wait(self._poll_interval())
            ctrl.refresh_event.clear()

    def _command_worker(self) -> None:
        while not self.stop_event.is_set():
            try:
                cmd = self.command_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if cmd is None:
                break
            pid, scene_key, item_id, desired, key, name = cmd
            ctrl = self.ctrls.get(pid)
            if not ctrl:
                continue
            try:
                actual = ctrl.adapter.set_visible(scene_key, item_id, desired)
                self.post(self._on_command_done, pid, key, actual, None, name)
            except Exception as exc:  # noqa: BLE001
                self.post(self._on_command_done, pid, key, None, str(exc), name)

    # ------------------------------------------------------------ 连接/快照
    def _on_unavailable(self, pid: str, msg: str, code: str) -> None:
        ctrl = self.ctrls[pid]
        had_items = bool(ctrl.item_map)
        ctrl.status = "unavailable"
        ctrl.err = msg
        ctrl.err_code = code
        ctrl.snapshot = None
        ctrl.item_map = {}
        ctrl.visible = {}
        ctrl.scene_choices = []
        state_key = f"unavailable:{code}"
        if ctrl.last_logged_state != state_key:
            ctrl.last_logged_state = state_key
            self.log(f"[{ctrl.title}] {msg}")
        if pid == self.active_pid:
            self._update_scene_combo(ctrl)
            self._rebuild_rows()
        if had_items:
            self._update_hook_bindings()
        self._refresh_tabs()
        self._refresh_header_pill()
        self._refresh_notice()

    def _on_error(self, pid: str, msg: str) -> None:
        ctrl = self.ctrls[pid]
        ctrl.status = "error"
        ctrl.err = msg
        ctrl.err_code = "error"
        state_key = f"error:{msg}"
        if ctrl.last_logged_state != state_key:
            ctrl.last_logged_state = state_key
            self.log(f"[{ctrl.title}] 连接失败：{msg}")
        self._refresh_tabs()
        self._refresh_header_pill()
        self._refresh_notice()

    def _apply_snapshot(self, pid: str, snap: Snapshot) -> None:
        ctrl = self.ctrls[pid]
        first_ok = ctrl.status != "connected"
        ctrl.status = "connected"
        ctrl.err = ""
        ctrl.err_code = ""
        ctrl.last_logged_state = "connected"
        ctrl.snapshot = snap
        ctrl.port = getattr(ctrl.adapter, "port", None)
        if first_ok:
            self.log(f"[{ctrl.title}] 已连接。")

        # 场景列表 & 选中场景
        choices: list[tuple[str, str, str]] = []
        seen: dict[str, int] = {}
        for sc in sorted(snap.scenes, key=lambda s: s.order):
            seen[sc.name] = seen.get(sc.name, 0) + 1
            label = sc.name if seen[sc.name] == 1 else f"{sc.name} (#{sc.order + 1})"
            choices.append((sc.key, sc.name, label))
        ctrl.scene_choices = choices

        if not choices:
            ctrl.scene_key = None
            ctrl.scene_name = ""
            ctrl.item_map = {}
            ctrl.visible = {}
        else:
            keys = [c[0] for c in choices]
            target_key: str | None = None
            if ctrl.scene_key in keys:
                target_key = ctrl.scene_key
            else:
                saved = cfgmod.get_scene(self.cfg, pid)
                for k, n, _l in choices:
                    if n == saved:
                        target_key = k
                        break
                if target_key is None:
                    target_key = choices[0][0]
            ctrl.scene_key = target_key
            ctrl.scene_name = next(n for k, n, _l in choices if k == target_key)
            if cfgmod.get_scene(self.cfg, pid) != ctrl.scene_name:
                cfgmod.set_scene(self.cfg, pid, ctrl.scene_name)
                self._save()
            self._load_items_for_scene(ctrl)

        if pid == self.active_pid:
            self._update_scene_combo(ctrl)
            self._rebuild_rows()
        self._update_hook_bindings()
        self._refresh_tabs()
        self._refresh_header_pill()
        self._refresh_notice()

    def _load_items_for_scene(self, ctrl: PlatformCtrl) -> None:
        if not ctrl.snapshot or ctrl.scene_key is None:
            ctrl.item_map = {}
            ctrl.visible = {}
            return
        items = ctrl.snapshot.items_for_scene(ctrl.scene_key)
        self._migrate_bindings(ctrl, items)
        item_map = {it.item_id: it for it in items}
        ctrl.item_map = item_map
        ctrl.visible = {key: it.visible for key, it in item_map.items()}

    def _migrate_bindings(self, ctrl: PlatformCtrl, items: list[ItemInfo]) -> None:
        """把旧版按“名称”保存的绑定迁移到稳定的 item id，并清理失效绑定。"""
        if not ctrl.scene_name or not items:
            return
        scene_map = cfgmod.scene_bindings(self.cfg, ctrl.pid, ctrl.scene_name)
        by_id = {str(it.item_id): it for it in items}
        ids = set(by_id)
        name_to_ids: dict[str, list[str]] = {}
        for it in items:
            name_to_ids.setdefault(it.name, []).append(str(it.item_id))

        changed = False

        for key in list(scene_map.keys()):
            if key in ids:
                b = scene_map[key]
                if b.get("name") != by_id[key].name:
                    b["name"] = by_id[key].name
                    changed = True

        stale: list[str] = []
        for key in list(scene_map.keys()):
            if key in ids:
                continue
            target_ids = name_to_ids.get(key, [])
            if len(target_ids) == 1 and target_ids[0] not in scene_map:
                b = scene_map.pop(key)
                b["name"] = key
                scene_map[target_ids[0]] = b
                changed = True
            else:
                stale.append(key)

        unbound = [i for i in ids if i not in scene_map]
        if len(stale) == 1 and len(unbound) == 1:
            old_key = stale.pop()
            target = unbound[0]
            b = scene_map.pop(old_key)
            b["name"] = by_id[target].name
            scene_map[target] = b
            changed = True
            self.log(
                f"[{ctrl.title}] 检测到素材改名，快捷键已跟随「{by_id[target].name}」"
            )

        for key in stale:
            scene_map.pop(key, None)
            changed = True

        if changed:
            self._save()

    # ------------------------------------------------------------ 平台切换/状态显示
    def _refresh_all(self) -> None:
        self._refresh_tabs()
        self._refresh_header_pill()
        self._refresh_notice()

    def _refresh_tabs(self) -> None:
        active = self.ctrls[self.active_pid]
        for pid in PLATFORM_ORDER:
            ctrl = self.ctrls[pid]
            w = self.tab_widgets.get(pid)
            if not w:
                continue
            selected = pid == self.active_pid
            bg = GREEN_SOFT if selected else WHITE
            if ctrl.status == "connected":
                dot_fg = GREEN
            elif ctrl.status == "connecting":
                dot_fg = MUTED
            elif ctrl.status == "unavailable" and ctrl.err_code in (
                "not_running", "not_managed", "no_window", "not_ready"
            ):
                dot_fg = AMBER
            else:
                dot_fg = RED
            w["tab"].configure(bg=bg)
            w["dot"].configure(bg=bg, fg=dot_fg)
            w["name"].configure(
                bg=bg,
                fg=TEXT if (selected or ctrl.connected) else MUTED,
                font=(FONT, 10, "bold" if selected else "normal"),
            )
        _ = active

    def _refresh_header_pill(self) -> None:
        ctrl = self.ctrls[self.active_pid]
        if ctrl.status == "connected":
            extra = f" 127.0.0.1:{ctrl.port}" if ctrl.pid == "wx" and ctrl.port else ""
            self.conn_pill.configure(
                text=f"● {ctrl.title} 已连接{extra}", bg=GREEN_SOFT, fg=GREEN
            )
        elif ctrl.status == "connecting":
            self.conn_pill.configure(
                text=f"● {ctrl.title} 连接中", bg=PILL_BG, fg=MUTED
            )
        elif ctrl.status == "unavailable":
            self.conn_pill.configure(
                text=f"● {ctrl.title} 未连接", bg=AMBER_SOFT, fg=AMBER
            )
        else:
            self.conn_pill.configure(
                text=f"● {ctrl.title} 未连接", bg=RED_SOFT, fg=RED
            )

    def _refresh_notice(self) -> None:
        ctrl = self.ctrls[self.active_pid]
        show = False
        text = ""
        btn = ""
        action_pid = ctrl.pid
        if ctrl.status == "connected":
            show = False
        elif ctrl.status == "connecting":
            show = False
        elif ctrl.status == "unavailable":
            text = ctrl.err
            if ctrl.managed_launch and ctrl.err_code == "not_running":
                btn = f"启动{ctrl.title}"
                show = True
            elif ctrl.managed_launch and ctrl.err_code == "not_managed":
                btn = f"以受控模式重启{ctrl.title}"
                show = True
            elif ctrl.pid == "wx":
                text = (
                    "未连接视频号：请确认插件已安装并重启过视频号直播伴侣"
                    "（可点击底部「修复视频号插件」）。"
                )
                btn = "重试"
                show = True
            else:
                btn = "重试"
                show = True
        elif ctrl.status == "error":
            text = f"{ctrl.title}连接失败：{ctrl.err}"
            btn = "重试"
            show = True

        self.notice_pid = action_pid if show else None
        if show:
            self.notice_label.configure(text=text)
            self.notice_btn.configure(text=btn)
            if not self.notice_card.winfo_ismapped():
                self.notice_card.pack(
                    fill="x", pady=(self._w(10), 0), before=self.table_card
                )
        else:
            self.notice_card.pack_forget()

    def _on_notice_action(self) -> None:
        pid = self.notice_pid or self.active_pid
        ctrl = self.ctrls[pid]
        if ctrl.status == "unavailable" and ctrl.err_code in ("not_running", "not_managed"):
            self._launch_platform(ctrl)
        else:
            ctrl.refresh_event.set()
            self.log(f"正在重试连接{ctrl.title}…")

    def _launch_platform(self, ctrl: PlatformCtrl) -> None:
        restart = ctrl.err_code == "not_managed"
        if restart:
            ok = messagebox.askyesno(
                f"重启{ctrl.title}",
                f"将以「受控模式」重启{ctrl.title}：\n"
                f"会先关闭正在运行的{ctrl.title}，再重新启动。\n\n"
                "⚠ 如果正在直播，请勿继续！\n\n"
                "确定要继续吗？",
                parent=self.root,
                default=messagebox.NO,
            )
            if not ok:
                return
        self.log(f"正在{'重启' if restart else '启动'}{ctrl.title}…")
        self.root.configure(cursor="watch")

        def worker() -> None:
            try:
                ok, msg = ctrl.adapter.launch(restart=restart)
            except Exception as exc:  # noqa: BLE001
                ok, msg = False, f"{ctrl.title}启动异常：{exc!r}"
            finally:
                self.post(self._after_launch, ctrl.pid, ok, msg)

        threading.Thread(target=worker, daemon=True, name=f"Launch-{ctrl.pid}").start()

    def _after_launch(self, pid: str, ok: bool, msg: str) -> None:
        self.root.configure(cursor="")
        ctrl = self.ctrls[pid]
        self.log(msg)
        if ok:
            try:
                exe = ctrl.adapter.resolve_exe()
                if exe:
                    self.cfg.setdefault("options", {})[f"{pid}_exe"] = exe
                    self._save()
            except Exception:
                pass
            self.log(f"等待{ctrl.title}启动完成…")
            ctrl.refresh_event.set()
            # 应用启动需要几秒，稍后自动重试
            self.root.after(3000, ctrl.refresh_event.set)
        else:
            if "没有找到" in msg:
                messagebox.showwarning("无法启动", msg, parent=self.root)
            self._refresh_notice()

    def _set_active(self, pid: str) -> None:
        if pid == self.active_pid:
            return
        self.active_pid = pid
        ctrl = self.ctrls[pid]
        self._update_scene_combo(ctrl)
        self._rebuild_rows()
        self._refresh_tabs()
        self._refresh_header_pill()
        self._refresh_notice()

    def _update_scene_combo(self, ctrl: PlatformCtrl) -> None:
        labels = [c[2] for c in ctrl.scene_choices]
        self.scene_combo.configure(values=labels)
        cur = ""
        for key, _name, label in ctrl.scene_choices:
            if key == ctrl.scene_key:
                cur = label
                break
        self.scene_var.set(cur)

    # ------------------------------------------------------------ 行
    def _row_state(self, ctrl: PlatformCtrl, key: str, it: ItemInfo) -> dict:
        combo = cfgmod.get_combo(self.cfg, ctrl.pid, ctrl.scene_name, key)
        enabled = (
            cfgmod.is_enabled(self.cfg, ctrl.pid, ctrl.scene_name, key)
            if combo else False
        )
        visible = ctrl.visible.get(key, it.visible)
        return {
            "combo": combo,
            "enabled": enabled,
            "visible": visible,
            "capturing": self.capture == (ctrl.pid, key),
        }

    def _rebuild_rows(self) -> None:
        ctrl = self.ctrls[self.active_pid]
        keys = tuple(ctrl.item_map.keys())
        sig = (ctrl.pid, keys)
        if sig != self.rows_key_sig:
            for child in self.list_frame.winfo_children():
                child.destroy()
            self.rows = {}
            for i, key in enumerate(keys):
                this_bg = WHITE if i % 2 == 0 else ROW_ALT
                row = tk.Frame(self.list_frame, bg=this_bg)
                row.pack(fill="x")
                row.grid_columnconfigure(0, weight=1)
                row.grid_columnconfigure(1, minsize=self._w(168))
                row.grid_columnconfigure(2, minsize=self._w(96))
                row.grid_columnconfigure(3, minsize=self._w(270))

                it = ctrl.item_map[key]
                name = tk.Label(
                    row,
                    text=it.name,
                    bg=this_bg,
                    fg=TEXT,
                    font=(FONT, 10, "bold"),
                    anchor="w",
                )
                name.grid(
                    row=0, column=0, sticky="we",
                    padx=(self._w(12), self._w(8)), pady=self._w(9),
                )

                hk = tk.Label(
                    row,
                    text="",
                    bg=PILL_BG,
                    fg=MUTED,
                    font=(FONT, 9),
                    padx=self._w(8),
                    pady=self._w(2),
                )
                hk.grid(row=0, column=1, sticky="w", padx=self._w(4), pady=self._w(8))

                state = tk.Label(
                    row, text="", bg=this_bg, fg=MUTED, font=(FONT, 9), anchor="w"
                )
                state.grid(row=0, column=2, sticky="w", padx=self._w(4))

                actions = tk.Frame(row, bg=this_bg)
                actions.grid(
                    row=0, column=3, sticky="e",
                    padx=(self._w(4), self._w(12)), pady=self._w(6),
                )
                change_btn = ttk.Button(
                    actions,
                    text="更改",
                    style="Small.TButton",
                    command=lambda k=key: self.on_record(k),
                )
                change_btn.pack(side="left", padx=self._w(2))
                enable_btn = ttk.Button(
                    actions,
                    text="启用",
                    style="Small.TButton",
                    command=lambda k=key: self.on_toggle_enabled(k),
                )
                enable_btn.pack(side="left", padx=self._w(2))
                clear_btn = ttk.Button(
                    actions,
                    text="清除",
                    style="Small.TButton",
                    command=lambda k=key: self.on_clear(k),
                )
                clear_btn.pack(side="left", padx=self._w(2))

                self.rows[key] = {
                    "row": row,
                    "bg": this_bg,
                    "name": name,
                    "hotkey": hk,
                    "state": state,
                    "change": change_btn,
                    "enable": enable_btn,
                    "clear": clear_btn,
                }
            self.rows_key_sig = sig

        for key in ctrl.item_map:
            self._update_row(key)

    def _update_row(self, key: str) -> None:
        ctrl = self.ctrls[self.active_pid]
        it = ctrl.item_map.get(key)
        w = self.rows.get(key)
        if not it or not w:
            return
        w["name"].configure(text=it.name)
        st = self._row_state(ctrl, key, it)
        combo: Combo | None = st["combo"]
        if st["capturing"]:
            w["hotkey"].configure(text="等待按键…", bg=PILL_BG, fg=MUTED)
            w["change"].configure(text="按键…")
        elif combo:
            w["hotkey"].configure(
                text=combo.display, bg=GREEN_SOFT, fg=GREEN
            )
            w["change"].configure(text="更改")
        else:
            w["hotkey"].configure(text="未设置", bg=PILL_BG, fg=MUTED)
            w["change"].configure(text="更改")

        if st["visible"]:
            w["state"].configure(text="● 显示", fg=GREEN)
        else:
            w["state"].configure(text="● 隐藏", fg=MUTED)

        if combo:
            w["enable"].configure(
                text="停用" if st["enabled"] else "启用",
                state="normal",
            )
            w["clear"].configure(state="normal")
        else:
            w["enable"].configure(text="—", state="disabled")
            w["clear"].configure(state="disabled")

    # ------------------------------------------------------------ 场景/绑定
    def _on_scene_selected(self, _event=None) -> None:
        ctrl = self.ctrls[self.active_pid]
        pos = self.scene_combo.current()
        if pos < 0 or pos >= len(ctrl.scene_choices):
            return
        key, name, _label = ctrl.scene_choices[pos]
        ctrl.scene_key = key
        ctrl.scene_name = name
        cfgmod.set_scene(self.cfg, ctrl.pid, name)
        self._save()
        self._load_items_for_scene(ctrl)
        self._update_hook_bindings()
        self._rebuild_rows()
        self.log(f"[{ctrl.title}] 已切换到场景「{name}」。")

    def _binding_id(self, pid: str, scene: str, key: str) -> str:
        return f"{pid}|{scene}|{key}"

    def _update_hook_bindings(self) -> None:
        bindings: list[Binding] = []
        for pid in PLATFORM_ORDER:
            ctrl = self.ctrls[pid]
            if not ctrl.scene_name:
                continue
            for key, combo in cfgmod.all_combos(self.cfg, pid, ctrl.scene_name).items():
                if key in ctrl.item_map:
                    bindings.append(
                        Binding(id=self._binding_id(pid, ctrl.scene_name, key), combo=combo)
                    )
        self.hook.update_bindings(bindings)

    def _save(self) -> None:
        try:
            cfgmod.save_config(self.cfg_path, self.cfg)
        except Exception as exc:  # noqa: BLE001
            self.log(f"保存配置失败：{exc!r}")

    # ------------------------------------------------------------ 快捷键
    def _poll_hook_events(self) -> None:
        try:
            while True:
                ev = self.hook.events.get_nowait()
                if isinstance(ev, HotkeyPressed):
                    self._on_hotkey(ev.binding_id)
                elif isinstance(ev, HotkeyCaptured):
                    self._on_captured(ev.combo)
                elif isinstance(ev, CaptureCancelled):
                    self._end_capture()
                    self.log("已取消快捷键录制。")
                elif isinstance(ev, HookStatus):
                    self.log(ev.message)
        except queue.Empty:
            pass
        self.root.after(40, self._poll_hook_events)

    def _on_hotkey(self, binding_id: str) -> None:
        parts = binding_id.split("|", 2)
        if len(parts) != 3:
            return
        pid, scene, key = parts
        ctrl = self.ctrls.get(pid)
        if not ctrl or ctrl.scene_name != scene:
            return
        it = ctrl.item_map.get(key)
        if not it or ctrl.scene_key is None:
            return
        desired = not ctrl.visible.get(key, it.visible)
        ctrl.visible[key] = desired
        if pid == self.active_pid:
            self._update_row(key)
        self.command_queue.put(
            (pid, ctrl.scene_key, it.item_id, desired, key, it.name)
        )
        self.log(f"[{ctrl.title}] 「{it.name}」→ {'显示' if desired else '隐藏'}")

    def on_record(self, key: str) -> None:
        ctrl = self.ctrls[self.active_pid]
        if key not in ctrl.item_map:
            return
        if self.capture and self.capture != (ctrl.pid, key):
            old_pid, old_key = self.capture
            self.capture = (ctrl.pid, key)
            if old_pid == self.active_pid:
                self._update_row(old_key)
        self.capture = (ctrl.pid, key)
        self.hook.begin_capture("hotkey")
        self._update_row(key)
        self.log(
            f"[{ctrl.title}] 正在录制「{ctrl.item_map[key].name}」的快捷键："
            "请按下想要的单键或组合键（Esc 取消）。"
            "要设置单键，请先松开 Ctrl / Alt / Shift / Win。"
            "录制期间会临时拦截按键，其他平台不会触发。"
        )

    def _end_capture(self) -> None:
        old = self.capture
        self.capture = None
        if old:
            old_pid, old_key = old
            if old_pid == self.active_pid:
                self._update_row(old_key)

    def _on_captured(self, combo: Combo) -> None:
        cap = self.capture
        self._end_capture()
        if not cap:
            return
        pid, key = cap
        ctrl = self.ctrls.get(pid)
        if not ctrl or not ctrl.scene_name or key not in ctrl.item_map:
            return
        if not combo.mods:
            vk = combo.vk
            if not (0x70 <= vk <= 0x87):  # F1~F24 不输入字符，直接放行
                if not messagebox.askyesno(
                    "确认使用单键",
                    f"你正在把单个按键「{combo.display}」设为快捷键。\n\n"
                    "本工具正常使用时不会拦截按键，因此按下这个键时，"
                    "其他软件也会同时收到：\n"
                    "例如在聊天框里会输入该字符，或触发其他平台的功能。\n\n"
                    "确定要使用这个单键吗？\n\n"
                    "提示：Esc 固定用于取消录制，不能设为单键；"
                    "建议优先使用 F1~F12 或带 Ctrl / Alt 的组合键。",
                    parent=self.root,
                    default=messagebox.YES,
                ):
                    self.log("已取消设置单键快捷键。")
                    return
        others = cfgmod.find_bindings_with_combo(
            self.cfg, combo, exclude=(pid, ctrl.scene_name, key)
        )
        it = ctrl.item_map.get(key)
        cfgmod.set_combo(
            self.cfg,
            pid,
            ctrl.scene_name,
            key,
            combo,
            enabled=True,
            name=it.name if it else None,
        )
        self._save()
        self._update_hook_bindings()
        if pid == self.active_pid:
            self._update_row(key)
        note = (
            "（单键，正常按下时也会同时发送给其他软件）"
            if not combo.mods and not (0x70 <= combo.vk <= 0x87)
            else ""
        )
        shared = ""
        if others:
            parts = []
            for opid, oscene, okey in others:
                oc = self.ctrls.get(opid)
                oname = oc.item_map[okey].name if (oc and okey in oc.item_map) else okey
                otitle = oc.title if oc else opid
                parts.append(f"{otitle}「{oname}」")
            shared = f"（同一快捷键现在同时控制 {len(others) + 1} 个素材：{'、'.join(parts)}）"
        self.log(
            f"[{ctrl.title}] 「{it.name if it else key}」快捷键已设为 {combo.display}{note}{shared}"
        )

    def on_toggle_enabled(self, key: str) -> None:
        ctrl = self.ctrls[self.active_pid]
        if key not in ctrl.item_map or not ctrl.scene_name:
            return
        b = cfgmod.get_binding(self.cfg, ctrl.pid, ctrl.scene_name, key)
        if not b:
            self.log("请先点击「更改」录制快捷键，再启用/停用。")
            return
        new = not bool(b.get("enabled", True))
        cfgmod.set_enabled(self.cfg, ctrl.pid, ctrl.scene_name, key, new)
        self._save()
        self._update_hook_bindings()
        self._update_row(key)
        self.log(
            f"[{ctrl.title}] 「{ctrl.item_map[key].name}」快捷键已{'启用' if new else '停用'}"
        )

    def on_clear(self, key: str) -> None:
        ctrl = self.ctrls[self.active_pid]
        if key not in ctrl.item_map or not ctrl.scene_name:
            return
        if not cfgmod.get_binding(self.cfg, ctrl.pid, ctrl.scene_name, key):
            return
        cfgmod.remove_binding(self.cfg, ctrl.pid, ctrl.scene_name, key)
        self._save()
        self._update_hook_bindings()
        self._update_row(key)
        self.log(f"[{ctrl.title}] 已清除「{ctrl.item_map[key].name}」的快捷键")

    # ------------------------------------------------------------ 操作
    def _manual_refresh(self) -> None:
        for ctrl in self.ctrls.values():
            ctrl.refresh_event.set()
        self.log("正在重新扫描三个平台的素材…")

    def _on_command_done(
        self, pid: str, key: str, actual: bool | None, err: str | None, name: str
    ) -> None:
        ctrl = self.ctrls.get(pid)
        if not ctrl:
            return
        if err:
            self.log(f"[{ctrl.title}] 设置「{name}」失败：{err}")
            ctrl.refresh_event.set()
            return
        ctrl.visible[key] = bool(actual)
        if pid == self.active_pid:
            self._update_row(key)
        self.log(f"[{ctrl.title}] 「{name}」现在{'显示' if actual else '隐藏'}")

    # ------------------------------------------------------------ 受控启动自动化
    def _patch_shortcuts_worker(self) -> None:
        """按设置维护快手/小红书快捷方式（只改 .lnk 文件，不碰进程）。

        受控模式开启时：启动时以及运行期间每 60 秒复查一次，自动指向新版本目录的 exe
        并补上 --inspect 参数；关闭（恢复普通启动）后：去掉 --inspect 参数并让小红书
        快捷方式改回 launcher。
        """
        while not self.stop_event.is_set():
            controlled = bool(
                self.cfg.get("options", {}).get("controlled_shortcuts", True)
            )
            try:
                if controlled:
                    msgs, errs = ensure_shortcuts_patched()
                else:
                    msgs, errs = restore_shortcuts()
            except Exception as exc:  # noqa: BLE001
                msgs, errs = [], [f"快捷方式设置异常：{exc!r}"]
            for m in msgs:
                self.post(self.log, m)
            for e in errs:
                self.post(self.log, e)
            notify = self._shortcut_notify_pending
            self._shortcut_notify_pending = False
            if notify:
                self.post(self._shortcuts_notify, len(msgs), len(errs), controlled)
            self.shortcut_event.wait(60.0)
            self.shortcut_event.clear()

    def _shortcuts_notify(self, n_ok: int, n_err: int, controlled: bool) -> None:
        if controlled:
            if n_ok == 0 and n_err == 0:
                body = "快手/小红书的快捷方式已经是受控启动，无需修改。"
            else:
                body = f"已把 {n_ok} 个快手/小红书快捷方式设为受控启动" + (
                    f"，{n_err} 个失败（详见日志）。" if n_err else "。\n"
                    "之后从桌面/开始菜单/任务栏固定图标打开即受控直连。"
                )
        else:
            if n_ok == 0 and n_err == 0:
                body = "快手/小红书的快捷方式已经是普通启动，无需修改。"
            else:
                body = f"已把 {n_ok} 个快手/小红书快捷方式恢复为普通启动" + (
                    f"，{n_err} 个失败（详见日志）。" if n_err else "。\n"
                    "之后打开直播助手不再带调试参数（本工具也就无法控制它们）。"
                )
        messagebox.showinfo("快捷方式设置", body, parent=self.root)

    def _apply_shortcut_mode(self, controlled: bool, var=None) -> None:
        self.cfg.setdefault("options", {})["controlled_shortcuts"] = bool(controlled)
        if var is not None:
            try:
                var.set(bool(controlled))
            except Exception:
                pass
        self._save()
        self._shortcut_notify_pending = True
        self.shortcut_event.set()

    def _kick_shortcut_worker(self) -> None:
        self._shortcut_notify_pending = False
        self.shortcut_event.set()

    def _on_notice_action(self) -> None:
        pid = self.notice_pid or self.active_pid
        ctrl = self.ctrls[pid]
        if ctrl.status == "unavailable" and ctrl.err_code in ("not_running", "not_managed"):
            self._launch_platform(ctrl)
        else:
            ctrl.refresh_event.set()
            self.log(f"正在重试连接{ctrl.title}…")

    def _launch_platform(self, ctrl: PlatformCtrl) -> None:
        restart = ctrl.err_code == "not_managed"
        if restart:
            ok = messagebox.askyesno(
                f"重启{ctrl.title}",
                f"将以「受控模式」重启{ctrl.title}：\n"
                f"会先关闭正在运行的{ctrl.title}，再重新启动。\n\n"
                "⚠ 如果正在直播，请勿继续！\n\n"
                "确定要继续吗？",
                parent=self.root,
                default=messagebox.NO,
            )
            if not ok:
                return
        self.log(f"正在{'重启' if restart else '启动'}{ctrl.title}…")
        self.root.configure(cursor="watch")

        def worker() -> None:
            try:
                ok, msg = ctrl.adapter.launch(restart=restart)
            except Exception as exc:  # noqa: BLE001
                ok, msg = False, f"{ctrl.title}启动异常：{exc!r}"
            finally:
                self.post(self._after_launch, ctrl.pid, ok, msg)

        threading.Thread(target=worker, daemon=True, name=f"Launch-{ctrl.pid}").start()

    def _after_launch(self, pid: str, ok: bool, msg: str) -> None:
        self.root.configure(cursor="")
        ctrl = self.ctrls[pid]
        self.log(msg)
        if ok:
            try:
                exe = ctrl.adapter.resolve_exe()
                if exe:
                    self.cfg.setdefault("options", {})[f"{pid}_exe"] = exe
                    self._save()
            except Exception:
                pass
            self.log(f"等待{ctrl.title}启动完成…")
            ctrl.refresh_event.set()
            # 应用启动需要几秒，稍后自动重试
            self.root.after(3000, ctrl.refresh_event.set)
        else:
            if "没有找到" in msg:
                messagebox.showwarning("无法启动", msg, parent=self.root)
            self._refresh_notice()

    def _set_active(self, pid: str) -> None:
        if pid == self.active_pid:
            return
        self.active_pid = pid
        ctrl = self.ctrls[pid]
        self._update_scene_combo(ctrl)
        self._rebuild_rows()
        self._refresh_tabs()
        self._refresh_header_pill()
        self._refresh_notice()

    def _update_scene_combo(self, ctrl: PlatformCtrl) -> None:
        labels = [c[2] for c in ctrl.scene_choices]
        self.scene_combo.configure(values=labels)
        cur = ""
        for key, _name, label in ctrl.scene_choices:
            if key == ctrl.scene_key:
                cur = label
                break
        self.scene_var.set(cur)

    # ------------------------------------------------------------ 行
    def _row_state(self, ctrl: PlatformCtrl, key: str, it: ItemInfo) -> dict:
        combo = cfgmod.get_combo(self.cfg, ctrl.pid, ctrl.scene_name, key)
        enabled = (
            cfgmod.is_enabled(self.cfg, ctrl.pid, ctrl.scene_name, key)
            if combo else False
        )
        visible = ctrl.visible.get(key, it.visible)
        return {
            "combo": combo,
            "enabled": enabled,
            "visible": visible,
            "capturing": self.capture == (ctrl.pid, key),
        }

    def _rebuild_rows(self) -> None:
        ctrl = self.ctrls[self.active_pid]
        keys = tuple(ctrl.item_map.keys())
        sig = (ctrl.pid, keys)
        if sig != self.rows_key_sig:
            for child in self.list_frame.winfo_children():
                child.destroy()
            self.rows = {}
            for i, key in enumerate(keys):
                this_bg = WHITE if i % 2 == 0 else ROW_ALT
                row = tk.Frame(self.list_frame, bg=this_bg)
                row.pack(fill="x")
                row.grid_columnconfigure(0, weight=1)
                row.grid_columnconfigure(1, minsize=self._w(168))
                row.grid_columnconfigure(2, minsize=self._w(96))
                row.grid_columnconfigure(3, minsize=self._w(270))

                it = ctrl.item_map[key]
                name = tk.Label(
                    row,
                    text=it.name,
                    bg=this_bg,
                    fg=TEXT,
                    font=(FONT, 10, "bold"),
                    anchor="w",
                )
                name.grid(
                    row=0, column=0, sticky="we",
                    padx=(self._w(12), self._w(8)), pady=self._w(9),
                )

                hk = tk.Label(
                    row,
                    text="",
                    bg=PILL_BG,
                    fg=MUTED,
                    font=(FONT, 9),
                    padx=self._w(8),
                    pady=self._w(2),
                )
                hk.grid(row=0, column=1, sticky="w", padx=self._w(4), pady=self._w(8))

                state = tk.Label(
                    row, text="", bg=this_bg, fg=MUTED, font=(FONT, 9), anchor="w"
                )
                state.grid(row=0, column=2, sticky="w", padx=self._w(4))

                actions = tk.Frame(row, bg=this_bg)
                actions.grid(
                    row=0, column=3, sticky="e",
                    padx=(self._w(4), self._w(12)), pady=self._w(6),
                )
                change_btn = ttk.Button(
                    actions,
                    text="更改",
                    style="Small.TButton",
                    command=lambda k=key: self.on_record(k),
                )
                change_btn.pack(side="left", padx=self._w(2))
                enable_btn = ttk.Button(
                    actions,
                    text="启用",
                    style="Small.TButton",
                    command=lambda k=key: self.on_toggle_enabled(k),
                )
                enable_btn.pack(side="left", padx=self._w(2))
                clear_btn = ttk.Button(
                    actions,
                    text="清除",
                    style="Small.TButton",
                    command=lambda k=key: self.on_clear(k),
                )
                clear_btn.pack(side="left", padx=self._w(2))

                self.rows[key] = {
                    "row": row,
                    "bg": this_bg,
                    "name": name,
                    "hotkey": hk,
                    "state": state,
                    "change": change_btn,
                    "enable": enable_btn,
                    "clear": clear_btn,
                }
            self.rows_key_sig = sig

        for key in ctrl.item_map:
            self._update_row(key)

    def _update_row(self, key: str) -> None:
        ctrl = self.ctrls[self.active_pid]
        it = ctrl.item_map.get(key)
        w = self.rows.get(key)
        if not it or not w:
            return
        w["name"].configure(text=it.name)
        st = self._row_state(ctrl, key, it)
        combo: Combo | None = st["combo"]
        if st["capturing"]:
            w["hotkey"].configure(text="等待按键…", bg=PILL_BG, fg=MUTED)
            w["change"].configure(text="按键…")
        elif combo:
            w["hotkey"].configure(
                text=combo.display, bg=GREEN_SOFT, fg=GREEN
            )
            w["change"].configure(text="更改")
        else:
            w["hotkey"].configure(text="未设置", bg=PILL_BG, fg=MUTED)
            w["change"].configure(text="更改")

        if st["visible"]:
            w["state"].configure(text="● 显示", fg=GREEN)
        else:
            w["state"].configure(text="● 隐藏", fg=MUTED)

        if combo:
            w["enable"].configure(
                text="停用" if st["enabled"] else "启用",
                state="normal",
            )
            w["clear"].configure(state="normal")
        else:
            w["enable"].configure(text="—", state="disabled")
            w["clear"].configure(state="disabled")

    # ------------------------------------------------------------ 场景/绑定
    def _on_scene_selected(self, _event=None) -> None:
        ctrl = self.ctrls[self.active_pid]
        pos = self.scene_combo.current()
        if pos < 0 or pos >= len(ctrl.scene_choices):
            return
        key, name, _label = ctrl.scene_choices[pos]
        ctrl.scene_key = key
        ctrl.scene_name = name
        cfgmod.set_scene(self.cfg, ctrl.pid, name)
        self._save()
        self._load_items_for_scene(ctrl)
        self._update_hook_bindings()
        self._rebuild_rows()
        self.log(f"[{ctrl.title}] 已切换到场景「{name}」。")

    def _binding_id(self, pid: str, scene: str, key: str) -> str:
        return f"{pid}|{scene}|{key}"

    def _update_hook_bindings(self) -> None:
        bindings: list[Binding] = []
        for pid in PLATFORM_ORDER:
            ctrl = self.ctrls[pid]
            if not ctrl.scene_name:
                continue
            for key, combo in cfgmod.all_combos(self.cfg, pid, ctrl.scene_name).items():
                if key in ctrl.item_map:
                    bindings.append(
                        Binding(id=self._binding_id(pid, ctrl.scene_name, key), combo=combo)
                    )
        self.hook.update_bindings(bindings)

    def _save(self) -> None:
        try:
            cfgmod.save_config(self.cfg_path, self.cfg)
        except Exception as exc:  # noqa: BLE001
            self.log(f"保存配置失败：{exc!r}")

    # ------------------------------------------------------------ 快捷键
    def _poll_hook_events(self) -> None:
        try:
            while True:
                ev = self.hook.events.get_nowait()
                if isinstance(ev, HotkeyPressed):
                    self._on_hotkey(ev.binding_id)
                elif isinstance(ev, HotkeyCaptured):
                    self._on_captured(ev.combo)
                elif isinstance(ev, CaptureCancelled):
                    self._end_capture()
                    self.log("已取消快捷键录制。")
                elif isinstance(ev, HookStatus):
                    self.log(ev.message)
        except queue.Empty:
            pass
        self.root.after(40, self._poll_hook_events)

    def _on_hotkey(self, binding_id: str) -> None:
        parts = binding_id.split("|", 2)
        if len(parts) != 3:
            return
        pid, scene, key = parts
        ctrl = self.ctrls.get(pid)
        if not ctrl or ctrl.scene_name != scene:
            return
        it = ctrl.item_map.get(key)
        if not it or ctrl.scene_key is None:
            return
        desired = not ctrl.visible.get(key, it.visible)
        ctrl.visible[key] = desired
        if pid == self.active_pid:
            self._update_row(key)
        self.command_queue.put(
            (pid, ctrl.scene_key, it.item_id, desired, key, it.name)
        )
        self.log(f"[{ctrl.title}] 「{it.name}」→ {'显示' if desired else '隐藏'}")

    def on_record(self, key: str) -> None:
        ctrl = self.ctrls[self.active_pid]
        if key not in ctrl.item_map:
            return
        if self.capture and self.capture != (ctrl.pid, key):
            old_pid, old_key = self.capture
            self.capture = (ctrl.pid, key)
            if old_pid == self.active_pid:
                self._update_row(old_key)
        self.capture = (ctrl.pid, key)
        self.hook.begin_capture("hotkey")
        self._update_row(key)
        self.log(
            f"[{ctrl.title}] 正在录制「{ctrl.item_map[key].name}」的快捷键："
            "请按下想要的单键或组合键（Esc 取消）。"
            "要设置单键，请先松开 Ctrl / Alt / Shift / Win。"
            "录制期间会临时拦截按键，其他平台不会触发。"
        )

    def _end_capture(self) -> None:
        old = self.capture
        self.capture = None
        if old:
            old_pid, old_key = old
            if old_pid == self.active_pid:
                self._update_row(old_key)

    def _on_captured(self, combo: Combo) -> None:
        cap = self.capture
        self._end_capture()
        if not cap:
            return
        pid, key = cap
        ctrl = self.ctrls.get(pid)
        if not ctrl or not ctrl.scene_name or key not in ctrl.item_map:
            return
        if not combo.mods:
            vk = combo.vk
            if not (0x70 <= vk <= 0x87):  # F1~F24 不输入字符，直接放行
                if not messagebox.askyesno(
                    "确认使用单键",
                    f"你正在把单个按键「{combo.display}」设为快捷键。\n\n"
                    "本工具正常使用时不会拦截按键，因此按下这个键时，"
                    "其他软件也会同时收到：\n"
                    "例如在聊天框里会输入该字符，或触发其他平台的功能。\n\n"
                    "确定要使用这个单键吗？\n\n"
                    "提示：Esc 固定用于取消录制，不能设为单键；"
                    "建议优先使用 F1~F12 或带 Ctrl / Alt 的组合键。",
                    parent=self.root,
                    default=messagebox.YES,
                ):
                    self.log("已取消设置单键快捷键。")
                    return
        others = cfgmod.find_bindings_with_combo(
            self.cfg, combo, exclude=(pid, ctrl.scene_name, key)
        )
        it = ctrl.item_map.get(key)
        cfgmod.set_combo(
            self.cfg,
            pid,
            ctrl.scene_name,
            key,
            combo,
            enabled=True,
            name=it.name if it else None,
        )
        self._save()
        self._update_hook_bindings()
        if pid == self.active_pid:
            self._update_row(key)
        note = (
            "（单键，正常按下时也会同时发送给其他软件）"
            if not combo.mods and not (0x70 <= combo.vk <= 0x87)
            else ""
        )
        shared = ""
        if others:
            parts = []
            for opid, oscene, okey in others:
                oc = self.ctrls.get(opid)
                oname = oc.item_map[okey].name if (oc and okey in oc.item_map) else okey
                otitle = oc.title if oc else opid
                parts.append(f"{otitle}「{oname}」")
            shared = f"（同一快捷键现在同时控制 {len(others) + 1} 个素材：{'、'.join(parts)}）"
        self.log(
            f"[{ctrl.title}] 「{it.name if it else key}」快捷键已设为 {combo.display}{note}{shared}"
        )

    def on_toggle_enabled(self, key: str) -> None:
        ctrl = self.ctrls[self.active_pid]
        if key not in ctrl.item_map or not ctrl.scene_name:
            return
        b = cfgmod.get_binding(self.cfg, ctrl.pid, ctrl.scene_name, key)
        if not b:
            self.log("请先点击「更改」录制快捷键，再启用/停用。")
            return
        new = not bool(b.get("enabled", True))
        cfgmod.set_enabled(self.cfg, ctrl.pid, ctrl.scene_name, key, new)
        self._save()
        self._update_hook_bindings()
        self._update_row(key)
        self.log(
            f"[{ctrl.title}] 「{ctrl.item_map[key].name}」快捷键已{'启用' if new else '停用'}"
        )

    def on_clear(self, key: str) -> None:
        ctrl = self.ctrls[self.active_pid]
        if key not in ctrl.item_map or not ctrl.scene_name:
            return
        if not cfgmod.get_binding(self.cfg, ctrl.pid, ctrl.scene_name, key):
            return
        cfgmod.remove_binding(self.cfg, ctrl.pid, ctrl.scene_name, key)
        self._save()
        self._update_hook_bindings()
        self._update_row(key)
        self.log(f"[{ctrl.title}] 已清除「{ctrl.item_map[key].name}」的快捷键")

    # ------------------------------------------------------------ 操作
    def _manual_refresh(self) -> None:
        for ctrl in self.ctrls.values():
            ctrl.refresh_event.set()
        self.log("正在重新扫描三个平台的素材…")

    def _on_command_done(
        self, pid: str, key: str, actual: bool | None, err: str | None, name: str
    ) -> None:
        ctrl = self.ctrls.get(pid)
        if not ctrl:
            return
        if err:
            self.log(f"[{ctrl.title}] 设置「{name}」失败：{err}")
            ctrl.refresh_event.set()
            return
        ctrl.visible[key] = bool(actual)
        if pid == self.active_pid:
            self._update_row(key)
        self.log(f"[{ctrl.title}] 「{name}」现在{'显示' if actual else '隐藏'}")

    # ------------------------------------------------------------ 受控启动自动化
    def _patch_shortcuts_worker(self, notify: bool = False) -> None:
        """把快手/小红书的桌面、开始菜单、任务栏固定快捷方式改为带 --inspect 的受控启动。

        工具运行期间每 60 秒复查一次：平台更新后快捷方式可能被重置或指向新版本目录，
        自动重新指向版本目录中的 exe 并补上参数（只改 .lnk 文件，不碰进程）。
        """
        while not self.stop_event.is_set():
            try:
                msgs, errs = ensure_shortcuts_patched()
            except Exception as exc:  # noqa: BLE001
                msgs, errs = [], [f"快捷方式设置异常：{exc!r}"]
            for m in msgs:
                self.post(self.log, m)
            for e in errs:
                self.post(self.log, e)
            if notify:
                self.post(self._shortcuts_notify, len(msgs), len(errs))
                return
            if self.stop_event.wait(60.0):
                break

    def _shortcuts_notify(self, n_ok: int, n_err: int) -> None:
        if n_ok == 0 and n_err == 0:
            messagebox.showinfo(
                "受控启动设置",
                "快手/小红书的快捷方式已经是受控启动，无需修改。",
                parent=self.root,
            )
        else:
            messagebox.showinfo(
                "受控启动设置",
                f"已更新 {n_ok} 个快捷方式"
                + (f"，{n_err} 个失败（详见日志）。" if n_err else "。\n"
                   "之后从桌面或开始菜单打开快手/小红书即为受控模式。"),
                parent=self.root,
            )

    def _app_launch_command(self) -> tuple[str, str, str]:
        if getattr(sys, "frozen", False):
            exe = sys.executable
            return exe, "", str(Path(exe).resolve().parent)
        script = Path(__file__).resolve()
        return sys.executable, f'"{script}"', str(script.parent)

    def _startup_repair(self) -> None:
        try:
            pdir, _where = find_plugin_dir()
            if not pdir:
                self.post(self.log, "未检测到视频号直播伴侣，跳过插件自检。")
                return
            ok, msg = install_plugin()
            first = msg.replace("\n", " ")[:180]
            self.post(self.log, ("[视频号] 启动自检：" if ok else "[视频号] 启动自检失败：") + first)
        except Exception as exc:  # noqa: BLE001
            self.post(self.log, f"启动自检异常：{exc!r}")

    def _sync_autostart(self) -> None:
        try:
            want = bool(self.cfg.get("auto_start_main", True))
            exists = autostart.task_exists(autostart.MAIN_TASK)
            exe, args, wd = self._app_launch_command()
            if want:
                if not exists:
                    ok, msg = autostart.register_main_task(exe, args, wd)
                    self.post(self.log, ("开机自启：" if ok else "开机自启失败：") + msg)
                elif not autostart.main_task_matches(exe, args, wd):
                    ok, msg = autostart.register_main_task(exe, args, wd)
                    self.post(
                        self.log,
                        (
                            "开机自启：检测到计划任务指向旧路径/旧程序，已更新为当前程序。"
                            if ok
                            else "开机自启修复失败：" + msg
                        ),
                    )
            elif exists:
                ok, msg = autostart.unregister_main_task()
                self.post(self.log, ("已关闭开机自启。" if ok else "关闭开机自启失败：") + msg)
        except Exception as exc:  # noqa: BLE001
            self.post(self.log, f"同步开机自启失败：{exc!r}")

    def _guard_status(self) -> str:
        guard_exe = (
            Path(os.environ.get("ProgramData", r"C:\ProgramData"))
            / "KJJ"
            / "plugin_guard.exe"
        )
        try:
            task_ok = autostart.task_exists(autostart.GUARD_TASK)
        except Exception:
            task_ok = False
        if guard_exe.is_file() and task_ok:
            return "已安装：随系统启动自动修复插件（不可关闭）"
        if guard_exe.is_file():
            return "守护程序已安装，但开机任务未注册；请重新运行安装包"
        return "未安装；请重新运行安装包以启用开机插件守护"

    def open_settings(self) -> None:
        dlg = tk.Toplevel(self.root)
        dlg.title("设置")
        dlg.configure(bg=WHITE)
        dlg.transient(self.root)
        dlg.grab_set()
        dlg.resizable(False, False)

        body = tk.Frame(dlg, bg=WHITE)
        body.pack(fill="both", expand=True, padx=self._w(18), pady=self._w(16))

        tk.Label(
            body,
            text="启动与守护",
            bg=WHITE,
            fg=TEXT,
            font=(FONT, 11, "bold"),
            anchor="w",
        ).pack(fill="x")
        auto_var = tk.BooleanVar(value=bool(self.cfg.get("auto_start_main", True)))
        ttk.Checkbutton(
            body,
            text="开机自动启动本工具（默认开启）",
            variable=auto_var,
        ).pack(anchor="w", pady=(self._w(8), self._w(6)))
        tk.Label(
            body,
            text="关闭后，下次登录不会自动打开本工具；视频号插件仍由守护在开机时修复。",
            bg=WHITE,
            fg=MUTED,
            font=(FONT, 9),
            justify="left",
            wraplength=self._w(520),
            anchor="w",
        ).pack(fill="x")

        tk.Frame(body, bg=LINE, height=1).pack(fill="x", pady=self._w(12))

        tk.Label(
            body,
            text="视频号插件守护",
            bg=WHITE,
            fg=TEXT,
            font=(FONT, 10, "bold"),
            anchor="w",
        ).pack(fill="x")
        tk.Label(
            body,
            text=self._guard_status(),
            bg=WHITE,
            fg=MUTED,
            font=(FONT, 9),
            justify="left",
            wraplength=self._w(520),
            anchor="w",
        ).pack(fill="x", pady=(self._w(4), self._w(6)))

        try:
            pdir, where = find_plugin_dir()
        except Exception:
            pdir, where = None, ""
        if pdir:
            dll = pdir / "fl_control.dll"
            plugin_text = (
                f"视频号插件：{'已安装' if dll.is_file() else '缺失'}\n"
                f"{pdir}"
            )
        else:
            plugin_text = "视频号插件：未检测到视频号直播伴侣插件目录（先打开一次视频号直播伴侣）"
        tk.Label(
            body,
            text=plugin_text,
            bg=WHITE,
            fg=MUTED,
            font=(FONT, 9),
            justify="left",
            wraplength=self._w(520),
            anchor="w",
        ).pack(fill="x")

        tk.Frame(body, bg=LINE, height=1).pack(fill="x", pady=self._w(12))

        tk.Label(
            body,
            text="快手 / 小红书（受控启动）",
            bg=WHITE,
            fg=TEXT,
            font=(FONT, 10, "bold"),
            anchor="w",
        ).pack(fill="x")
        tk.Label(
            body,
            text=(
                "这两个平台是 Electron 应用，只有以「受控模式」启动后本工具才能控制素材。\n"
                "本工具只会自动把快手/小红书的桌面、开始菜单、任务栏固定快捷方式改为带受控启动参数，\n"
                "绝不会强制关闭或重启正在运行的直播助手。\n"
                "如果助手已经在运行但未连接（例如安装前就开着），请等合适时机完全退出后，\n"
                "再从桌面/开始菜单图标重新打开，即可直接连接；也可以点提示条的「以受控模式重启」。"
            ),
            bg=WHITE,
            fg=MUTED,
            font=(FONT, 9),
            justify="left",
            wraplength=self._w(520),
            anchor="w",
        ).pack(fill="x", pady=(self._w(4), self._w(6)))
        ctl_shortcuts_var = tk.BooleanVar(
            value=bool(self.cfg.get("options", {}).get("controlled_shortcuts", True))
        )
        ttk.Checkbutton(
            body,
            text="保存后保持快手/小红书快捷方式为受控启动（取消勾选＝恢复普通启动）",
            variable=ctl_shortcuts_var,
        ).pack(anchor="w", pady=(self._w(4), self._w(6)))
        sbtns = tk.Frame(body, bg=WHITE)
        sbtns.pack(anchor="w")
        ttk.Button(
            sbtns,
            text="立即恢复普通启动",
            style="Ghost.TButton",
            command=lambda: self._apply_shortcut_mode(False, ctl_shortcuts_var),
        ).pack(side="left")
        ttk.Button(
            sbtns,
            text="立即应用受控启动",
            style="Ghost.TButton",
            command=lambda: self._apply_shortcut_mode(True, ctl_shortcuts_var),
        ).pack(side="left", padx=(self._w(8), 0))

        btns = tk.Frame(body, bg=WHITE)
        btns.pack(fill="x", pady=(self._w(16), 0))

        def save() -> None:
            self.cfg["auto_start_main"] = bool(auto_var.get())
            old_ctl = bool(
                self.cfg.get("options", {}).get("controlled_shortcuts", True)
            )
            new_ctl = bool(ctl_shortcuts_var.get())
            self.cfg.setdefault("options", {})["controlled_shortcuts"] = new_ctl
            self._save()
            if new_ctl != old_ctl:
                self._kick_shortcut_worker()
            exe, args, wd = self._app_launch_command()
            try:
                if auto_var.get():
                    ok, msg = autostart.register_main_task(exe, args, wd)
                else:
                    ok, msg = autostart.unregister_main_task()
            except Exception as exc:  # noqa: BLE001
                ok, msg = False, str(exc)
            self.log(("开机自启设置：" if ok else "开机自启设置失败：") + msg)
            dlg.destroy()

        ttk.Button(
            btns, text="保存", style="Accent.TButton", command=save
        ).pack(side="right")
        ttk.Button(
            btns, text="取消", style="Ghost.TButton", command=dlg.destroy
        ).pack(side="right", padx=(0, self._w(8)))

        dlg.update_idletasks()
        w = max(dlg.winfo_reqwidth(), self._w(580))
        h = dlg.winfo_reqheight()
        x = self.root.winfo_rootx() + (self.root.winfo_width() - w) // 2
        y = self.root.winfo_rooty() + (self.root.winfo_height() - h) // 2
        dlg.geometry(f"{w}x{h}+{max(0, x)}+{max(0, y)}")

    def on_repair_plugin(self) -> None:
        self.root.configure(cursor="watch")
        try:
            ok, msg = install_plugin()
        finally:
            self.root.configure(cursor="")
        if ok:
            self.log("视频号插件已安装/更新。")
            messagebox.showinfo("插件已安装", msg, parent=self.root)
        else:
            self.log(f"视频号插件安装失败：{msg.splitlines()[0]}")
            messagebox.showwarning("插件安装失败", msg, parent=self.root)

    def open_help(self) -> None:
        candidates = [
            Path(sys.executable).resolve().parent / "README.md",
            resource_root() / "README.md",
            Path(__file__).resolve().parent / "README.md",
        ]
        for p in candidates:
            if p.exists():
                try:
                    os.startfile(str(p))
                    return
                except Exception as exc:  # noqa: BLE001
                    self.log(f"打开帮助失败：{exc!r}")
                    return
        self.log("没有找到 README.md。")

    # ------------------------------------------------------------ 关闭
    def on_close(self) -> None:
        try:
            self.stop_event.set()
            self.command_queue.put(None)
            for ctrl in self.ctrls.values():
                ctrl.refresh_event.set()
            self.shortcut_event.set()
            self.hook.stop()
            for ctrl in self.ctrls.values():
                try:
                    ctrl.adapter.close()
                except Exception:
                    pass
        finally:
            try:
                self.root.destroy()
            except Exception:
                pass
