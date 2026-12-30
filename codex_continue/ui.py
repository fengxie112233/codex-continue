"""Tkinter 界面：Codex 续航助手。

只使用 Python 自带的 tkinter/ttk，不依赖第三方 GUI 库。
"""

from __future__ import annotations

import ctypes
import json
import math
import os
import queue
import threading
import time
import traceback
from pathlib import Path
from tkinter import messagebox, ttk
import tkinter as tk
from typing import Any
from uuid import uuid4

from . import APP_NAME, APP_VERSION
from .arbiter import TaskArbiter
from .catalog import build_catalog, is_thread_writer_locked
from .codex_client import CodexClient
from .engine import ACTIVE_STATES, TERMINAL_STATES, ContinueEngine, RunConfig
from .power_guard import DEFAULT_REASON as POWER_GUARD_REASON
from .power_guard import WindowsPowerGuard
from .quota import QuotaSnapshot, RateWindow
from .refresh import RefreshConfig, RefreshEngine
from .settings import (
    FIXED_PROMPT,
    GOAL_PROMPT,
    REFRESH_PROMPT,
    REFRESH_WINDOW_END,
    REFRESH_WINDOW_START,
    SETTINGS_VERSION,
    SettingsStore,
    normalize_clock_text,
)
from .timeutil import (
    BJT,
    fmt_bjt,
    fmt_duration,
    from_ts,
    parse_bjt_fields,
)

FONT = "Microsoft YaHei UI"
BG = "#EEF2F7"
CARD = "#FFFFFF"
BORDER = "#DDE5EF"
TEXT = "#15213B"
TEXT_SECONDARY = "#64748B"
TEXT_MUTED = "#94A3B8"
ACCENT = "#4F46E5"
ACCENT_HOVER = "#4338CA"
ACCENT_PALE = "#EEF2FF"
ACCENT_DARK = "#3730A3"
SUCCESS = "#0F9F7F"
SUCCESS_PALE = "#E8F8F3"
WARNING = "#D97706"
WARNING_PALE = "#FFF7E6"
DANGER = "#DC2626"
DANGER_PALE = "#FEF2F2"
BLUE_PALE = "#EAF3FF"
CONSOLE_BG = "#0E1729"
CLOSE_GRACE_SECONDS = 8.0
# resuming 是界面在点击“继续”后、引擎尚未发出下一个状态前的过渡态，也必须锁定。
UI_ACTIVE_STATES = set(ACTIVE_STATES) | {"resuming"}


def _mix(c1: str, c2: str, ratio: float) -> str:
    a = tuple(int(c1[i : i + 2], 16) for i in (1, 3, 5))
    b = tuple(int(c2[i : i + 2], 16) for i in (1, 3, 5))
    r = tuple(round(x * (1 - ratio) + y * ratio) for x, y in zip(a, b))
    return "#%02x%02x%02x" % r


def _round_rect(canvas: tk.Canvas, x1: float, y1: float, x2: float, y2: float, r: float, **kwargs: Any) -> int:
    points = [
        x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r,
        x2, y2 - r, x2, y2, x2 - r, y2, x1 + r, y2,
        x1, y2, x1, y2 - r, x1, y1 + r, x1, y1,
    ]
    return canvas.create_polygon(points, smooth=True, splinesteps=18, **kwargs)


class FlatButton(tk.Button):
    PALETTES = {
        "primary": (ACCENT, ACCENT_HOVER, "#FFFFFF", "#E0E7FF", "#6366F1"),
        "soft": ("#EEF2FF", "#E0E7FF", "#3730A3", "#F1F5F9", "#94A3B8"),
        "danger": ("#FEF2F2", "#FEE2E2", "#B91C1C", "#F1F5F9", "#94A3B8"),
        "mini": ("#EEF2FF", "#E0E7FF", "#4F46E5", "#F1F5F9", "#94A3B8"),
    }

    def __init__(self, parent: tk.Misc, text: str, command: Any, kind: str = "primary", **kwargs: Any):
        normal, hover, fg, disabled_bg, disabled_fg = self.PALETTES[kind]
        self._normal_bg = normal
        self._hover_bg = hover
        self._disabled_bg = disabled_bg
        self._kind = kind
        font = kwargs.pop("font", (FONT, 10, "bold") if kind != "mini" else (FONT, 9))
        padx = kwargs.pop("padx", 16 if kind != "mini" else 9)
        pady = kwargs.pop("pady", 9 if kind != "mini" else 4)
        super().__init__(
            parent,
            text=text,
            command=command,
            font=font,
            bg=normal,
            fg=fg,
            activebackground=hover,
            activeforeground=fg,
            disabledforeground=disabled_fg,
            relief="flat",
            borderwidth=0,
            highlightthickness=0,
            cursor="hand2",
            padx=padx,
            pady=pady,
            takefocus=1,
            **kwargs,
        )
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)

    def _on_enter(self, _event: Any) -> None:
        if str(self.cget("state")) == "normal":
            self.configure(bg=self._hover_bg)

    def _on_leave(self, _event: Any) -> None:
        if str(self.cget("state")) == "normal":
            self.configure(bg=self._normal_bg)

    def set_enabled(self, enabled: bool) -> None:
        self.configure(
            state="normal" if enabled else "disabled",
            bg=self._normal_bg if enabled else self._disabled_bg,
            cursor="hand2" if enabled else "arrow",
        )


class QuotaCard(tk.Frame):
    def __init__(self, parent: tk.Misc, title: str, accent: str):
        super().__init__(parent, bg=CARD, highlightbackground=BORDER, highlightthickness=1, height=130)
        self.grid_propagate(False)
        self.accent = accent
        self.kind = "five" if "5" in title else "weekly"
        self.snapshot: QuotaSnapshot | None = None
        self.window: RateWindow | None = None
        self._remaining = 0.0
        self._last_draw_width = 0
        inner = tk.Frame(self, bg=CARD)
        inner.pack(fill="both", expand=True, padx=17, pady=(12, 10))

        top = tk.Frame(inner, bg=CARD)
        top.pack(fill="x")
        self.title_label = tk.Label(top, text=title, bg=CARD, fg=TEXT, font=(FONT, 11, "bold"))
        self.title_label.pack(side="left")
        self.reset_label = tk.Label(top, text="等待读取额度", bg=ACCENT_PALE, fg=ACCENT_DARK, font=(FONT, 8), padx=8, pady=2)
        self.reset_label.pack(side="right")

        main = tk.Frame(inner, bg=CARD)
        main.pack(fill="x", pady=(4, 2))
        self.percent_label = tk.Label(main, text="--%", bg=CARD, fg=accent, font=(FONT, 24, "bold"))
        self.percent_label.pack(side="left")
        self.avail_label = tk.Label(main, text="可用", bg=CARD, fg=TEXT_SECONDARY, font=(FONT, 9))
        self.avail_label.pack(side="left", anchor="s", padx=(3, 0), pady=(0, 7))
        self.used_label = tk.Label(main, text="", bg=CARD, fg=TEXT_SECONDARY, font=(FONT, 9))
        self.used_label.pack(side="right", anchor="s", pady=(0, 6))

        self.bar = tk.Canvas(inner, height=8, bg=CARD, highlightthickness=0)
        self.bar.pack(fill="x", pady=(0, 5))
        self.bar.bind("<Configure>", self._redraw_bar)
        self.foot_label = tk.Label(inner, text="正在读取 Codex 实时额度…", bg=CARD, fg=TEXT_SECONDARY, font=(FONT, 8))
        self.foot_label.pack(anchor="w")

    def _redraw_bar(self, _event: Any = None) -> None:
        width = max(1, self.bar.winfo_width())
        self._last_draw_width = width
        self.bar.delete("all")
        self.bar.create_rectangle(0, 2, width, 8, fill="#E8EDF5", outline="")
        filled = int(round(width * self._remaining / 100.0))
        if filled > 0:
            if self._remaining > 30:
                color = self.accent
            elif self._remaining > 0:
                color = WARNING
            else:
                color = DANGER
            self.bar.create_rectangle(0, 2, max(3, filled), 8, fill=color, outline="")

    def _color_for(self, remaining: float) -> str:
        if remaining <= 0:
            return DANGER
        if remaining <= 20:
            return WARNING
        return self.accent

    def set_snapshot(self, snapshot: QuotaSnapshot | None) -> None:
        self.snapshot = snapshot
        window = None
        if snapshot is not None:
            window = snapshot.five_hour if self.kind == "five" else snapshot.weekly
        self.window = window
        if window is None:
            self._remaining = 0.0
            self.percent_label.configure(text="--%", fg=TEXT_MUTED)
            self.used_label.configure(text="")
            self.reset_label.configure(text="暂无数据", bg="#F1F5F9", fg=TEXT_SECONDARY)
            self.foot_label.configure(text="未读取到这项额度；稍后会自动重试。")
            self._redraw_bar()
            return
        self._remaining = window.remaining_percent
        color = self._color_for(self._remaining)
        self.percent_label.configure(text=window.remaining_text + "%", fg=color)
        if self._remaining >= 99.95:
            self.used_label.configure(text="已用 0% · 满额")
        else:
            self.used_label.configure(text=f"已用 {window.used_text}%")
        if window.resets_at:
            self.reset_label.configure(
                text="北京时间 " + fmt_bjt(float(window.resets_at), "%m-%d %H:%M") + " 刷新",
                bg=ACCENT_PALE,
                fg=ACCENT_DARK,
            )
        else:
            self.reset_label.configure(text="刷新时间未知", bg="#F1F5F9", fg=TEXT_SECONDARY)
        self._redraw_bar()
        self.refresh_time(time.time())

    def refresh_time(self, now: float) -> None:
        window = self.window
        if window is None:
            return
        if window.resets_at:
            left = float(window.resets_at) - now
            if left > 0:
                self.foot_label.configure(text=f"距刷新还有 {fmt_duration(left)}")
            else:
                self.foot_label.configure(text="已到预计刷新时间，正在等待新的额度数据…")
        else:
            self.foot_label.configure(text="额度数据来自 Codex；刷新时间由服务端决定。")


class CodexContinueApp:
    STATE_META = {
        "idle": ("#94A3B8", "就绪"),
        "starting": ("#3B82F6", "正在启动"),
        "running": ("#2563EB", "GPT 工作中"),
        "interval": ("#0EA5E9", "等待下一轮"),
        "waiting_quota": ("#D97706", "等待额度刷新"),
        "waiting_retry": ("#D97706", "稍后重试"),
        "pausing": ("#D97706", "正在暂停"),
        "stopping": ("#DC2626", "正在停止"),
        "paused": ("#7C3AED", "已暂停"),
        "resuming": ("#3B82F6", "正在继续"),
        "ended": ("#059669", "任务已结束"),
        "stopped": ("#64748B", "已手动停止"),
        "error": ("#DC2626", "任务出错"),
    }

    LEVEL_FOR_STATE = {
        "starting": "info",
        "running": "info",
        "interval": "info",
        "waiting_quota": "warning",
        "waiting_retry": "warning",
        "pausing": "warning",
        "stopping": "warning",
        "paused": "warning",
        "resuming": "info",
        "ended": "success",
        "stopped": "warning",
        "error": "error",
    }

    REFRESH_STATE_META = {
        "idle": ("#94A3B8", "未启动"),
        "starting": ("#3B82F6", "正在连接"),
        "waiting_window": ("#64748B", "等待刷新时段"),
        "waiting_continuation": ("#7C3AED", "续航优先 · 已让位"),
        "waiting_weekly": ("#7C3AED", "等待周重置交接"),
        "checking_window": ("#2563EB", "核对计时"),
        "waiting_quota": ("#D97706", "等待额度"),
        "waiting_refresh": ("#D97706", "等待 5 小时刷新"),
        "cooldown": ("#0EA5E9", "刷新间隔等待"),
        "waiting_retry": ("#D97706", "稍后重试"),
        "sending": ("#2563EB", "正在唤醒"),
        "stopped": ("#64748B", "已停止"),
        "error": ("#DC2626", "出错"),
    }

    REFRESH_LEVEL_FOR_STATE = {
        "starting": "info",
        "waiting_window": "info",
        "waiting_continuation": "info",
        "waiting_weekly": "info",
        "checking_window": "info",
        "waiting_quota": "warning",
        "waiting_refresh": "info",
        "cooldown": "info",
        "waiting_retry": "warning",
        "sending": "info",
        "stopped": "warning",
        "error": "error",
    }

    def __init__(self, root: tk.Tk, *, auto_start: bool = False):
        self.root = root
        self._auto_start_requested = bool(auto_start)
        self._closing = False
        self._ui_queue: queue.Queue[tuple[str, Any]] = queue.Queue()
        self._store = SettingsStore()
        self.settings = self._store.load()
        self._prompts = dict(self.settings["prompts"])
        self._editor_mode = str(self.settings["mode"])
        self._suppress_filter = False
        self._loading = False
        self._last_clock_second = -1
        self._log_handle: Any = None
        self._log_path: Path | None = None
        self._last_state_key: tuple[str, str] | None = None
        self._last_logged_state_key: tuple[str, str] | None = None
        self.client: CodexClient | None = None
        self.engine: ContinueEngine | None = None
        self.threads: list[dict[str, Any]] = []
        self.selected_thread: dict[str, Any] | None = None
        self._pending_selected_id: str | None = self.settings.get("selected_thread_id")
        self._state = "idle"
        self._state_data: dict[str, Any] = {}
        self._state_message = ""
        self._completed_turns = 0
        self._config_locked: bool | None = None
        self._quota_snapshot: QuotaSnapshot | None = None
        self._power_guard: WindowsPowerGuard | None = None
        self._arbiter = TaskArbiter()
        self._refresh_engine: RefreshEngine | None = None
        self._refresh_window: tk.Toplevel | None = None
        self._refresh_threads: list[dict[str, Any]] = []
        self._refresh_selected_thread: dict[str, Any] | None = None
        self._refresh_active_thread_id: str | None = None
        self._refresh_active_thread_title = ""
        self._refresh_state = "idle"
        self._refresh_state_message = "选择专用聊天。平时点“每日唤醒”，要先用完本周额度则点“周重置后接手”。"
        self._refresh_state_data: dict[str, Any] = {}
        self._refresh_last_ping_at = float(self.settings.get("refresh_last_ping_at") or 0.0)
        self._refresh_reset_hint = ""
        try:
            recent = self._store.load_ping()
            if recent:
                self._refresh_last_ping_at = recent[0]
        except (ValueError, OSError, OverflowError):
            self._refresh_reset_hint = " · 冷却记录异常，启动前请核对"
        self._refresh_completed = 0
        self._refresh_last_logged_state: tuple[str, str] | None = None
        self._refresh_log_handle: Any = None
        self._refresh_log_path: Path | None = None
        self._refresh_config_locked: bool | None = None
        self.refresh_thread_combo: ttk.Combobox | None = None
        self.refresh_prompt_entry: tk.Entry | None = None
        self.refresh_start_entry: tk.Entry | None = None
        self.refresh_end_entry: tk.Entry | None = None

        self._setup_window()
        self._setup_variables()
        self._build_ui()
        self._init_power_guard()
        self._bind_shortcuts()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.report_callback_exception = self._tk_exception

        self._tick_after = self.root.after(80, self._tick)
        self._connect_after = self.root.after(180, self._connect_async)

    # ------------------------------------------------------------------ window/style
    def _setup_window(self) -> None:
        self.root.title(f"{APP_NAME}  v{APP_VERSION}")
        self.root.configure(bg=BG)
        try:
            icon_path = Path(__file__).resolve().parent.parent / "assets" / "codex_continue.ico"
            if icon_path.exists() and os.name == "nt":
                self.root.iconbitmap(default=str(icon_path))
        except tk.TclError:
            pass
        screen_w, screen_h = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        work_left, work_top, work_w, work_h = 0, 0, screen_w, screen_h
        if os.name == "nt":
            try:
                from ctypes import wintypes

                work_rect = wintypes.RECT()
                # SPI_GETWORKAREA = 0x0030，排除任务栏区域，避免窗口底部被遮住。
                if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(work_rect), 0):
                    work_left, work_top = work_rect.left, work_rect.top
                    work_w, work_h = work_rect.right - work_rect.left, work_rect.bottom - work_rect.top
            except Exception:
                pass
        width = min(1320, max(1000, work_w - 24))
        height = min(940, max(760, work_h - 24))
        x = work_left + max(0, (work_w - width) // 2)
        y = work_top + max(0, (work_h - height) // 2)
        self.root.geometry(f"{width}x{height}+{x}+{y}")
        self.root.minsize(min(1180, work_w), min(880, work_h))
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure(
            "Treeview",
            background=CARD,
            fieldbackground=CARD,
            foreground=TEXT,
            rowheight=30,
            borderwidth=0,
            relief="flat",
            font=(FONT, 9),
        )
        style.map(
            "Treeview",
            background=[("selected", "#E7EBFF")],
            foreground=[("selected", "#24215F")],
        )
        style.configure(
            "Treeview.Heading",
            background="#F6F8FC",
            foreground=TEXT_SECONDARY,
            relief="flat",
            borderwidth=0,
            font=(FONT, 9, "bold"),
            padding=(8, 7),
        )
        style.map("Treeview.Heading", background=[("active", "#EDF1F8")])
        style.configure(
            "TCombobox",
            fieldbackground="#F8FAFC",
            background="#F8FAFC",
            foreground=TEXT,
            arrowcolor=TEXT_SECONDARY,
            bordercolor=BORDER,
            lightcolor=BORDER,
            darkcolor=BORDER,
            padding=(7, 5),
            font=(FONT, 9),
        )
        style.map("TCombobox", fieldbackground=[("readonly", "#F8FAFC")])
        self.root.option_add("*TCombobox*Listbox.font", (FONT, 10))
        self.root.option_add("*Font", (FONT, 10))

    def _setup_variables(self) -> None:
        s = self.settings
        self.mode_var = tk.StringVar(value=self._editor_mode)
        self.interval_var = tk.StringVar(value=str(s["interval_seconds"]))
        self.stop_time_var = tk.IntVar(value=1 if s["stop_time_enabled"] else 0)
        self.stop_date_var = tk.StringVar(value=s["stop_date"])
        self.stop_time_text_var = tk.StringVar(value=s["stop_time"])
        self.weekly_stop_var = tk.IntVar(value=1 if s["weekly_stop_enabled"] else 0)
        self.auto_var = tk.IntVar(value=1 if s["autonomous_no_approval"] else 0)
        self.prevent_shutdown_var = tk.IntVar(value=1 if s.get("prevent_shutdown", True) else 0)
        self.power_status_var = tk.StringVar(value="防关机/睡眠保护：初始化中…")
        self.refresh_thread_var = tk.StringVar(value="")
        self.refresh_prompt_var = tk.StringVar(value=str(s.get("refresh_prompt") or REFRESH_PROMPT))
        self.refresh_start_var = tk.StringVar(value=str(s.get("refresh_window_start") or REFRESH_WINDOW_START))
        self.refresh_end_var = tk.StringVar(value=str(s.get("refresh_window_end") or REFRESH_WINDOW_END))
        self.refresh_status_var = tk.StringVar(value="未启动")
        self.refresh_message_var = tk.StringVar(value=self._refresh_state_message)
        self.refresh_stats_var = tk.StringVar(value="累计唤醒 0 次")
        self.refresh_last_ping_var = tk.StringVar(value="上次唤醒：尚未发送")
        self.refresh_next_var = tk.StringVar(value="")
        self.project_var = tk.StringVar(value=s.get("project_filter") or "全部项目")
        self.search_var = tk.StringVar(value=s.get("search") or "")
        self.mode_hint_var = tk.StringVar(value="")
        self.detail_title_var = tk.StringVar(value="尚未选择聊天")
        self.detail_meta_var = tk.StringVar(value="")
        self.detail_preview_var = tk.StringVar(value="从上方列表选择一个固定聊天；之后每一轮都会发送到同一个聊天。")
        self.connection_text = "● 正在连接 Codex…"
        self.connection_color = "#FCD34D"
        self._clock_text = f"北京时间 {fmt_bjt(time.time(), '%Y-%m-%d %H:%M:%S')}"
        self._update_mode_hint()

    # ------------------------------------------------------------------ build ui
    def _build_ui(self) -> None:
        self.root.grid_rowconfigure(1, weight=1)
        self.root.grid_columnconfigure(0, weight=1)
        self.header = tk.Canvas(self.root, height=86, bg="#101A34", highlightthickness=0)
        self.header.grid(row=0, column=0, sticky="ew")
        self.header.bind("<Configure>", self._draw_header)

        content = tk.Frame(self.root, bg=BG)
        content.grid(row=1, column=0, sticky="nsew", padx=18, pady=(14, 14))
        content.grid_columnconfigure(0, weight=1)
        content.grid_rowconfigure(1, weight=1)

        quota_row = tk.Frame(content, bg=BG)
        quota_row.grid(row=0, column=0, sticky="ew", pady=(0, 12))
        quota_row.grid_columnconfigure(0, weight=1, uniform="quota")
        quota_row.grid_columnconfigure(1, weight=1, uniform="quota")
        self.five_card = QuotaCard(quota_row, "5 小时额度", "#2563EB")
        self.five_card.grid(row=0, column=0, sticky="ew", padx=(0, 7))
        self.weekly_card = QuotaCard(quota_row, "每周额度", "#7C5CFC")
        self.weekly_card.grid(row=0, column=1, sticky="ew", padx=(7, 0))

        main = tk.Frame(content, bg=BG)
        main.grid(row=1, column=0, sticky="nsew")
        main.grid_rowconfigure(0, weight=1)
        main.grid_columnconfigure(0, weight=11, uniform="panes")
        main.grid_columnconfigure(1, weight=10, uniform="panes")
        self._build_left(main)
        self._build_right(main)
        self._build_status(content)

        self._append_log("就绪：正在连接本机 Codex，读取实时额度和聊天列表…", "info")
        self._refresh_buttons()

    def _draw_header(self, _event: Any = None) -> None:
        canvas = self.header
        width = max(100, canvas.winfo_width())
        height = max(80, canvas.winfo_height())
        canvas.delete("all")
        # 横向渐变
        bands = 64
        for i in range(bands):
            x1 = int(width * i / bands)
            x2 = int(width * (i + 1) / bands) + 1
            canvas.create_rectangle(x1, 0, x2, height, fill=_mix("#10192E", "#1D2C58", i / max(1, bands - 1)), outline="")
        # 右侧低对比装饰圆弧
        canvas.create_oval(width - 345, -155, width - 30, 160, fill="#1B2850", outline="")
        canvas.create_oval(width - 250, -110, width + 70, 210, fill="#213263", outline="")
        _round_rect(canvas, 22, 18, 73, 69, 14, fill=ACCENT)
        canvas.create_text(47.5, 43, text="续", fill="#FFFFFF", font=(FONT, 19, "bold"))
        canvas.create_text(90, 17, anchor="nw", text="Codex 续航助手", fill="#FFFFFF", font=(FONT, 19, "bold"))
        canvas.create_text(91, 51, anchor="nw", text="固定会话  ·  自动续做  ·  额度感知调度", fill="#B8C7EB", font=(FONT, 9))
        canvas.create_text(width - 24, 24, anchor="e", text=self._clock_text, fill="#FFFFFF", font=(FONT, 10, "bold"))
        canvas.create_text(
            width - 24, 51, anchor="e", text=self.connection_text, fill=self.connection_color, font=(FONT, 9)
        )

    def _section_header(self, parent: tk.Misc, number: str, title: str) -> tk.Frame:
        row = tk.Frame(parent, bg=CARD)
        badge = tk.Label(row, text=number, bg=ACCENT_PALE, fg=ACCENT_DARK, font=(FONT, 9, "bold"), width=3, pady=2)
        badge.pack(side="left")
        tk.Label(row, text=title, bg=CARD, fg=TEXT, font=(FONT, 12, "bold")).pack(side="left", padx=(8, 0))
        return row

    def _make_entry(self, parent: tk.Misc, textvariable: tk.StringVar, width: int, **kwargs: Any) -> tk.Entry:
        entry = tk.Entry(
            parent,
            textvariable=textvariable,
            width=width,
            font=(FONT, 9),
            bg="#F8FAFC",
            fg=TEXT,
            disabledbackground="#F1F5F9",
            disabledforeground=TEXT_SECONDARY,
            relief="flat",
            highlightthickness=1,
            highlightbackground="#DCE4EF",
            highlightcolor=ACCENT,
            insertbackground=TEXT,
            justify=kwargs.pop("justify", "center"),
            **kwargs,
        )
        return entry

    def _build_left(self, main: tk.Misc) -> None:
        card = tk.Frame(main, bg=CARD, highlightbackground=BORDER, highlightthickness=1)
        card.grid(row=0, column=0, sticky="nsew", padx=(0, 7))
        card.grid_rowconfigure(0, weight=1)
        card.grid_columnconfigure(0, weight=1)
        inner = tk.Frame(card, bg=CARD)
        inner.grid(row=0, column=0, sticky="nsew", padx=15, pady=(12, 12))
        inner.grid_columnconfigure(0, weight=1)
        inner.grid_rowconfigure(2, weight=1)

        head = self._section_header(inner, "1", "选择固定聊天")
        head.grid(row=0, column=0, sticky="ew")
        tk.Label(head, text="仅普通聊天，不含子代理", bg=CARD, fg=TEXT_MUTED, font=(FONT, 8)).pack(side="right")
        self.refresh_btn = FlatButton(head, "刷新数据", self._on_refresh, "mini")
        self.refresh_btn.pack(side="right", padx=(0, 8))

        filters = tk.Frame(inner, bg=CARD)
        filters.grid(row=1, column=0, sticky="ew", pady=(10, 8))
        filters.grid_columnconfigure(4, weight=1)
        tk.Label(filters, text="项目", bg=CARD, fg=TEXT_SECONDARY, font=(FONT, 9)).grid(row=0, column=0, padx=(0, 6))
        self.project_combo = ttk.Combobox(filters, textvariable=self.project_var, state="readonly", width=13, values=["全部项目"])
        self.project_combo.grid(row=0, column=1, padx=(0, 13))
        tk.Label(filters, text="搜索", bg=CARD, fg=TEXT_SECONDARY, font=(FONT, 9)).grid(row=0, column=2, padx=(0, 6))
        self.search_entry = self._make_entry(filters, self.search_var, width=20, justify="left")
        self.search_entry.grid(row=0, column=3, sticky="ew", ipady=4)
        self.project_combo.bind("<<ComboboxSelected>>", self._on_filter_change)
        self.search_var.trace_add("write", self._on_filter_change)

        tree_frame = tk.Frame(inner, bg=CARD)
        tree_frame.grid(row=2, column=0, sticky="nsew")
        tree_frame.grid_rowconfigure(0, weight=1)
        tree_frame.grid_columnconfigure(0, weight=1)
        self.tree = ttk.Treeview(
            tree_frame,
            columns=("project", "title", "updated"),
            show="headings",
            selectmode="browse",
            height=7,
            style="Treeview",
        )
        self.tree.heading("project", text="项目", anchor="w")
        self.tree.heading("title", text="聊天标题", anchor="w")
        self.tree.heading("updated", text="最近更新（北京）", anchor="center")
        self.tree.column("project", width=82, minwidth=65, anchor="w", stretch=False)
        self.tree.column("title", width=340, minwidth=220, anchor="w", stretch=True)
        self.tree.column("updated", width=108, minwidth=98, anchor="center", stretch=False)
        self.tree.grid(row=0, column=0, sticky="nsew")
        self.tree_scroll = ttk.Scrollbar(tree_frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=self.tree_scroll.set)
        self.tree_scroll.grid(row=0, column=1, sticky="ns")
        self.tree.tag_configure("odd", background="#FBFCFE")
        self.tree.tag_configure("even", background=CARD)
        self.tree.bind("<<TreeviewSelect>>", self._on_tree_select)

        detail = tk.Frame(inner, bg="#F8FAFC", highlightbackground="#E6ECF5", highlightthickness=1)
        detail.grid(row=3, column=0, sticky="ew", pady=(8, 0))
        detail.grid_columnconfigure(0, weight=1)
        dtitle = tk.Label(detail, textvariable=self.detail_title_var, bg="#F8FAFC", fg=TEXT, font=(FONT, 11, "bold"), anchor="w", justify="left")
        dtitle.grid(row=0, column=0, sticky="ew", padx=11, pady=(8, 1))
        dmeta = tk.Label(detail, textvariable=self.detail_meta_var, bg="#F8FAFC", fg=TEXT_SECONDARY, font=(FONT, 8), anchor="w", justify="left")
        dmeta.grid(row=1, column=0, sticky="ew", padx=11)
        dprev = tk.Label(detail, textvariable=self.detail_preview_var, bg="#F8FAFC", fg="#475569", font=(FONT, 8), anchor="w", justify="left")
        dprev.grid(row=2, column=0, sticky="ew", padx=11, pady=(4, 8))
        self._detail_widgets = (dtitle, dmeta, dprev)
        detail.bind("<Configure>", self._on_detail_resize)

    def _build_right(self, main: tk.Misc) -> None:
        card = tk.Frame(main, bg=CARD, highlightbackground=BORDER, highlightthickness=1)
        card.grid(row=0, column=1, sticky="nsew", padx=(7, 0))
        card.grid_rowconfigure(0, weight=1)
        card.grid_columnconfigure(0, weight=1)
        inner = tk.Frame(card, bg=CARD)
        inner.grid(row=0, column=0, sticky="nsew", padx=16, pady=(10, 10))
        inner.grid_columnconfigure(0, weight=1)
        self._right_inner = inner

        self._section_header(inner, "2", "运行设置").grid(row=0, column=0, sticky="ew")

        mode_row = tk.Frame(inner, bg=CARD)
        mode_row.grid(row=1, column=0, sticky="ew", pady=(7, 3))
        tk.Label(mode_row, text="续做方式", bg=CARD, fg=TEXT_SECONDARY, font=(FONT, 9)).pack(side="left")
        self.radio_fixed = tk.Radiobutton(
            mode_row, text="固定回复", variable=self.mode_var, value="fixed", command=self._on_mode_changed,
            bg=CARD, activebackground=CARD, fg=TEXT, selectcolor=CARD, font=(FONT, 9), highlightthickness=0, bd=0,
            padx=0, pady=0, cursor="hand2",
        )
        self.radio_fixed.pack(side="left", padx=(12, 0))
        self.radio_goal = tk.Radiobutton(
            mode_row, text="续做目标", variable=self.mode_var, value="goal", command=self._on_mode_changed,
            bg=CARD, activebackground=CARD, fg=TEXT, selectcolor=CARD, font=(FONT, 9), highlightthickness=0, bd=0,
            padx=0, pady=0, cursor="hand2",
        )
        self.radio_goal.pack(side="left", padx=(15, 0))
        tk.Label(mode_row, textvariable=self.mode_hint_var, bg=CARD, fg=TEXT_MUTED, font=(FONT, 8)).pack(side="left", padx=(12, 0))

        self.prompt_text = tk.Text(
            inner,
            height=3,
            wrap="word",
            font=(FONT, 9),
            bg="#F8FAFC",
            fg=TEXT,
            relief="flat",
            highlightthickness=1,
            highlightbackground="#DCE4EF",
            highlightcolor=ACCENT,
            insertbackground=TEXT,
            padx=10,
            pady=7,
            spacing1=2,
            spacing3=2,
            undo=True,
        )
        self.prompt_text.grid(row=2, column=0, sticky="ew")
        self.prompt_text.insert("1.0", self._prompts.get(self._editor_mode, GOAL_PROMPT if self._editor_mode == "goal" else FIXED_PROMPT))

        timing = tk.Frame(inner, bg=CARD)
        timing.grid(row=3, column=0, sticky="ew", pady=(7, 3))
        tk.Label(timing, text="每轮间隔", bg=CARD, fg=TEXT_SECONDARY, font=(FONT, 9)).pack(side="left")
        self.interval_spin = ttk.Spinbox(timing, from_=0, to=3600, increment=1, width=5, textvariable=self.interval_var, font=(FONT, 9))
        self.interval_spin.pack(side="left", padx=(8, 4))
        tk.Label(timing, text="秒", bg=CARD, fg=TEXT_SECONDARY, font=(FONT, 9)).pack(side="left")
        tk.Label(timing, text="（上一轮完成后再等待这么久发送下一条）", bg=CARD, fg=TEXT_MUTED, font=(FONT, 8)).pack(side="left", padx=(7, 0))

        self.auto_check = tk.Checkbutton(
            inner, text="无人值守：将本聊天审批策略设为 never（持久生效，不放宽沙盒）", variable=self.auto_var,
            bg=CARD, activebackground=CARD, fg=TEXT, selectcolor=CARD, font=(FONT, 9), highlightthickness=0, bd=0,
            anchor="w", padx=0, pady=1, cursor="hand2",
        )
        self.auto_check.grid(row=4, column=0, sticky="ew")
        tk.Label(
            inner,
            text="默认关闭。开启后该审批策略由 Codex 永久保存，本工具无法自动还原；模型、沙盒不变。",
            bg=CARD, fg=TEXT_MUTED, font=(FONT, 8), anchor="w",
        ).grid(row=5, column=0, sticky="ew", padx=(23, 0))

        tk.Frame(inner, bg="#E9EEF5", height=1).grid(row=6, column=0, sticky="ew", pady=(6, 5))

        sec = tk.Frame(inner, bg=CARD)
        sec.grid(row=7, column=0, sticky="ew")
        tk.Label(sec, text="结束条件", bg=CARD, fg=TEXT, font=(FONT, 10, "bold")).pack(side="left")
        tk.Label(sec, text="任一满足即停止 · 固定时间以北京时间为准（UTC+8）", bg=CARD, fg=TEXT_MUTED, font=(FONT, 8)).pack(side="left", padx=(8, 0))

        fixed_row = tk.Frame(inner, bg=CARD)
        fixed_row.grid(row=8, column=0, sticky="ew", pady=(6, 2))
        self.stop_check = tk.Checkbutton(
            fixed_row, text="北京时间到期", variable=self.stop_time_var,
            bg=CARD, activebackground=CARD, fg=TEXT, selectcolor=CARD, font=(FONT, 9), highlightthickness=0, bd=0,
            padx=0, pady=0, cursor="hand2",
        )
        self.stop_check.pack(side="left")
        self.stop_date_entry = self._make_entry(fixed_row, self.stop_date_var, 11)
        self.stop_date_entry.pack(side="left", padx=(2, 5), ipady=3)
        self.stop_time_entry = self._make_entry(fixed_row, self.stop_time_text_var, 6)
        self.stop_time_entry.pack(side="left", padx=(0, 7), ipady=3)
        self.quick_buttons: list[FlatButton] = []
        for label, seconds in (("+1时", 3600), ("+6时", 6 * 3600), ("+1天", 24 * 3600)):
            button = FlatButton(fixed_row, label, lambda s=seconds: self._quick_stop(s), "mini")
            button.pack(side="left", padx=(0, 4))
            self.quick_buttons.append(button)

        weekly_row = tk.Frame(inner, bg=CARD)
        weekly_row.grid(row=9, column=0, sticky="ew")
        self.weekly_check = tk.Checkbutton(
            weekly_row, text="周额度重置时结束续航", variable=self.weekly_stop_var,
            bg=CARD, activebackground=CARD, fg=TEXT, selectcolor=CARD, font=(FONT, 9), highlightthickness=0, bd=0,
            anchor="w", padx=0, pady=2, cursor="hand2",
        )
        self.weekly_check.pack(side="left")
        self.weekly_only_btn = FlatButton(weekly_row, "仅按周重置结束", self._weekly_only, "mini")
        self.weekly_only_btn.pack(side="left", padx=(12, 0))
        self.weekly_hint = tk.Label(
            inner,
            text="5 小时额度用完会等待。选“仅按周重置结束”会取消固定截止。"
            "需要交接时，在小窗选择“周重置后接手”。",
            bg=CARD, fg=TEXT_MUTED, font=(FONT, 8), anchor="w", justify="left", wraplength=560,
        )
        self.weekly_hint.grid(row=10, column=0, sticky="ew", padx=(23, 0), pady=(0, 6))

        buttons = tk.Frame(inner, bg=CARD)
        buttons.grid(row=11, column=0, sticky="ew", pady=(5, 0))
        self.start_btn = FlatButton(buttons, "开始自动继续", self._on_start, "primary")
        self.start_btn.pack(side="left", fill="x", expand=True)
        self.pause_btn = FlatButton(buttons, "暂停", self._on_pause_resume, "soft")
        self.pause_btn.pack(side="left", padx=(8, 0))
        self.stop_btn = FlatButton(buttons, "停止", self._on_stop, "danger")
        self.stop_btn.pack(side="left", padx=(8, 0))
        inner.bind("<Configure>", self._on_right_resize)

    def _build_status(self, content: tk.Misc) -> None:
        card = tk.Frame(content, bg=CARD, highlightbackground=BORDER, highlightthickness=1)
        card.grid(row=2, column=0, sticky="ew", pady=(12, 0))
        card.grid_columnconfigure(0, weight=1)
        inner = tk.Frame(card, bg=CARD)
        inner.pack(fill="x", padx=14, pady=(9, 10))
        top = tk.Frame(inner, bg=CARD)
        top.pack(fill="x")
        self.status_dot = tk.Label(top, text="●", bg=CARD, fg="#94A3B8", font=(FONT, 11))
        self.status_dot.pack(side="left")
        self.state_label = tk.Label(top, text="就绪", bg=CARD, fg=TEXT, font=(FONT, 10, "bold"))
        self.state_label.pack(side="left", padx=(2, 0))
        self.log_dir_btn = FlatButton(top, "打开日志目录", self._open_log_dir, "mini")
        self.log_dir_btn.pack(side="right")
        self.stats_label = tk.Label(top, text="已完成 0 轮", bg=CARD, fg=TEXT_SECONDARY, font=(FONT, 9))
        self.stats_label.pack(side="right", padx=(0, 12))
        self.state_msg_label = tk.Label(top, text="", bg=CARD, fg=TEXT_SECONDARY, font=(FONT, 9), anchor="w")
        self.state_msg_label.pack(side="left", padx=(8, 0), fill="x", expand=True)

        info = tk.Frame(inner, bg=CARD)
        info.pack(fill="x", pady=(3, 7))
        self.power_check = tk.Checkbutton(
            info,
            textvariable=self.power_status_var,
            variable=self.prevent_shutdown_var,
            command=self._on_power_toggle,
            bg=CARD,
            activebackground=CARD,
            fg=TEXT_SECONDARY,
            activeforeground=SUCCESS,
            selectcolor=CARD,
            font=(FONT, 8),
            highlightthickness=0,
            bd=0,
            padx=0,
            pady=0,
            cursor="hand2",
        )
        self.power_check.pack(side="left", padx=(0, 14))
        self.refresh_open_btn = FlatButton(info, "5 小时刷新小窗", self._open_refresh_window, "mini")
        self.refresh_open_btn.pack(side="left", padx=(0, 14))
        self.detail_status_label = tk.Label(info, text="", bg=CARD, fg=TEXT_SECONDARY, font=(FONT, 9), anchor="w")
        self.detail_status_label.pack(side="left")
        self.countdown_label = tk.Label(info, text="", bg=CARD, fg=ACCENT_DARK, font=(FONT, 9, "bold"))
        self.countdown_label.pack(side="right")

        console_frame = tk.Frame(inner, bg=CONSOLE_BG)
        console_frame.pack(fill="x")
        self.log_text = tk.Text(
            console_frame,
            height=6,
            wrap="word",
            bg=CONSOLE_BG,
            fg="#CBD5E1",
            insertbackground="#FFFFFF",
            relief="flat",
            borderwidth=0,
            highlightthickness=0,
            font=(FONT, 9),
            padx=12,
            pady=8,
            state="disabled",
            cursor="arrow",
        )
        self.log_text.pack(side="left", fill="both", expand=True)
        scroll = ttk.Scrollbar(console_frame, orient="vertical", command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.log_text.tag_configure("time", foreground="#64748B")
        self.log_text.tag_configure("info", foreground="#CBD5E1")
        self.log_text.tag_configure("success", foreground="#5EEAD4")
        self.log_text.tag_configure("warning", foreground="#FCD34D")
        self.log_text.tag_configure("error", foreground="#FCA5A5")
        self.log_text.tag_configure("reply", foreground="#93C5FD")

        self._config_widgets: list[tuple[tk.Misc, str]] = [
            (self.project_combo, "readonly"),
            (self.search_entry, "normal"),
            (self.tree, "tree"),
            (self.radio_fixed, "normal"),
            (self.radio_goal, "normal"),
            (self.prompt_text, "normal"),
            (self.interval_spin, "normal"),
            (self.auto_check, "normal"),
            (self.stop_check, "normal"),
            (self.stop_date_entry, "normal"),
            (self.stop_time_entry, "normal"),
            (self.weekly_check, "normal"),
            (self.weekly_only_btn, "button"),
        ]
        self._config_widgets.extend((button, "button") for button in self.quick_buttons)

    def _bind_shortcuts(self) -> None:
        self.root.bind("<Control-Return>", lambda _e: self._on_start())
        self.root.bind("<F5>", lambda _e: self._on_refresh())

    # ------------------------------------------------------------------ geometry helpers
    def _on_detail_resize(self, event: Any) -> None:
        width = max(180, int(event.width) - 24)
        for widget in self._detail_widgets:
            widget.configure(wraplength=width)

    def _on_right_resize(self, event: Any) -> None:
        try:
            self.weekly_hint.configure(wraplength=max(300, int(event.width) - 30))
        except tk.TclError:
            pass

    # ------------------------------------------------------------------ variables/mode
    def _update_mode_hint(self) -> None:
        if self.mode_var.get() == "goal":
            self.mode_hint_var.set("每轮推动它接着聊天目标继续做，不只给计划")
        else:
            self.mode_hint_var.set("每轮原样发送下面这句话")

    def _on_mode_changed(self) -> None:
        new_mode = self.mode_var.get()
        old_mode = self._editor_mode
        if new_mode == old_mode:
            return
        try:
            self._prompts[old_mode] = self.prompt_text.get("1.0", "end-1c")
        except tk.TclError:
            pass
        self._editor_mode = new_mode
        self.prompt_text.delete("1.0", "end")
        self.prompt_text.insert("1.0", self._prompts.get(new_mode, ""))
        self._update_mode_hint()

    def _read_prompt(self) -> str:
        try:
            value = self.prompt_text.get("1.0", "end-1c")
        except tk.TclError:
            value = self._prompts.get(self._editor_mode, "")
        self._prompts[self._editor_mode] = value
        return value.strip()

    def _weekly_only(self) -> None:
        self.stop_time_var.set(0)
        self.weekly_stop_var.set(1)
        self._update_stats()
        self._append_log("已取消固定截止。主任务会在周额度重置时结束，5 小时额度耗尽仅等待。")

    def _quick_stop(self, seconds: int) -> None:
        # 输入框只精确到分钟：向上取整，保证“+1时”永远不会比现在+1小时更早。
        target_ts = math.ceil((time.time() + seconds) / 60.0) * 60.0
        target = from_ts(target_ts)
        self.stop_date_var.set(target.strftime("%Y-%m-%d"))
        self.stop_time_text_var.set(target.strftime("%H:%M"))
        self.stop_time_var.set(1)
        self._update_stats()

    # ------------------------------------------------------------------ log
    def _append_log(self, message: str, level: str = "info") -> None:
        if not hasattr(self, "log_text"):
            return
        text_value = " ".join(str(message).split())
        stamp = fmt_bjt(time.time(), "%H:%M:%S")
        try:
            self.log_text.configure(state="normal")
            line_count = int(self.log_text.index("end-1c").split(".")[0])
            if line_count > 520:
                self.log_text.delete("1.0", "70.0")
            self.log_text.insert("end", stamp + "  ", ("time",))
            self.log_text.insert("end", text_value + "\n", (level if level in ("info", "success", "warning", "error", "reply") else "info",))
            self.log_text.configure(state="disabled")
            self.log_text.see("end")
        except tk.TclError:
            pass

    def _update_stats(self) -> None:
        if not hasattr(self, "stats_label"):
            return
        parts = [f"已完成 {self._completed_turns} 轮"]
        now = time.time()
        stop_ts = self._stop_ts_from_fields(silent=True)
        if self.stop_time_var.get() and stop_ts is not None:
            left = stop_ts - now
            parts.append("距固定结束 " + (fmt_duration(left) if left > 0 else "已到时间"))
        self.stats_label.configure(text="  ·  ".join(parts))
        if self.stop_time_var.get() and stop_ts is not None:
            self.detail_status_label.configure(
                text=f"固定结束：北京时间 {fmt_bjt(stop_ts)}"
            )
        elif self.weekly_stop_var.get():
            self.detail_status_label.configure(text="结束条件：仅周额度重置")
        else:
            self.detail_status_label.configure(text="固定结束未启用")

    def _stop_ts_from_fields(self, silent: bool = False) -> float | None:
        try:
            return parse_bjt_fields(self.stop_date_var.get(), self.stop_time_text_var.get())
        except (ValueError, TypeError):
            if not silent:
                raise
            return None

    def _countdown_text(self, now: float) -> str:
        data = self._state_data
        state = self._state
        if state in ("running", "pausing", "stopping") and data.get("turn_started_at"):
            elapsed = now - float(data["turn_started_at"])
            return f"第 {data.get('turn', '')} 轮已运行 {fmt_duration(elapsed, ceil=False)}"
        if state == "interval" and data.get("next_at"):
            return "下次发送 " + fmt_duration(float(data["next_at"]) - now)
        if state == "waiting_retry" and data.get("next_at"):
            return "下次重试 " + fmt_duration(float(data["next_at"]) - now)
        if state == "waiting_quota":
            reset_at = data.get("reset_at")
            if reset_at and float(reset_at) > now:
                return "距额度刷新 " + fmt_duration(float(reset_at) - now)
            next_at = data.get("next_at")
            if next_at:
                return "下次检查 " + fmt_duration(float(next_at) - now)
        return ""

    # ------------------------------------------------------------------ ticking/UI queue
    def _tick(self) -> None:
        if self._closing:
            return
        try:
            processed = 0
            while processed < 300:
                try:
                    kind, payload = self._ui_queue.get_nowait()
                except queue.Empty:
                    break
                processed += 1
                self._handle_ui_message(kind, payload)
            now = time.time()
            second = int(now)
            if second != self._last_clock_second:
                self._last_clock_second = second
                self._tick_second(now)
        except Exception as exc:
            self._write_ui_error(exc, traceback.format_exc())
        finally:
            if not self._closing:
                self._tick_after = self.root.after(80, self._tick)

    def _tick_second(self, now: float) -> None:
        self._clock_text = f"北京时间 {fmt_bjt(now, '%Y-%m-%d %H:%M:%S')}"
        self._draw_header()
        self.five_card.refresh_time(now)
        self.weekly_card.refresh_time(now)
        self.countdown_label.configure(text=self._countdown_text(now))
        self._update_stats()
        self._update_refresh_countdown(now)

    def _handle_ui_message(self, kind: str, payload: Any) -> None:
        if kind == "connected":
            self._on_connected(payload)
        elif kind == "refreshed":
            self._on_refreshed(payload)
        elif kind == "load_error":
            self._on_load_error(payload)
        elif kind == "engine":
            self._on_engine_event(payload)
        elif kind == "refresh":
            self._on_refresh_event(payload)

    # ------------------------------------------------------------------ connect/load
    def _set_connection(self, text: str, color: str) -> None:
        self.connection_text = text
        self.connection_color = color
        if hasattr(self, "header"):
            self._draw_header()

    def _connect_async(self) -> None:
        if self._closing or self._loading:
            return
        if self.client is not None and self.client.alive:
            self._refresh_async()
            return
        if self.client is not None:
            try:
                self.client.close()
            except Exception:
                pass
            self.client = None
        self._loading = True
        self._set_connection("● 正在连接 Codex…", "#FCD34D")
        self._refresh_buttons()
        threading.Thread(target=self._connect_worker, name="codex-connect", daemon=True).start()

    def _connect_worker(self) -> None:
        client: CodexClient | None = None
        try:
            client = CodexClient()
            client.start()
            quota = client.read_rate_limits()
            raw_threads = client.list_threads()
            own_loaded = client.loaded_thread_ids()
            threads = build_catalog(raw_threads, client.codex_home, own_loaded_ids=own_loaded)
            self._ui_queue.put(("connected", {"client": client, "quota": quota, "threads": threads}))
        except Exception as exc:
            details = ""
            if client is not None:
                details = client.stderr_tail()
                try:
                    client.close()
                except Exception:
                    pass
            self._ui_queue.put(("load_error", {"kind": "connect", "message": str(exc), "details": details}))

    def _refresh_async(self) -> None:
        if self._closing or self._loading or self._state in UI_ACTIVE_STATES:
            return
        if self.client is None or not self.client.alive:
            self._connect_async()
            return
        self._loading = True
        self._refresh_buttons()
        threading.Thread(target=self._refresh_worker, name="codex-refresh", daemon=True).start()

    def _refresh_worker(self) -> None:
        try:
            assert self.client is not None
            quota = self.client.read_rate_limits()
            raw_threads = self.client.list_threads()
            own_loaded = self.client.loaded_thread_ids()
            threads = build_catalog(raw_threads, self.client.codex_home, own_loaded_ids=own_loaded)
            self._ui_queue.put(("refreshed", {"quota": quota, "threads": threads}))
        except Exception as exc:
            self._ui_queue.put(("load_error", {"kind": "refresh", "message": str(exc), "details": ""}))

    def _on_connected(self, payload: dict[str, Any]) -> None:
        if self._closing:
            try:
                payload["client"].close()
            except Exception:
                pass
            return
        self.client = payload["client"]
        self._loading = False
        plan = ""
        quota = payload.get("quota")
        if quota is not None and quota.plan_type:
            plan = f"  ·  {str(quota.plan_type).upper()}"
        self._set_connection("● Codex 已连接" + plan, "#7EE7C7")
        self._set_quota(quota)
        self._apply_catalog(payload.get("threads") or [])
        self._append_log(
            f"已连接 Codex {self.client.server_version or ''}；读取到 {len(self.threads)} 个普通聊天。",
            "success",
        )
        if self._state == "idle":
            self._state_message = "已读取项目和聊天列表；选择固定聊天并设置结束条件后即可开始。"
            self.state_msg_label.configure(text=self._state_message)
        self._refresh_buttons()
        if self._auto_start_requested and not self._closing and self._state == "idle":
            self._auto_start_requested = False
            self.root.after(120, self._auto_start_after_connect)

    def _auto_start_after_connect(self) -> None:
        if self._closing or self._state != "idle" or self.client is None or not self.client.alive:
            return
        self._on_start()

    def _on_refreshed(self, payload: dict[str, Any]) -> None:
        self._loading = False
        self._set_quota(payload.get("quota"))
        self._apply_catalog(payload.get("threads") or [])
        self._append_log("已刷新实时额度与聊天列表。", "info")
        self._refresh_buttons()

    def _on_load_error(self, payload: dict[str, Any]) -> None:
        self._loading = False
        message = str(payload.get("message") or "未知错误")
        kind = payload.get("kind") or "refresh"
        details = str(payload.get("details") or "")
        if kind == "connect":
            self._set_connection("● Codex 未连接 · 点击“刷新数据”重试", "#FCA5A5")
            self._state_message = f"无法连接 Codex：{message} 请确认 Codex 已登录，然后点击“刷新数据”重试。"
            self.state_msg_label.configure(text=self._state_message)
            self._append_log(f"连接 Codex 失败：{message}", "error")
            if details:
                self._append_log("Codex stderr（末尾）：" + " | ".join(details.splitlines()[-2:]), "error")
        else:
            self._append_log(f"刷新失败：{message}", "warning")
            if self.client is not None and not self.client.alive:
                self._set_connection("● Codex 已断开 · 点击“刷新数据”重连", "#FCA5A5")
        self._refresh_buttons()

    def _on_refresh(self) -> None:
        if self._state in UI_ACTIVE_STATES:
            return
        self._refresh_async()

    def _set_quota(self, quota: QuotaSnapshot | None) -> None:
        self._quota_snapshot = quota
        self.five_card.set_snapshot(quota)
        self.weekly_card.set_snapshot(quota)

    # ------------------------------------------------------------------ catalog/list
    def _apply_catalog(self, threads: list[dict[str, Any]], preferred_id: str | None = None) -> None:
        self.threads = threads
        if preferred_id is None:
            preferred_id = (
                self.selected_thread.get("id") if self.selected_thread is not None else self._pending_selected_id
            )
        projects = sorted({str(t.get("project") or "未归类") for t in threads}, key=lambda v: v.casefold())
        values = ["全部项目"] + projects
        current = self.project_var.get()
        if current not in values:
            current = str(self.settings.get("project_filter") or "全部项目")
            if current not in values:
                current = "全部项目"
        self._suppress_filter = True
        self.project_combo.configure(values=values)
        self.project_var.set(current)
        self._suppress_filter = False
        self._pending_selected_id = None
        self._apply_filter(preferred_id=preferred_id)

    def _filtered_threads(self) -> list[dict[str, Any]]:
        project = self.project_var.get()
        query = self.search_var.get().strip().casefold()
        result = []
        for thread in self.threads:
            if project != "全部项目" and thread.get("project") != project:
                continue
            if query:
                haystack = " ".join(
                    str(thread.get(k) or "") for k in ("title", "preview_short", "project", "id", "cwd")
                ).casefold()
                if query not in haystack:
                    continue
            result.append(thread)
        return result

    def _apply_filter(self, preferred_id: str | None = None, _event: Any = None) -> None:
        if self._suppress_filter:
            return
        if self._state in UI_ACTIVE_STATES:
            return
        visible = self._filtered_threads()
        self.tree.delete(*self.tree.get_children())
        by_id: dict[str, dict[str, Any]] = {}
        for index, thread in enumerate(visible):
            iid = str(thread["id"])
            by_id[iid] = thread
            updated = fmt_bjt(float(thread.get("updated_at") or 0), "%m-%d %H:%M")
            self.tree.insert(
                "",
                "end",
                iid=iid,
                values=(thread.get("project") or "未归类", thread.get("title") or "未命名聊天", updated),
                tags=("odd" if index % 2 else "even",),
            )
        if not visible:
            iid = "__empty__"
            by_id[iid] = {"id": "", "title": "没有符合条件的聊天"}
            self.tree.insert("", "end", iid=iid, values=("", "没有符合条件的聊天", ""))
        self._visible_by_iid = by_id
        target_id = preferred_id if preferred_id in by_id and preferred_id != "__empty__" else None
        if target_id is None and visible and not preferred_id:
            target_id = str(visible[0]["id"])
        if target_id:
            self.tree.selection_set(target_id)
            self.tree.focus(target_id)
            self.tree.see(target_id)
            self._select_thread(by_id[target_id])
        else:
            self._select_thread(None)
        self._update_refresh_thread_choices()
        self._update_refresh_ui()
        self._refresh_buttons()

    def _on_filter_change(self, *_args: Any) -> None:
        if self._suppress_filter or self._state in UI_ACTIVE_STATES:
            return
        self._apply_filter()

    def _on_tree_select(self, _event: Any = None) -> None:
        if self._suppress_filter or self._state in UI_ACTIVE_STATES:
            return
        selection = self.tree.selection()
        if not selection:
            return
        iid = str(selection[0])
        thread = getattr(self, "_visible_by_iid", {}).get(iid)
        if thread is None or not thread.get("id"):
            return
        self._select_thread(thread)

    def _select_thread(self, thread: dict[str, Any] | None) -> None:
        self.selected_thread = thread if thread and thread.get("id") else None
        if self.selected_thread is None:
            self.detail_title_var.set("尚未选择聊天")
            self.detail_meta_var.set("")
            self.detail_preview_var.set("从上方列表选择一个固定聊天；之后每一轮都会发送到同一个聊天。")
        else:
            t = self.selected_thread
            self.detail_title_var.set(str(t.get("title") or "未命名聊天"))
            self.detail_meta_var.set(
                f"项目 {t.get('project') or '未归类'}  ·  {t.get('cwd') or ''}\n聊天 ID  {t.get('id')}"
            )
            preview = str(t.get("preview_short") or "").strip()
            body = ("首条消息摘录：" + preview) if preview else "这个聊天没有可显示的首条消息摘录。"
            if t.get("locked"):
                body = (
                    "被 Codex 桌面版占用：请完全退出 Codex（左上“文件”→“退出 ChatGPT”），"
                    "再点“刷新数据”后开始。\n" + body
                )
            self.detail_preview_var.set(body)
        self._refresh_buttons()

    def _selected_thread_locked_external(self) -> bool:
        """实时确认当前选中的聊天是否被别的进程持有 writer 锁。"""
        if self.selected_thread is None or self.client is None or not self.client.alive:
            return False
        thread_id = str(self.selected_thread.get("id") or "")
        try:
            own_loaded = self.client.loaded_thread_ids(timeout=5.0)
        except Exception:
            # 连接本身有问题时交给启动引擎的正常错误处理；不要误报成“被占用”。
            return False
        if thread_id in own_loaded:
            return False
        return is_thread_writer_locked(thread_id, getattr(self.client, "codex_home", None))

    # ------------------------------------------------------------------ controls lock/buttons
    def _set_config_enabled(self, enabled: bool) -> None:
        if self._config_locked == enabled:
            return
        self._config_locked = enabled
        for widget, kind in self._config_widgets:
            try:
                if kind == "button":
                    widget.set_enabled(enabled)
                elif kind == "tree":
                    widget.configure(selectmode="browse" if enabled else "none")
                elif kind == "readonly":
                    widget.configure(state="readonly" if enabled else "disabled")
                else:
                    widget.configure(state="normal" if enabled else "disabled")
                    if isinstance(widget, tk.Text):
                        widget.configure(bg="#F8FAFC" if enabled else "#F1F5F9")
                    elif isinstance(widget, tk.Checkbutton) or isinstance(widget, tk.Radiobutton):
                        widget.configure(cursor="hand2" if enabled else "arrow")
            except tk.TclError:
                pass

    def _refresh_buttons(self) -> None:
        if not hasattr(self, "start_btn"):
            return
        state = self._state
        active = state in UI_ACTIVE_STATES
        connected = self.client is not None and self.client.alive
        can_start = connected and not self._loading and not active and self.selected_thread is not None and not self._arbiter.blocked
        self.start_btn.set_enabled(can_start)
        if state == "paused":
            self.pause_btn.configure(text="继续")
            self.pause_btn.set_enabled(True)
        elif state == "pausing":
            self.pause_btn.configure(text="暂停中…")
            self.pause_btn.set_enabled(False)
        elif state == "resuming":
            self.pause_btn.configure(text="继续中…")
            self.pause_btn.set_enabled(False)
        else:
            self.pause_btn.configure(text="暂停")
            self.pause_btn.set_enabled(state in ("running", "interval", "waiting_quota", "waiting_retry"))
        self.stop_btn.set_enabled(active and state != "stopping")
        self.refresh_btn.set_enabled((not self._loading) and (not active))
        self.refresh_btn.configure(text="刷新中…" if self._loading else "刷新数据")
        self._set_config_enabled(not active)

    # ------------------------------------------------------------------ engine controls
    def _on_start(self) -> None:
        if self._state in UI_ACTIVE_STATES or self._loading:
            return
        if self._arbiter.blocked:
            messagebox.showwarning("轮次结束未确认", self._arbiter.blocked, parent=self.root)
            return
        self._arbiter.reserve_continuation(True)
        try:
            self._start_validated()
        finally:
            self._arbiter.reserve_continuation(False)

    def _start_validated(self) -> None:
        if self._state in UI_ACTIVE_STATES or self._loading:
            return
        if self.client is None or not self.client.alive:
            messagebox.showwarning("尚未连接 Codex", "Codex 还没有连接成功。请先点击“刷新数据”重试。", parent=self.root)
            return
        if self.selected_thread is None:
            messagebox.showwarning("请选择聊天", "请先在上方列表中选择一个固定聊天。", parent=self.root)
            return
        refresh_running = self._refresh_engine is not None and not self._refresh_engine.finished
        if (
            refresh_running
            and self._refresh_active_thread_id
            and str(self.selected_thread.get("id")) == str(self._refresh_active_thread_id)
        ):
            self._append_log("刷新任务正在使用这个聊天；续航任务尚未启动。请改选其他聊天或先停止刷新任务。", "warning")
            messagebox.showwarning(
                "聊天占用冲突",
                "刷新任务正在使用这个固定聊天。\n\n"
                "同一个聊天同一时间只允许一个写入进程，而且两个任务必须相互独立。\n"
                "请先在“5 小时刷新小窗”停止刷新任务，或在主窗口选择另一个聊天后再开始。",
                parent=self.root,
            )
            return
        if self._selected_thread_locked_external():
            title = str(self.selected_thread.get("title") or "这条聊天")
            occupied_message = (
                f"“{title}”目前被 Codex 桌面版打开着，或者正在运行其他任务。\n\n"
                "同一个聊天同一时间只允许一个写入进程，所以自动工具还没有发送任何消息。\n\n"
                "请这样做：\n"
                "1. 完全退出 Codex 桌面版：左上角“文件”→“退出 ChatGPT”（只点窗口右上角关闭可能只是隐藏到后台）。\n"
                "2. 回到本窗口点击“刷新数据”。\n"
                "3. 再点“开始自动继续”。\n\n"
                "也可以改选列表中没有出现占用提示的聊天。"
            )
            self._append_log(f"“{title}”被 Codex 占用，尚未发送消息。请完全退出 Codex 桌面版并刷新数据后重试。", "warning")
            messagebox.showwarning("这条聊天正被 Codex 占用", occupied_message, parent=self.root)
            return
        prompt = self._read_prompt()
        if not prompt:
            messagebox.showwarning("指令不能为空", "请填写每一轮要发送给 Codex 的指令。", parent=self.root)
            self.prompt_text.focus_set()
            return
        try:
            interval = int(str(self.interval_var.get()).strip())
        except ValueError:
            messagebox.showwarning("间隔格式不正确", "每轮间隔必须是 0–3600 之间的整数秒。", parent=self.root)
            return
        if interval < 0 or interval > 3600:
            messagebox.showwarning("间隔超出范围", "每轮间隔必须是 0–3600 之间的整数秒。", parent=self.root)
            return
        stop_enabled = bool(self.stop_time_var.get())
        weekly_enabled = bool(self.weekly_stop_var.get())
        if refresh_running and getattr(self._refresh_engine, "waiting_for_weekly", False) and not weekly_enabled:
            messagebox.showwarning("周交接尚未就绪", "小窗正在等周重置。请启用“周额度重置时结束续航”，"
                                   "或先停止小窗的交接任务。", parent=self.root)
            return
        if not stop_enabled and not weekly_enabled:
            messagebox.showwarning("至少启用一个结束条件", "请启用“北京时间到期”或“周额度重置时结束续航”，否则任务没有自动结束条件。", parent=self.root)
            return
        stop_at: float | None = None
        if stop_enabled:
            try:
                stop_at = self._stop_ts_from_fields(silent=False)
            except (ValueError, TypeError):
                messagebox.showwarning("结束时间格式不正确", "请用北京时间填写日期（YYYY-MM-DD）和时间（HH:MM）。", parent=self.root)
                return
            if stop_at is None or stop_at <= time.time() + 1:
                messagebox.showwarning("结束时间已过", "请设未来时间。如需用到本周结束，点“仅按周重置结束”取消旧截止时间。", parent=self.root)
                return
        if weekly_enabled:
            weekly_window = self._quota_snapshot.weekly if self._quota_snapshot is not None else None
            if weekly_window is None:
                messagebox.showwarning("缺少周额度", "当前没有读到周额度，因此无法启用“周额度重置时结束续航”。请先刷新数据，或取消勾选该结束条件。", parent=self.root)
                return
        thread = self.selected_thread
        config = RunConfig(
            thread_id=str(thread["id"]),
            thread_title=str(thread.get("title") or ""),
            cwd=str(thread.get("cwd") or ""),
            prompt=prompt,
            interval_seconds=interval,
            stop_at=stop_at,
            stop_on_weekly_full=weekly_enabled,
            autonomous_no_approval=bool(self.auto_var.get()),
            mode=self._editor_mode,
        )
        self._save_settings()
        self._open_run_log()
        self._completed_turns = 0
        self._last_state_key = None
        self._last_logged_state_key = None
        self._append_log("──────── 开始新的自动继续任务 ────────", "info")
        engine = ContinueEngine(
            self.client,
            config,
            lambda event: self._ui_queue.put(("engine", event)),
            arbiter=self._arbiter,
        )
        self.engine = engine
        self._set_ui_state(
            "starting",
            "正在启动自动继续…",
            {"type": "state", "state": "starting", "message": "正在启动自动继续…"},
            log=False,
            from_engine=False,
        )
        try:
            engine.start()
        except Exception as exc:
            self._set_ui_state(
                "error", f"无法启动自动任务：{exc}", {"reason_code": "start_failed"}, from_engine=False
            )
            messagebox.showerror("无法启动", f"启动自动任务失败：{exc}", parent=self.root)

    def _on_pause_resume(self) -> None:
        if self.engine is None:
            return
        if self._state == "paused":
            self.engine.resume()
            self._set_ui_state(
                "resuming",
                "已请求继续，正在等待引擎恢复；此时仍可点击“停止”。",
                {"type": "state", "state": "resuming", "message": "正在继续"},
                log=False,
                from_engine=False,
            )
        elif self._state in ("running", "interval", "waiting_quota", "waiting_retry"):
            self.engine.request_pause()
            self.pause_btn.set_enabled(False)
            self.pause_btn.configure(text="暂停中…")

    def _on_stop(self) -> None:
        if self.engine is None or self._state not in UI_ACTIVE_STATES:
            return
        self.engine.request_stop()
        self.pause_btn.set_enabled(False)
        self.stop_btn.set_enabled(False)
        self._append_log("已请求停止；如当前有轮次在执行，会立即请求中断。", "warning")

    # ------------------------------------------------------------------ refresh window
    def _open_refresh_window(self) -> None:
        win = self._refresh_window
        if win is not None and win.winfo_exists():
            win.deiconify()
            win.lift()
            return
        win = tk.Toplevel(self.root)
        self._refresh_window = win
        win.title("5 小时额度刷新 · " + APP_NAME)
        win.configure(bg=BG)
        try:
            icon_path = Path(__file__).resolve().parent.parent / "assets" / "codex_continue.ico"
            if icon_path.exists() and os.name == "nt":
                win.iconbitmap(str(icon_path))
        except tk.TclError:
            pass
        geometry = str(self.settings.get("refresh_geometry") or "")
        if geometry:
            win.geometry(geometry)
        else:
            try:
                self.root.update_idletasks()
                x = self.root.winfo_x() + max(0, (self.root.winfo_width() - 720) // 2)
                y = self.root.winfo_y() + 70
                x = max(0, min(x, self.root.winfo_screenwidth() - 740))
                y = max(0, min(y, self.root.winfo_screenheight() - 700))
                win.geometry(f"720x680+{x}+{y}")
            except tk.TclError:
                win.geometry("720x680")
        win.minsize(680, 620)
        win.protocol("WM_DELETE_WINDOW", self._hide_refresh_window)

        header = tk.Frame(win, bg="#101A34", height=72)
        header.pack(fill="x")
        header.pack_propagate(False)
        left = tk.Frame(header, bg="#101A34")
        left.pack(side="left", padx=18, pady=11)
        tk.Label(left, text="5 小时额度刷新", bg="#101A34", fg="#FFFFFF", font=(FONT, 15, "bold")).pack(anchor="w")
        tk.Label(
            left,
            text="只在设定时段发送  ·  主任务始终优先",
            bg="#101A34",
            fg="#B8C7EB",
            font=(FONT, 8),
        ).pack(anchor="w")
        right = tk.Frame(header, bg="#101A34")
        right.pack(side="right", padx=18)
        self.refresh_header_dot = tk.Label(right, text="●", bg="#101A34", fg="#94A3B8", font=(FONT, 11))
        self.refresh_header_dot.pack(side="left")
        self.refresh_header_state = tk.Label(
            right,
            textvariable=self.refresh_status_var,
            bg="#101A34",
            fg="#FFFFFF",
            font=(FONT, 9, "bold"),
        )
        self.refresh_header_state.pack(side="left", padx=(3, 0))

        body = tk.Frame(win, bg=BG)
        body.pack(fill="both", expand=True, padx=14, pady=12)

        status_card = tk.Frame(body, bg=CARD, highlightbackground=BORDER, highlightthickness=1)
        status_card.pack(fill="x")
        status_top = tk.Frame(status_card, bg=CARD)
        status_top.pack(fill="x", padx=14, pady=(10, 2))
        self.refresh_status_dot = tk.Label(status_top, text="●", bg=CARD, fg="#94A3B8", font=(FONT, 11))
        self.refresh_status_dot.pack(side="left")
        self.refresh_status_label = tk.Label(
            status_top, textvariable=self.refresh_status_var, bg=CARD, fg=TEXT, font=(FONT, 10, "bold")
        )
        self.refresh_status_label.pack(side="left", padx=(3, 0))
        self.refresh_stats_label = tk.Label(
            status_top, textvariable=self.refresh_stats_var, bg=CARD, fg=TEXT_SECONDARY, font=(FONT, 8)
        )
        self.refresh_stats_label.pack(side="right")
        self.refresh_message_label = tk.Label(
            status_card,
            textvariable=self.refresh_message_var,
            bg=CARD,
            fg=TEXT_SECONDARY,
            font=(FONT, 9),
            anchor="w",
            justify="left",
            wraplength=660,
        )
        self.refresh_message_label.pack(fill="x", padx=14, pady=(1, 2))
        self.refresh_last_ping_label = tk.Label(
            status_card,
            textvariable=self.refresh_last_ping_var,
            bg=CARD,
            fg=TEXT_SECONDARY,
            font=(FONT, 8),
            anchor="w",
        )
        self.refresh_last_ping_label.pack(fill="x", padx=14)
        self.refresh_next_label = tk.Label(
            status_card,
            textvariable=self.refresh_next_var,
            bg=CARD,
            fg=ACCENT_DARK,
            font=(FONT, 8, "bold"),
            anchor="w",
        )
        self.refresh_next_label.pack(fill="x", padx=14, pady=(0, 9))

        settings_card = tk.Frame(body, bg=CARD, highlightbackground=BORDER, highlightthickness=1)
        settings_card.pack(fill="x", pady=(10, 0))
        settings_inner = tk.Frame(settings_card, bg=CARD)
        settings_inner.pack(fill="x", padx=14, pady=10)
        tk.Label(settings_inner, text="刷新设置", bg=CARD, fg=TEXT, font=(FONT, 10, "bold")).pack(anchor="w")

        chat_row = tk.Frame(settings_inner, bg=CARD)
        chat_row.pack(fill="x", pady=(7, 1))
        tk.Label(chat_row, text="刷新聊天", bg=CARD, fg=TEXT_SECONDARY, font=(FONT, 9), width=10, anchor="w").pack(side="left")
        self.refresh_thread_combo = ttk.Combobox(
            chat_row, textvariable=self.refresh_thread_var, state="readonly", width=56
        )
        self.refresh_thread_combo.pack(side="left", fill="x", expand=True)
        self.refresh_thread_combo.bind("<<ComboboxSelected>>", self._on_refresh_thread_selected)
        tk.Label(
            settings_inner,
            text="请手动选择无待办事项的专用聊天。唤醒是普通消息，可能消耗周额度。",
            bg=CARD,
            fg=TEXT_MUTED,
            font=(FONT, 8),
            anchor="w",
        ).pack(fill="x", padx=(76, 0), pady=(0, 4))

        prompt_row = tk.Frame(settings_inner, bg=CARD)
        prompt_row.pack(fill="x", pady=(3, 1))
        tk.Label(prompt_row, text="唤醒词", bg=CARD, fg=TEXT_SECONDARY, font=(FONT, 9), width=10, anchor="w").pack(side="left")
        self.refresh_prompt_entry = self._make_entry(prompt_row, self.refresh_prompt_var, width=24, justify="left")
        self.refresh_prompt_entry.pack(side="left", ipady=4)
        tk.Label(
            prompt_row,
            text="默认“叮咚鸡”；会作为一条普通消息发送到刷新聊天",
            bg=CARD,
            fg=TEXT_MUTED,
            font=(FONT, 8),
        ).pack(side="left", padx=(8, 0))

        time_row = tk.Frame(settings_inner, bg=CARD)
        time_row.pack(fill="x", pady=(6, 1))
        tk.Label(time_row, text="每日刷新时段", bg=CARD, fg=TEXT_SECONDARY, font=(FONT, 9), width=10, anchor="w").pack(side="left")
        self.refresh_start_entry = self._make_entry(time_row, self.refresh_start_var, width=6)
        self.refresh_start_entry.pack(side="left", ipady=4)
        tk.Label(time_row, text="至", bg=CARD, fg=TEXT_SECONDARY, font=(FONT, 9)).pack(side="left", padx=6)
        self.refresh_end_entry = self._make_entry(time_row, self.refresh_end_var, width=6)
        self.refresh_end_entry.pack(side="left", ipady=4)
        tk.Label(time_row, text="（北京时间）", bg=CARD, fg=TEXT_SECONDARY, font=(FONT, 9)).pack(side="left", padx=(6, 0))
        tk.Label(
            settings_inner,
            text="未开始计时就唤醒一次。若已在计时，等到重置后复查。重置时间达到或晚于时段终点，就跳过本次。支持跨午夜。",
            bg=CARD,
            fg=TEXT_MUTED,
            font=(FONT, 8),
            anchor="w",
            justify="left",
            wraplength=660,
        ).pack(fill="x", padx=(76, 0), pady=(0, 4))
        tk.Label(
            settings_inner,
            text="每日唤醒按上方时段工作。周重置后接手会先等主任务因换周结束，再按同一时段每日唤醒。"
            "主任务运行、暂停或等待时，小窗都让位。",
            bg=CARD,
            fg=ACCENT_DARK,
            font=(FONT, 8),
            anchor="w",
            justify="left",
            wraplength=660,
        ).pack(fill="x", padx=(76, 0), pady=(0, 7))

        buttons = tk.Frame(settings_inner, bg=CARD)
        buttons.pack(fill="x", pady=(2, 0))
        self.refresh_start_btn = FlatButton(buttons, "每日唤醒", self._on_refresh_start, "primary")
        self.refresh_start_btn.pack(side="left")
        self.refresh_handoff_btn = FlatButton(buttons, "周重置后接手",
                                             lambda: self._on_refresh_start(after_weekly=True), "soft")
        self.refresh_handoff_btn.pack(side="left", padx=(8, 0))
        self.refresh_stop_btn = FlatButton(buttons, "停止刷新任务", self._on_refresh_stop, "danger")
        self.refresh_stop_btn.pack(side="left", padx=(8, 0))
        self.refresh_hide_btn = FlatButton(buttons, "隐藏并继续", self._hide_refresh_window, "soft")
        self.refresh_hide_btn.pack(side="right")

        log_title = tk.Label(body, text="刷新日志（只读）", bg=BG, fg=TEXT_SECONDARY, font=(FONT, 9, "bold"), anchor="w")
        log_title.pack(fill="x", pady=(10, 4))
        console_frame = tk.Frame(body, bg=CONSOLE_BG)
        console_frame.pack(fill="both", expand=True)
        self.refresh_log_text = tk.Text(
            console_frame,
            height=8,
            wrap="word",
            bg=CONSOLE_BG,
            fg="#CBD5E1",
            insertbackground="#FFFFFF",
            relief="flat",
            borderwidth=0,
            highlightthickness=0,
            font=(FONT, 9),
            padx=10,
            pady=8,
            state="disabled",
            cursor="arrow",
        )
        self.refresh_log_text.pack(side="left", fill="both", expand=True)
        refresh_scroll = ttk.Scrollbar(console_frame, orient="vertical", command=self.refresh_log_text.yview)
        self.refresh_log_text.configure(yscrollcommand=refresh_scroll.set)
        refresh_scroll.pack(side="right", fill="y")
        self.refresh_log_text.tag_configure("time", foreground="#64748B")
        self.refresh_log_text.tag_configure("info", foreground="#CBD5E1")
        self.refresh_log_text.tag_configure("success", foreground="#5EEAD4")
        self.refresh_log_text.tag_configure("warning", foreground="#FCD34D")
        self.refresh_log_text.tag_configure("error", foreground="#FCA5A5")
        self.refresh_log_text.tag_configure("reply", foreground="#93C5FD")

        self._refresh_config_widgets: list[tuple[tk.Misc, str]] = [
            (self.refresh_thread_combo, "readonly"),
            (self.refresh_prompt_entry, "normal"),
            (self.refresh_start_entry, "normal"),
            (self.refresh_end_entry, "normal"),
        ]
        self._refresh_config_locked = None
        self._update_refresh_thread_choices()
        self._set_refresh_config_enabled(True)
        self._update_refresh_ui()
        self._update_refresh_countdown(time.time())

    def _hide_refresh_window(self) -> None:
        win = self._refresh_window
        if win is not None:
            try:
                if win.winfo_exists():
                    self.settings["refresh_geometry"] = win.geometry()
                    win.withdraw()
            except tk.TclError:
                pass
        self._save_settings()

    def _refresh_thread_label(self, thread: dict[str, Any]) -> str:
        title = str(thread.get("title") or "未命名聊天").strip()
        if len(title) > 34:
            title = title[:33] + "…"
        project = str(thread.get("project") or "未归类")
        thread_id = str(thread.get("id") or "")
        return f"[{project}] {title} · {thread_id[:8]}…{thread_id[-6:]}"

    def _update_refresh_thread_choices(self, preferred_id: str | None = None) -> None:
        self._refresh_threads = list(self.threads)
        labels = [self._refresh_thread_label(thread) for thread in self._refresh_threads]
        desired_id = ""
        if self._refresh_active_thread_id:
            desired_id = str(self._refresh_active_thread_id)
        elif preferred_id:
            desired_id = str(preferred_id)
        elif self._refresh_selected_thread is not None:
            desired_id = str(self._refresh_selected_thread.get("id") or "")
        elif self.settings.get("refresh_thread_confirmed") and self.settings.get("refresh_thread_id"):
            desired_id = str(self.settings.get("refresh_thread_id"))
        index = -1
        for i, thread in enumerate(self._refresh_threads):
            if desired_id and str(thread.get("id")) == desired_id:
                index = i
                break
        if index >= 0:
            self._refresh_selected_thread = self._refresh_threads[index]
            label = labels[index]
        else:
            self._refresh_selected_thread = None
            label = "请重新选择专用聊天（原聊天不在列表中）" if desired_id else "请选择一条专用聊天"
        combo = self.refresh_thread_combo
        if combo is not None:
            try:
                if combo.winfo_exists():
                    combo.configure(values=tuple(labels))
                    self.refresh_thread_var.set(label)
                    if index >= 0:
                        combo.current(index)
            except tk.TclError:
                pass

    def _on_refresh_thread_selected(self, _event: Any = None) -> None:
        combo = self.refresh_thread_combo
        if combo is None:
            return
        try:
            index = int(combo.current())
        except (tk.TclError, ValueError):
            return
        if 0 <= index < len(self._refresh_threads):
            self._refresh_selected_thread = self._refresh_threads[index]
            self._update_refresh_ui()

    def _set_refresh_config_enabled(self, enabled: bool) -> None:
        if self._refresh_config_locked == enabled:
            return
        self._refresh_config_locked = enabled
        for widget, kind in getattr(self, "_refresh_config_widgets", []):
            try:
                if kind == "readonly":
                    widget.configure(state="readonly" if enabled else "disabled")
                else:
                    widget.configure(state="normal" if enabled else "disabled")
            except tk.TclError:
                pass

    def _update_refresh_ui(self) -> None:
        state = self._refresh_state
        color, short = self.REFRESH_STATE_META.get(state, ("#64748B", state))
        running = self._refresh_engine is not None and not self._refresh_engine.finished
        last_ping = self._refresh_last_ping_at
        try:
            self.refresh_status_var.set(short)
            self.refresh_stats_var.set(
                f"已完成消息 {self._refresh_completed} 次" + (" · 运行中" if running else "")
            )
            self.refresh_message_var.set(self._refresh_state_message)
            self.refresh_last_ping_var.set(
                "上次尝试：" + (fmt_bjt(last_ping, "%Y-%m-%d %H:%M:%S") if last_ping > 0 else "尚未发送")
                + self._refresh_reset_hint
            )
        except tk.TclError:
            pass
        for name in ("refresh_header_dot", "refresh_status_dot"):
            widget = getattr(self, name, None)
            if widget is not None:
                try:
                    widget.configure(fg=color)
                except tk.TclError:
                    pass
        if hasattr(self, "refresh_start_btn"):
            try:
                ready = not running and self._refresh_selected_thread is not None and not self._arbiter.blocked
                self.refresh_start_btn.set_enabled(ready)
                self.refresh_handoff_btn.set_enabled(ready)
                self.refresh_stop_btn.set_enabled(running)
            except tk.TclError:
                pass
        self._set_refresh_config_enabled(not running)
        if hasattr(self, "refresh_open_btn"):
            try:
                self.refresh_open_btn.configure(
                    text=f"5 小时刷新小窗 · {short}" if running else "5 小时刷新小窗"
                )
            except tk.TclError:
                pass

    def _update_refresh_countdown(self, now: float) -> None:
        if not hasattr(self, "refresh_next_var"):
            return
        try:
            running = self._refresh_engine is not None and not self._refresh_engine.finished
            if not running:
                self.refresh_next_var.set("")
                return
            data = self._refresh_state_data
            if self._refresh_state == "sending" and data.get("turn_started_at"):
                self.refresh_next_var.set(
                    "唤醒轮次已等待 " + fmt_duration(now - float(data["turn_started_at"]), ceil=False)
                )
                return
            next_at = data.get("next_at")
            if next_at:
                self.refresh_next_var.set("下次检查/唤醒 " + fmt_duration(float(next_at) - now))
            elif self._refresh_state == "waiting_continuation":
                self.refresh_next_var.set("等待续航任务结束或停止后再继续")
            else:
                self.refresh_next_var.set("")
        except (tk.TclError, TypeError, ValueError):
            pass

    def _set_refresh_state_local(self, state: str, message: str, data: dict[str, Any] | None = None) -> None:
        self._refresh_state = state
        self._refresh_state_message = message
        self._refresh_state_data = dict(data or {})
        self._update_refresh_ui()
        self._update_refresh_countdown(time.time())

    def _on_refresh_start(self, *, after_weekly: bool = False) -> None:
        if self._refresh_engine is not None and not self._refresh_engine.finished:
            return
        parent = self._refresh_window if self._refresh_window is not None else self.root
        if self._arbiter.blocked:
            messagebox.showwarning("轮次结束未确认", self._arbiter.blocked, parent=parent)
            return
        if after_weekly and self.engine and not self.engine.finished and not self.weekly_stop_var.get():
            messagebox.showwarning("周重置结束未启用", "请在主窗启用“周额度重置时结束续航”，再开始周交接。", parent=parent)
            return
        thread = self._refresh_selected_thread
        if thread is None or not thread.get("id"):
            messagebox.showwarning("请选择刷新聊天", "请先在“刷新聊天”下拉框中选择一个固定聊天。", parent=parent)
            return
        thread_id = str(thread.get("id"))
        thread_title = str(thread.get("title") or "")
        prompt = self.refresh_prompt_var.get().strip()
        if not prompt:
            messagebox.showwarning("唤醒词不能为空", "请填写唤醒词，例如“叮咚鸡”。", parent=parent)
            if self.refresh_prompt_entry is not None:
                self.refresh_prompt_entry.focus_set()
            return
        if len(prompt) > 2000:
            messagebox.showwarning("唤醒词过长", "唤醒词请控制在 2000 字以内。", parent=parent)
            return
        start_text = normalize_clock_text(self.refresh_start_var.get())
        end_text = normalize_clock_text(self.refresh_end_var.get())
        if start_text is None or end_text is None:
            messagebox.showwarning(
                "刷新时段格式不正确",
                "请使用 24 小时制 HH:MM 填写北京时间，例如 06:00 和 09:00。",
                parent=parent,
            )
            return
        if start_text == end_text:
            messagebox.showwarning("刷新时段无效", "开始时间和结束时间不能相同。", parent=parent)
            return
        continuation_running = self.engine is not None and not self.engine.finished
        if (
            continuation_running
            and self.selected_thread is not None
            and str(self.selected_thread.get("id")) == thread_id
        ):
            messagebox.showwarning(
                "聊天占用冲突",
                "刷新任务不能与正在运行的续航任务使用同一个聊天。\n\n"
                "请选择另一个聊天作为刷新聊天，或先在主窗口停止续航任务。",
                parent=parent,
            )
            return
        locked = bool(thread.get("locked"))
        if not locked and self.client is not None and self.client.alive:
            try:
                locked = bool(is_thread_writer_locked(thread_id, getattr(self.client, "codex_home", None)))
            except Exception:
                locked = False
        if locked:
            messagebox.showwarning(
                "刷新聊天被占用",
                "这个聊天目前被 Codex 桌面版或另一个任务占用着。\n\n"
                "请完全退出 Codex 桌面版后再试；如果这个聊天刚被续航任务使用过，"
                "请换一个聊天，或重启本程序释放旧连接后再试。",
                parent=parent,
            )
            return
        try:
            config = RefreshConfig(
                thread_id=thread_id,
                thread_title=thread_title,
                cwd=str(thread.get("cwd") or ""),
                prompt=prompt,
                window_start=start_text,
                window_end=end_text,
                after_weekly=after_weekly,
            )
        except ValueError as exc:
            messagebox.showwarning("刷新设置不正确", str(exc), parent=parent)
            return
        try:
            checkpoint = self._store.load_ping()
        except (ValueError, OSError, OverflowError) as exc:
            messagebox.showwarning("冷却记录异常", f"无法确认上次唤醒时间，已取消启动。{exc}", parent=parent)
            return
        if checkpoint is not None:
            self._refresh_last_ping_at = checkpoint[0]
        self.refresh_prompt_var.set(prompt)
        self.refresh_start_var.set(start_text)
        self.refresh_end_var.set(end_text)
        self._refresh_active_thread_id = thread_id
        self._refresh_active_thread_title = thread_title
        self._refresh_completed = 0
        self._refresh_last_logged_state = None
        self._save_settings()
        self._open_refresh_log()
        self._refresh_log_line("──────── 开始新的刷新任务 ────────", "info")
        engine = RefreshEngine(
            config,
            lambda event: self._ui_queue.put(("refresh", event)),
            arbiter=self._arbiter,
            last_ping_at=self._refresh_last_ping_at,
            not_before=checkpoint[1] if checkpoint else 0.0,
            save_ping=self._store.save_ping,
        )
        self._refresh_engine = engine
        self._set_refresh_state_local("starting", "正在启动刷新任务…", {"state": "starting"})
        self._append_log(f"[刷新任务] {'周重置后接手' if after_weekly else '每日唤醒'}，"
                         f"每日 {start_text}–{end_text}（北京时间），聊天“{thread_title}”。", "info")
        try:
            engine.start()
        except Exception as exc:
            self._refresh_engine = None
            self._set_refresh_state_local("error", f"无法启动刷新任务：{exc}", {"state": "error"})
            self._refresh_log_line(f"无法启动刷新任务：{exc}", "error")
            self._close_refresh_log()
            self._refresh_active_thread_id = None
            self._update_refresh_ui()
            self._append_log(f"[刷新任务] 无法启动：{exc}", "error")
            messagebox.showerror("无法启动刷新任务", f"启动刷新任务失败：{exc}", parent=parent)

    def _on_refresh_stop(self) -> None:
        engine = self._refresh_engine
        if engine is None or engine.finished:
            return
        engine.request_stop()
        self._refresh_log_line("已请求停止刷新任务；如正在发送唤醒词，会立即请求中断。", "warning")
        self._append_log("[刷新任务] 已请求停止；如正在发送唤醒词，会立即请求中断。", "warning")
        if hasattr(self, "refresh_stop_btn"):
            try:
                self.refresh_stop_btn.set_enabled(False)
            except tk.TclError:
                pass

    def _on_refresh_event(self, event: dict[str, Any]) -> None:
        self._record_refresh_log_event(event)
        kind = event.get("type")
        if kind == "log":
            message = str(event.get("message") or "")
            level = str(event.get("level") or "info")
            self._refresh_log_line(message, level)
            self._append_log("[刷新任务] " + message, level if level in ("info", "success", "warning", "error", "reply") else "info")
        elif kind == "state":
            state = str(event.get("state") or "error")
            message = str(event.get("message") or "")
            self._refresh_state = state
            self._refresh_state_message = message
            self._refresh_state_data = dict(event)
            key = (state, message)
            if key != self._refresh_last_logged_state:
                self._refresh_last_logged_state = key
                level = self.REFRESH_LEVEL_FOR_STATE.get(state, "info")
                self._refresh_log_line(message, level)
                self._append_log("[刷新任务] " + message, level)
            if state in ("stopped", "error"):
                self._refresh_active_thread_id = None
                self._close_refresh_log()
                self._refresh_log_line(
                    "刷新任务日志已保存：" + (str(self._refresh_log_path) if self._refresh_log_path else "（未写入文件）"),
                    "info",
                )
            self._update_refresh_ui()
            self._update_refresh_countdown(time.time())
        elif kind == "last_ping":
            self._refresh_reset_hint = ""
            value = event.get("last_ping_at")
            try:
                self._refresh_last_ping_at = float(value) if value and float(value) > 0 else 0.0
            except (TypeError, ValueError):
                self._refresh_last_ping_at = 0.0
            self._save_settings()
            self._update_refresh_ui()
        elif kind == "ping_ok":
            reset = event.get("confirmed_reset")
            self._refresh_reset_hint = (
                f" · 预计 {fmt_bjt(reset, '%m-%d %H:%M:%S')} 重置" if reset else " · 消息已完成，计时未确认"
            )
            try:
                self._refresh_completed = int(event.get("completed") or self._refresh_completed)
            except (TypeError, ValueError):
                pass
            self._update_refresh_ui()

    def _open_refresh_log(self) -> None:
        self._close_refresh_log()
        try:
            log_dir = self._store.log_dir
            log_dir.mkdir(parents=True, exist_ok=True)
            stamp = fmt_bjt(time.time(), "%Y%m%d-%H%M%S") + "-" + uuid4().hex[:6]
            self._refresh_log_path = log_dir / f"refresh-{stamp}.jsonl"
            self._refresh_log_handle = self._refresh_log_path.open("a", encoding="utf-8", buffering=1)
        except OSError:
            self._refresh_log_handle = None
            self._refresh_log_path = None

    def _close_refresh_log(self) -> None:
        handle = self._refresh_log_handle
        self._refresh_log_handle = None
        if handle is not None:
            try:
                handle.close()
            except OSError:
                pass

    def _record_refresh_log_event(self, event: dict[str, Any]) -> None:
        handle = self._refresh_log_handle
        if handle is None:
            return
        record = dict(event)
        record["time_bjt"] = fmt_bjt(float(event.get("at") or time.time()))
        try:
            handle.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
            handle.flush()
        except (OSError, ValueError):
            pass

    def _refresh_log_line(self, message: str, level: str = "info") -> None:
        widget = getattr(self, "refresh_log_text", None)
        if widget is None:
            return
        text_value = " ".join(str(message).split())
        stamp = fmt_bjt(time.time(), "%H:%M:%S")
        try:
            widget.configure(state="normal")
            line_count = int(widget.index("end-1c").split(".")[0])
            if line_count > 360:
                widget.delete("1.0", "50.0")
            widget.insert("end", stamp + "  ", ("time",))
            tag = level if level in ("info", "success", "warning", "error", "reply") else "info"
            widget.insert("end", text_value + "\n", (tag,))
            widget.configure(state="disabled")
            widget.see("end")
        except tk.TclError:
            pass

    # ------------------------------------------------------------------ engine events
    def _record_log_event(self, event: dict[str, Any]) -> None:
        handle = self._log_handle
        if handle is None:
            return
        record = dict(event)
        if "quota" in record and isinstance(record["quota"], QuotaSnapshot):
            record["quota"] = record["quota"].to_dict()
        record["time_bjt"] = fmt_bjt(float(event.get("at") or time.time()))
        try:
            handle.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
            handle.flush()
        except (OSError, ValueError):
            pass

    def _open_run_log(self) -> None:
        self._close_run_log()
        try:
            log_dir = self._store.log_dir
            log_dir.mkdir(parents=True, exist_ok=True)
            stamp = fmt_bjt(time.time(), "%Y%m%d-%H%M%S") + "-" + uuid4().hex[:6]
            self._log_path = log_dir / f"run-{stamp}.jsonl"
            self._log_handle = self._log_path.open("a", encoding="utf-8", buffering=1)
        except OSError:
            self._log_handle = None
            self._log_path = None

    def _close_run_log(self) -> None:
        handle = self._log_handle
        self._log_handle = None
        if handle is not None:
            try:
                handle.close()
            except OSError:
                pass

    def _on_engine_event(self, event: dict[str, Any]) -> None:
        self._record_log_event(event)
        kind = event.get("type")
        if kind == "quota":
            quota = event.get("quota")
            if isinstance(quota, QuotaSnapshot):
                self._set_quota(quota)
        elif kind == "log":
            self._append_log(str(event.get("message") or ""), str(event.get("level") or "info"))
        elif kind == "turn_completed":
            self._completed_turns = int(event.get("completed") or 0)
            self._update_stats()
        elif kind == "state":
            self._set_ui_state(
                str(event.get("state") or "idle"),
                str(event.get("message") or ""),
                event,
                log=True,
                from_engine=True,
            )

    def _set_ui_state(
        self,
        state: str,
        message: str,
        data: dict[str, Any] | None,
        *,
        log: bool = True,
        from_engine: bool = True,
    ) -> None:
        self._state = state
        self._state_message = message
        self._state_data = dict(data or {})
        color, short = self.STATE_META.get(state, ("#64748B", state))
        self.status_dot.configure(fg=color)
        self.state_label.configure(text=short)
        self.state_msg_label.configure(text=message)
        self._last_state_key = (state, message)
        if state == "starting":
            self._completed_turns = 0
        if log and from_engine and (state, message) != self._last_logged_state_key:
            level = self.LEVEL_FOR_STATE.get(state, "info")
            self._append_log(message, level)
        if from_engine and log:
            self._last_logged_state_key = (state, message)
        if state in TERMINAL_STATES:
            self._close_run_log()
            self._append_log("任务日志已保存：" + (str(self._log_path) if self._log_path else "（未写入文件）"), "info")
            if self.client is not None and not self.client.alive:
                self._set_connection("● Codex 已断开 · 点击“刷新数据”重连", "#FCA5A5")
            if not self._closing:
                try:
                    self.root.bell()
                except tk.TclError:
                    pass
        self._refresh_buttons()
        self._update_stats()
        self._tick_second(time.time())

    # ------------------------------------------------------------------ settings
    def _save_settings(self) -> None:
        try:
            interval = int(str(self.interval_var.get()).strip())
        except ValueError:
            interval = int(self.settings.get("interval_seconds", 3))
        self._read_prompt()
        data = {
            "version": SETTINGS_VERSION,
            "selected_thread_id": self.selected_thread.get("id") if self.selected_thread else self._pending_selected_id,
            "project_filter": self.project_var.get(),
            "search": self.search_var.get(),
            "mode": self.mode_var.get(),
            "prompts": dict(self._prompts),
            "interval_seconds": max(0, min(3600, interval)),
            "stop_time_enabled": bool(self.stop_time_var.get()),
            "stop_date": self.stop_date_var.get().strip(),
            "stop_time": self.stop_time_text_var.get().strip(),
            "weekly_stop_enabled": bool(self.weekly_stop_var.get()),
            "autonomous_no_approval": bool(self.auto_var.get()),
            "prevent_shutdown": bool(self.prevent_shutdown_var.get()),
            "refresh_thread_id": (
                self._refresh_selected_thread.get("id")
                if self._refresh_selected_thread is not None
                else self.settings.get("refresh_thread_id")
            ),
            "refresh_thread_confirmed": self._refresh_selected_thread is not None,
            "refresh_prompt": self.refresh_prompt_var.get().strip() or REFRESH_PROMPT,
            "refresh_window_start": normalize_clock_text(self.refresh_start_var.get()) or REFRESH_WINDOW_START,
            "refresh_window_end": normalize_clock_text(self.refresh_end_var.get()) or REFRESH_WINDOW_END,
            "refresh_last_ping_at": float(self._refresh_last_ping_at or 0.0),
            "refresh_geometry": (
                self._refresh_window.geometry()
                if self._refresh_window is not None and self._refresh_window.winfo_exists()
                else str(self.settings.get("refresh_geometry") or "")
            ),
        }
        self.settings.update(data)
        try:
            self._store.save(self.settings)
        except OSError as exc:
            self._append_log(f"保存设置失败：{exc}", "warning")

    # ------------------------------------------------------------------ misc buttons/errors
    def _init_power_guard(self) -> None:
        """程序打开即启用防自动关机/重启、防空闲睡眠保护。"""
        try:
            self._power_guard = WindowsPowerGuard()
        except Exception as exc:
            self._power_guard = None
            self.prevent_shutdown_var.set(0)
            self.power_status_var.set("防关机/睡眠保护：不可用")
            try:
                self.power_check.configure(fg=DANGER, state="disabled", cursor="arrow")
            except tk.TclError:
                pass
            self._append_log(f"防自动关机/睡眠保护不可用：{exc}", "warning")
            return
        self._apply_power_guard(initial=True)

    def _on_power_toggle(self) -> None:
        self._apply_power_guard(initial=False)
        self._save_settings()

    def _apply_power_guard(self, *, initial: bool) -> None:
        want = bool(self.prevent_shutdown_var.get())
        if self._power_guard is None:
            return
        try:
            if want:
                self._power_guard.enable(POWER_GUARD_REASON)
                self.power_status_var.set("防关机/睡眠保护：已开启")
                self.power_check.configure(fg=SUCCESS, activeforeground=SUCCESS)
                if not initial:
                    self._append_log(
                        "已开启防关机/防睡眠保护：程序打开期间阻止 Windows 自动重启、关机与空闲睡眠。",
                        "success",
                    )
                elif hasattr(self, "log_text"):
                    self._append_log(
                        "防关机/防睡眠保护已开启：程序打开期间阻止 Windows 自动重新启动、关机和空闲睡眠；"
                        "关闭此保护或退出程序后释放。",
                        "info",
                    )
            else:
                self._power_guard.disable()
                self.power_status_var.set("防关机/睡眠保护：已关闭")
                self.power_check.configure(fg=WARNING, activeforeground=WARNING)
                if not initial:
                    self._append_log(
                        "已关闭防关机/防睡眠保护：Windows 现在可以在更新后自动重启或按电源计划睡眠。",
                        "warning",
                    )
        except Exception as exc:
            # 不把失败的开关显示成已生效；用户仍可从日志看到原因。
            self.prevent_shutdown_var.set(0)
            try:
                self._power_guard.disable()
            except Exception:
                pass
            self.power_status_var.set("防关机/睡眠保护：启用失败")
            self.power_check.configure(fg=DANGER, activeforeground=DANGER)
            self._append_log(f"防关机/防睡眠保护启用失败：{exc}", "error")
            if not initial:
                messagebox.showwarning(
                    "防关机保护未启用",
                    f"Windows 没有接受防关机/防睡眠设置：\n{exc}\n\n任务仍可运行，但自动更新重启或睡眠可能打断它。",
                    parent=self.root,
                )

    def _shutdown_power_guard(self) -> None:
        guard = self._power_guard
        self._power_guard = None
        if guard is not None:
            try:
                guard.close()
            except Exception:
                pass

    # ------------------------------------------------------------------ misc buttons/errors
    def _open_log_dir(self) -> None:
        try:
            log_dir = self._store.log_dir
            log_dir.mkdir(parents=True, exist_ok=True)
            os.startfile(str(log_dir))  # type: ignore[attr-defined]
        except Exception as exc:
            messagebox.showinfo("日志目录", f"无法打开日志目录：{exc}\n\n目录：{self._store.log_dir}", parent=self.root)

    def _write_ui_error(self, exc: BaseException, detail: str) -> None:
        try:
            self._store.directory.mkdir(parents=True, exist_ok=True)
            with (self._store.directory / "ui-errors.log").open("a", encoding="utf-8") as handle:
                handle.write(f"[{fmt_bjt(time.time())}] {type(exc).__name__}: {exc}\n{detail}\n")
        except OSError:
            pass

    def _tk_exception(self, exc_type: Any, exc_value: Any, tb: Any) -> None:
        detail = "".join(traceback.format_exception(exc_type, exc_value, tb))
        self._write_ui_error(exc_value, detail)
        try:
            messagebox.showerror(APP_NAME, f"界面发生错误：{exc_value}\n详情已记录到 ui-errors.log", parent=self.root)
        except tk.TclError:
            pass

    # ------------------------------------------------------------------ close/shutdown
    def _on_close(self) -> None:
        if self._closing:
            return
        active = self.engine is not None and not self.engine.finished
        refresh_active = self._refresh_engine is not None and not self._refresh_engine.finished
        if active or refresh_active:
            if active and refresh_active:
                detail = "自动继续任务和刷新任务仍在进行（或已暂停）。\n\n退出会停止两个任务，并中断正在执行的轮次。"
            elif active:
                detail = "自动继续任务仍在进行（或已暂停）。\n\n退出会停止发送并中断正在执行的这一轮。"
            else:
                detail = "刷新任务仍在运行（或正在发送唤醒词）。\n\n退出会停止刷新任务，并中断正在执行的唤醒轮次。"
            if not messagebox.askyesno(
                "退出 Codex 续航助手",
                detail + "\n\n确定退出吗？",
                parent=self.root,
            ):
                return
        if refresh_active and self._refresh_engine is not None:
            self._refresh_engine.request_stop()
        if active and self.engine is not None:
            self.engine.request_stop()
        self._save_settings()
        self._closing = True
        if self._refresh_window is not None:
            try:
                self._refresh_window.withdraw()
            except tk.TclError:
                pass
        self.root.withdraw()
        self.root.after(20, self._finish_close, time.monotonic() + CLOSE_GRACE_SECONDS)

    def _finish_close(self, deadline: float) -> None:
        # 关闭时先给引擎宽限，让它发出 turn/interrupt 并收到 Codex 的结束确认；
        # 只有真正到宽限截止仍没结束时才强制断开 app-server。
        main_unfinished = self.engine is not None and not self.engine.finished
        refresh_unfinished = self._refresh_engine is not None and not self._refresh_engine.finished
        if main_unfinished or refresh_unfinished:
            if self.engine is not None and not self.engine.finished:
                self.engine.join(0.01)
            if self._refresh_engine is not None and not self._refresh_engine.finished:
                self._refresh_engine.join(0.01)
            main_unfinished = self.engine is not None and not self.engine.finished
            refresh_unfinished = self._refresh_engine is not None and not self._refresh_engine.finished
            if (main_unfinished or refresh_unfinished) and time.monotonic() < deadline:
                self.root.after(20, self._finish_close, deadline)
                return
            if main_unfinished:
                if self.client is not None:
                    try:
                        self.client.close()
                    except Exception:
                        pass
                self.engine.join(0.3)
            if refresh_unfinished and self._refresh_engine is not None:
                self._refresh_engine.force_close()
                self._refresh_engine.join(0.5)
        self._drain_engine_log_on_close()
        if self.client is not None:
            try:
                self.client.close()
            except Exception:
                pass
            self.client = None
        self._close_run_log()
        self._close_refresh_log()
        self._shutdown_power_guard()
        try:
            self.root.destroy()
        except tk.TclError:
            pass

    def _drain_engine_log_on_close(self) -> None:
        """窗口隐藏后把已入队的终态事件写入日志文件，避免丢失最后状态。"""
        while True:
            try:
                kind, payload = self._ui_queue.get_nowait()
            except queue.Empty:
                break
            if kind == "engine" and isinstance(payload, dict):
                if payload.get("type") == "quota" and isinstance(payload.get("quota"), QuotaSnapshot):
                    payload = dict(payload)
                    payload["quota"] = payload["quota"].to_dict()
                self._record_log_event(payload)
            elif kind == "refresh" and isinstance(payload, dict):
                self._record_refresh_log_event(payload)


def _enable_dpi_awareness() -> None:
    if os.name != "nt":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def _acquire_single_instance() -> tuple[Any, bool]:
    """返回 (句柄, 是否获得锁)。Windows 命名互斥体，其他平台不限制。"""
    if os.name != "nt":
        return None, True
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    handle = kernel32.CreateMutexW(None, False, "Local\\CodexContinueAssistant-1.0")
    already_exists = ctypes.get_last_error() == 183
    return handle, not already_exists


def run(*, auto_start: bool = False) -> None:
    _enable_dpi_awareness()
    mutex_handle, acquired = _acquire_single_instance()
    if not acquired:
        temp_root = tk.Tk()
        temp_root.withdraw()
        messagebox.showinfo(APP_NAME, "程序已经在运行。请切换到已打开的“Codex 续航助手”窗口。")
        temp_root.destroy()
        return
    root = tk.Tk()
    CodexContinueApp(root, auto_start=auto_start)
    root.mainloop()


__all__ = ["CodexContinueApp", "run"]
