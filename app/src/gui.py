"""Lightweight Tkinter GUI + native Windows ctypes System Tray for Bing Rewards Assistant."""

from __future__ import annotations

import csv
from datetime import datetime
import logging
import os
from pathlib import Path
import queue
import threading
import time
import tkinter as tk
from tkinter import filedialog, font as tkfont, messagebox, scrolledtext, ttk
from typing import Callable
import webbrowser

from .autostart import is_autostart_enabled, migrate_legacy_autostart, set_autostart
from .config import AppConfig, save_config
from .logging_setup import apply_log_size_limit, export_log_lines, list_log_files, read_and_filter_log
from .orchestrator import RewardsOrchestrator, TaskSnapshot
from .paths import LOG_DIR, LOG_FILE_PATH
from .pc_search import REWARDS_INSTANT_WIN_URL
from .scheduler import DailyScheduler
from .updater import (
    UpdateInfo,
    check_for_updates,
    consume_last_updated_marker,
    download_and_stage_update,
    trigger_launcher_apply_update,
)
from .version import APP_VERSION
from .win_tray import (
    WindowsTrayIcon,
    apply_tk_window_icon,
    destroy_hicon,
    enable_windows_dpi_awareness,
    get_window_dpi,
    is_primary_mouse_button_down,
)

MAX_LOG_LINES_IN_UI = 400
MAX_LOG_LINES_IN_CENTER = 1000
WIN_ALERT_INTERVAL_MS = 20_000


class BingRewardsApp:
    """Main desktop GUI with system tray, live dashboard, and settings panel."""

    def __init__(
        self,
        config: AppConfig,
        orchestrator_factory: Callable[
            [
                Callable[[], AppConfig],
                Callable[[TaskSnapshot], None],
                Callable[[str, str], None],
            ],
            RewardsOrchestrator,
        ],
        scheduler_factory: Callable[
            [
                Callable[[], AppConfig],
                Callable[[], bool],
                Callable[[], None],
                Callable[[str], None],
            ],
            DailyScheduler,
        ],
        logger: logging.Logger,
        start_minimized: bool = False,
    ) -> None:
        self.config = config
        self.logger = logger
        self._start_minimized = start_minimized
        self._log_queue: queue.Queue[tuple[str, str]] = queue.Queue()
        self._tray_icon: WindowsTrayIcon | None = None
        self._tray_notified_hide = False
        self._exiting = False
        self._auto_exit_after_id: str | None = None
        self._win_alert_active = False
        self._win_alert_after_id: str | None = None
        self._win_alert_detail = ""
        self._win_alert_count = 0
        self._last_auto_refresh_ts: float = 0.0
        self._update_busy = False
        self._latest_update_info: UpdateInfo | None = None
        self._resize_after_id: str | None = None
        self._pending_root_size: tuple[int, int] = (860, 640)
        self._applied_root_size: tuple[int, int] = (0, 0)
        self._settings_canvas_w: int = 0
        self._settings_wrap_w: int = 0
        self._settings_inner_size: tuple[int, int] = (0, 0)
        self._settings_wrap_labels: list[ttk.Label] = []
        self._dash_wrap_w: int = 0
        self._dash_full_wrap_labels: list[ttk.Label] = []
        self._dash_card_wrap_labels: list[ttk.Label] = []

        # Migrate legacy VBS launcher autostart entry if present, then sync flag with registry
        migrate_legacy_autostart()
        self.config.autostart_enabled = is_autostart_enabled()

        enable_windows_dpi_awareness()
        self.root = tk.Tk()
        # Keep window hidden while measuring DPI & building UI so DWM never flashes an unpainted black frame
        self.root.withdraw()
        self._dpi = get_window_dpi(self.root)
        self._dpi_scale = max(1.0, self._dpi / 96.0)
        try:
            # Lock Tk point-to-pixel scaling to exact Windows logical DPI (prevents EDID distortion)
            self.root.tk.call("tk", "scaling", self._dpi / 72.0)
        except tk.TclError:
            pass

        screen_w = max(800, int(self.root.winfo_screenwidth()))
        screen_h = max(600, int(self.root.winfo_screenheight()))
        init_w = min(self._px(860), max(self._px(640), screen_w - self._px(40)))
        init_h = min(self._px(640), max(self._px(480), screen_h - self._px(80)))
        min_w = min(self._px(680), init_w)
        min_h = min(self._px(520), init_h)
        self._pending_root_size = (init_w, init_h)

        self.root.title(f"Bing Rewards 自动化助手 v{APP_VERSION}")
        self.root.geometry(f"{init_w}x{init_h}")
        self.root.minsize(min_w, min_h)
        self._window_hicon: int | None = None
        self.root.attributes("-topmost", self.config.topmost)
        self.root.protocol("WM_DELETE_WINDOW", self._on_window_close)

        self._style = ttk.Style()
        for theme in ("vista", "xpnative", "clam"):
            if theme in self._style.theme_names():
                self._style.theme_use(theme)
                break
        root_bg = self._style.lookup("TFrame", "background") or "#F0F0F0"
        try:
            self.root.configure(background=root_bg)
        except tk.TclError:
            pass

        self.orchestrator = orchestrator_factory(
            self.get_config,
            self._on_snapshot_from_thread,
            self._on_notify_from_thread,
        )
        self.orchestrator.set_on_run_completed(self._on_run_completed_from_thread)
        self.orchestrator.set_on_instant_win_prize(self._on_instant_win_prize_from_thread)
        self.scheduler = scheduler_factory(
            self.get_config,
            self.orchestrator.is_running,
            self._trigger_scheduled_run,
            self._on_schedule_text_from_thread,
        )

        self._build_ui()
        self._load_config_into_widgets()
        self._apply_snapshot(self.orchestrator.get_snapshot())

        self._start_tray()
        self.scheduler.start()
        self.root.after(150, self._drain_log_queue)

        updated_ver = consume_last_updated_marker()
        if updated_ver:
            self.logger.info("软件已成功热更新至 v%s（原有配置、Edge 登录态与 OAuth 令牌均已保留）。", updated_ver)

        if self._start_minimized:
            self.root.withdraw()
        else:
            # Reveal only after all widgets are built and first paint completes (zero black flash)
            self._reveal_window_smoothly(focus=False)
            # Automatically refresh points info right after window opens
            self.root.after(400, self._auto_refresh_points)
            if self.config.auto_check_update:
                self.root.after(2500, lambda: self._start_update_check(silent=True))

    def _auto_refresh_points(self, force: bool = False) -> None:
        """Auto-refresh points on app launch or restore from system tray (10s debounce)."""
        if self._exiting or self.orchestrator.is_running():
            return
        now = time.monotonic()
        if not force and (now - self._last_auto_refresh_ts) < 10.0:
            return
        self._last_auto_refresh_ts = now
        self.orchestrator.refresh_mobile_status_async(quiet_if_no_token=not force)

    def get_config(self) -> AppConfig:
        return self.config

    def push_log_from_thread(self, level: str, formatted_line: str) -> None:
        self._log_queue.put((level, formatted_line))

    def _post_ui(self, fn: Callable[..., None], *args) -> None:
        if self._exiting:
            return
        try:
            self.root.after(0, lambda: fn(*args))
        except (tk.TclError, RuntimeError):
            pass

    def _on_snapshot_from_thread(self, snapshot: TaskSnapshot) -> None:
        self._post_ui(lambda s=snapshot: self._apply_snapshot(s))

    def _on_schedule_text_from_thread(self, text: str) -> None:
        self._post_ui(lambda t=text: self.schedule_status_var.set(t))

    def _on_notify_from_thread(self, title: str, message: str) -> None:
        if self._tray_icon is not None:
            try:
                self._tray_icon.notify(message[:240], title[:64])
            except Exception:
                pass

    def _trigger_scheduled_run(self) -> None:
        self._post_ui(self.orchestrator.start)

    # ---------- UI Construction ----------

    def _px(self, logical_px: int) -> int:
        """Scale a 96-DPI logical pixel count to current display physical pixels."""
        if logical_px == 0:
            return 0
        sign = -1 if logical_px < 0 else 1
        return sign * max(1, round(abs(logical_px) * self._dpi_scale))

    def _build_ui(self) -> None:
        default_font = ("Microsoft YaHei UI", 9)
        self.root.option_add("*Font", default_font)
        for font_name in (
            "TkDefaultFont",
            "TkTextFont",
            "TkHeadingFont",
            "TkCaptionFont",
            "TkTooltipFont",
            "TkMenuFont",
        ):
            try:
                tkfont.nametofont(font_name).configure(family="Microsoft YaHei UI", size=9)
            except tk.TclError:
                pass
        try:
            linespace = int(tkfont.nametofont("TkDefaultFont").metrics("linespace"))
        except tk.TclError:
            linespace = self._px(18)
        tv_rowheight = max(linespace + self._px(6), self._px(24))
        self._style.configure("Treeview", font=default_font, rowheight=tv_rowheight)
        self._style.configure("Treeview.Heading", font=default_font)
        self._style.configure("TNotebook.Tab", font=default_font)
        self._style.configure("TLabelframe.Label", font=default_font)

        # Single placed host frame decouples live window drag-resize from synchronous
        # Tk/Win32 child HWND relayout (~10x lower CPU during drag, zero flicker).
        self._body_host = ttk.Frame(self.root)
        self._body_host.place(x=0, y=0, width=self._pending_root_size[0], height=self._pending_root_size[1])
        self._applied_root_size = self._pending_root_size
        self.root.bind("<Configure>", self._on_root_configure, add="+")
        self.root.bind("<FocusIn>", self._on_user_entered_app, add="+")
        self.root.bind("<Button-1>", self._on_user_entered_app, add="+")
        self.root.bind("<Key>", self._on_user_entered_app, add="+")

        pad10 = self._px(10)
        self.notebook = ttk.Notebook(self._body_host)
        self.notebook.pack(fill=tk.BOTH, expand=True, padx=pad10, pady=pad10)

        self.dashboard_tab = ttk.Frame(self.notebook, padding=pad10)
        self.log_center_tab = ttk.Frame(self.notebook, padding=pad10)
        self.settings_tab = ttk.Frame(self.notebook, padding=pad10)
        self.notebook.add(self.dashboard_tab, text=" 主控台 ")
        self.notebook.add(self.log_center_tab, text=" 日志中心 ")
        self.notebook.add(self.settings_tab, text=" 参数设置 ")
        self.notebook.bind("<<NotebookTabChanged>>", self._on_main_tab_changed)

        self._build_dashboard_tab()
        self._build_log_center_tab()
        self._build_settings_tab()
        self.dashboard_tab.bind("<Configure>", self._on_dashboard_configure, add="+")

    def _on_root_configure(self, event: tk.Event) -> None:
        if event.widget is not self.root:
            return
        w, h = int(event.width), int(event.height)
        if w < 200 or h < 200:
            return
        if (w, h) == self._pending_root_size:
            return
        self._pending_root_size = (w, h)
        if self._resize_after_id is not None:
            try:
                self.root.after_cancel(self._resize_after_id)
            except tk.TclError:
                pass
        # Coalesce rapid WM_SIZE drag frames; wait for mouse release before heavy reflow
        self._resize_after_id = self.root.after(25, self._apply_pending_root_resize)

    def _apply_pending_root_resize(self) -> None:
        self._resize_after_id = None
        if self._exiting:
            return
        w, h = self._pending_root_size
        if w < 200 or h < 200 or (w, h) == self._applied_root_size:
            return
        if is_primary_mouse_button_down():
            # Keep outer window drag at native 120+ FPS while mouse button is held down;
            # snap inner layout immediately once button is released.
            self._resize_after_id = self.root.after(25, self._apply_pending_root_resize)
            return
        self._applied_root_size = (w, h)
        try:
            self._body_host.place_configure(width=w, height=h)
        except tk.TclError:
            pass

    def _sync_body_host_now(self) -> None:
        if self._resize_after_id is not None:
            try:
                self.root.after_cancel(self._resize_after_id)
            except tk.TclError:
                pass
            self._resize_after_id = None
        try:
            w = self.root.winfo_width()
            h = self.root.winfo_height()
        except tk.TclError:
            return
        if w >= 200 and h >= 200:
            self._pending_root_size = (w, h)
            self._applied_root_size = (w, h)
            try:
                self._body_host.place_configure(width=w, height=h)
            except tk.TclError:
                pass

    def _on_dashboard_configure(self, event: tk.Event) -> None:
        w = int(event.width)
        if w < self._px(200) or abs(w - self._dash_wrap_w) < self._px(8):
            return
        self._dash_wrap_w = w
        full_wrap = max(self._px(240), w - self._px(48))
        card_wrap = max(self._px(140), (w - self._px(64)) // 2)
        for lbl in self._dash_full_wrap_labels:
            try:
                lbl.configure(wraplength=full_wrap)
            except tk.TclError:
                pass
        for lbl in self._dash_card_wrap_labels:
            try:
                lbl.configure(wraplength=card_wrap)
            except tk.TclError:
                pass

    def _build_dashboard_tab(self) -> None:
        p4, p5, p6, p8, p10 = self._px(4), self._px(5), self._px(6), self._px(8), self._px(10)
        # Top status bar
        top_frame = ttk.LabelFrame(self.dashboard_tab, text="运行状态与定时", padding=p10)
        top_frame.pack(fill=tk.X, pady=(0, p8))

        status_row = ttk.Frame(top_frame)
        status_row.pack(fill=tk.X)

        self.status_badge_var = tk.StringVar(value="状态：就绪")
        self.status_badge_label = ttk.Label(
            status_row,
            textvariable=self.status_badge_var,
            font=("Microsoft YaHei UI", 10, "bold"),
            foreground="#0078D4",
        )
        self.status_badge_label.pack(side=tk.LEFT)

        self.balance_var = tk.StringVar(value="")
        ttk.Label(
            status_row,
            textvariable=self.balance_var,
            font=("Microsoft YaHei UI", 9, "bold"),
            foreground="#0B6A0B",
        ).pack(side=tk.LEFT, padx=(self._px(16), 0))

        self.update_btn = ttk.Button(
            status_row,
            text=f"检查更新 (v{APP_VERSION})",
            command=self._on_check_update_clicked,
        )
        self.update_btn.pack(side=tk.RIGHT, padx=(p10, 0))

        self.schedule_status_var = tk.StringVar(value="定时初始化中...")
        ttk.Label(
            status_row,
            textvariable=self.schedule_status_var,
            foreground="#555555",
        ).pack(side=tk.RIGHT)

        self.detail_var = tk.StringVar(value="等待启动")
        detail_lbl = ttk.Label(
            top_frame, textvariable=self.detail_var, foreground="#333333", wraplength=self._px(720), justify=tk.LEFT
        )
        detail_lbl.pack(anchor=tk.W, fill=tk.X, pady=(p4, 0))
        self._dash_full_wrap_labels.append(detail_lbl)

        # Progress cards (3x2 grid: PC Search | Daily Set | Edge 30-Min | Desktop & Instant Win | Mobile Check-in | Mobile Read)
        cards_frame = ttk.Frame(self.dashboard_tab)
        cards_frame.pack(fill=tk.X, pady=(0, p8))
        cards_frame.columnconfigure(0, weight=1, uniform="dash_cards")
        cards_frame.columnconfigure(1, weight=1, uniform="dash_cards")

        card_wrap_init = self._px(340)
        # Row 0, Col 0: PC Search
        pc_card = ttk.LabelFrame(cards_frame, text="PC 搜索进度", padding=p6)
        pc_card.grid(row=0, column=0, sticky="nsew", padx=(0, p4), pady=(0, p6))
        self.pc_prog_text = tk.StringVar(value="0 / 60 分 (已搜 0 次)")
        pc_lbl = ttk.Label(pc_card, textvariable=self.pc_prog_text, wraplength=card_wrap_init, justify=tk.LEFT)
        pc_lbl.pack(anchor=tk.W, fill=tk.X)
        self._dash_card_wrap_labels.append(pc_lbl)
        self.pc_progressbar = ttk.Progressbar(pc_card, maximum=60, value=0)
        self.pc_progressbar.pack(fill=tk.X, pady=(p5, 0))

        # Row 0, Col 1: Daily Set & More Activities
        daily_set_card = ttk.LabelFrame(cards_frame, text="每日任务与更多活动", padding=p6)
        daily_set_card.grid(row=0, column=1, sticky="nsew", padx=(p4, 0), pady=(0, p6))
        self.daily_set_text = tk.StringVar(value="每日集 0/3 (0/30分) · 更多活动 0/0")
        daily_lbl = ttk.Label(daily_set_card, textvariable=self.daily_set_text, wraplength=card_wrap_init, justify=tk.LEFT)
        daily_lbl.pack(anchor=tk.W, fill=tk.X)
        self._dash_card_wrap_labels.append(daily_lbl)
        self.daily_set_progressbar = ttk.Progressbar(daily_set_card, maximum=30, value=0)
        self.daily_set_progressbar.pack(fill=tk.X, pady=(p5, 0))

        # Row 1, Col 0: Edge 30-Min Browsing Streak (dedicated card with progress bar)
        edge_card = ttk.LabelFrame(cards_frame, text="Edge 使用时长任务", padding=p6)
        edge_card.grid(row=1, column=0, sticky="nsew", padx=(0, p4), pady=(0, p6))
        self.edge_browse_text = tk.StringVar(value="已累计：0 分 0 秒 / 30 分钟")
        self.edge_browse_label = ttk.Label(
            edge_card, textvariable=self.edge_browse_text, foreground="#333333", wraplength=card_wrap_init, justify=tk.LEFT
        )
        self.edge_browse_label.pack(anchor=tk.W, fill=tk.X)
        self._dash_card_wrap_labels.append(self.edge_browse_label)
        self.edge_browse_progressbar = ttk.Progressbar(edge_card, maximum=1800, value=0)
        self.edge_browse_progressbar.pack(fill=tk.X, pady=(p5, 0))

        # Row 1, Col 1: Desktop Rewards & Daily Free Instant Win
        extra_card = ttk.LabelFrame(cards_frame, text="桌面奖励与免费抽奖", padding=p6)
        extra_card.grid(row=1, column=1, sticky="nsew", padx=(p4, 0), pady=(0, p6))
        self.extra_tasks_text = tk.StringVar(value="桌面任务：待查")
        self.extra_tasks_label = ttk.Label(
            extra_card, textvariable=self.extra_tasks_text, foreground="#555555", wraplength=card_wrap_init, justify=tk.LEFT
        )
        self.extra_tasks_label.pack(anchor=tk.W, fill=tk.X)
        self._dash_card_wrap_labels.append(self.extra_tasks_label)
        self.instant_win_text = tk.StringVar(value="免费抽奖：待查")
        self.instant_win_label = ttk.Label(
            extra_card, textvariable=self.instant_win_text, foreground="#555555", wraplength=card_wrap_init, justify=tk.LEFT
        )
        self.instant_win_label.pack(anchor=tk.W, fill=tk.X, pady=(p5, 0))
        self._dash_card_wrap_labels.append(self.instant_win_label)

        # Row 2, Col 0: Mobile Check-in
        checkin_card = ttk.LabelFrame(cards_frame, text="移动端每日签到", padding=p6)
        checkin_card.grid(row=2, column=0, sticky="nsew", padx=(0, p4))
        self.checkin_text = tk.StringVar(value="状态：未完成")
        self.checkin_label = ttk.Label(checkin_card, textvariable=self.checkin_text, wraplength=card_wrap_init, justify=tk.LEFT)
        self.checkin_label.pack(anchor=tk.W, fill=tk.X)
        self._dash_card_wrap_labels.append(self.checkin_label)
        self.oauth_state_text = tk.StringVar(value="OAuth：未授权")
        oauth_lbl = ttk.Label(
            checkin_card, textvariable=self.oauth_state_text, foreground="#666666", wraplength=card_wrap_init, justify=tk.LEFT
        )
        oauth_lbl.pack(anchor=tk.W, fill=tk.X, pady=(p5, 0))
        self._dash_card_wrap_labels.append(oauth_lbl)

        # Row 2, Col 1: Mobile 10 Reads
        read_card = ttk.LabelFrame(cards_frame, text="移动端阅读 (10次)", padding=p6)
        read_card.grid(row=2, column=1, sticky="nsew", padx=(p4, 0))
        self.read_prog_text = tk.StringVar(value="0 / 10 次 (0 / 30 分)")
        read_lbl = ttk.Label(read_card, textvariable=self.read_prog_text, wraplength=card_wrap_init, justify=tk.LEFT)
        read_lbl.pack(anchor=tk.W, fill=tk.X)
        self._dash_card_wrap_labels.append(read_lbl)
        self.read_progressbar = ttk.Progressbar(read_card, maximum=30, value=0)
        self.read_progressbar.pack(fill=tk.X, pady=(p5, 0))

        # Winning prize alert banner (hidden unless Instant Win won a prize)
        self.win_alert_frame = ttk.LabelFrame(self.dashboard_tab, text="🎉 每日抽奖中奖提醒", padding=p8)
        self.win_alert_msg_var = tk.StringVar(value="")
        win_lbl = ttk.Label(
            self.win_alert_frame,
            textvariable=self.win_alert_msg_var,
            foreground="#B25000",
            font=("Microsoft YaHei UI", 9, "bold"),
            wraplength=self._px(700),
            justify=tk.LEFT,
        )
        win_lbl.pack(anchor=tk.W, fill=tk.X)
        self._dash_full_wrap_labels.append(win_lbl)
        win_btns = ttk.Frame(self.win_alert_frame)
        win_btns.pack(fill=tk.X, pady=(p6, 0))
        ttk.Button(
            win_btns,
            text="打开领奖页面",
            command=self._open_instant_win_claim_page,
        ).pack(side=tk.LEFT, padx=(0, p6))
        ttk.Button(
            win_btns,
            text="已知晓，关闭提醒",
            command=self._dismiss_win_alert_banner,
        ).pack(side=tk.LEFT)

        # Intervention warning banner (hidden unless needed)
        self.intervention_frame = ttk.LabelFrame(self.dashboard_tab, text="⚠ 需要人工处理", padding=p8)
        self.intervention_msg_var = tk.StringVar(value="")
        inter_lbl = ttk.Label(
            self.intervention_frame,
            textvariable=self.intervention_msg_var,
            foreground="#B00020",
            wraplength=self._px(700),
            justify=tk.LEFT,
        )
        inter_lbl.pack(anchor=tk.W, fill=tk.X)
        self._dash_full_wrap_labels.append(inter_lbl)
        inter_btns = ttk.Frame(self.intervention_frame)
        inter_btns.pack(fill=tk.X, pady=(6, 0))
        ttk.Button(
            inter_btns,
            text="已处理，继续执行",
            command=lambda: self.orchestrator.resume_after_intervention(skip_mobile=False),
        ).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(
            inter_btns,
            text="跳过本次移动端，仅跑 PC",
            command=lambda: self.orchestrator.resume_after_intervention(skip_mobile=True),
        ).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(
            inter_btns,
            text="立即授权移动端 OAuth",
            command=self._on_oauth_clicked,
        ).pack(side=tk.LEFT)

        # Action button bar (2 compact rows so buttons never clip at small window widths)
        self._action_bar = ttk.Frame(self.dashboard_tab)
        self._action_bar.pack(fill=tk.X, pady=(0, 8))

        btn_row1 = ttk.Frame(self._action_bar)
        btn_row1.pack(fill=tk.X, pady=(0, 4))
        self.start_btn = ttk.Button(btn_row1, text="开始执行", command=self._on_start_clicked, width=11)
        self.start_btn.pack(side=tk.LEFT, padx=(0, 6))

        self.pause_btn = ttk.Button(
            btn_row1, text="暂停", command=self._on_pause_clicked, width=9, state=tk.DISABLED
        )
        self.pause_btn.pack(side=tk.LEFT, padx=(0, 6))

        self.stop_btn = ttk.Button(
            btn_row1, text="停止", command=self._on_stop_clicked, width=9, state=tk.DISABLED
        )
        self.stop_btn.pack(side=tk.LEFT, padx=(0, 6))

        ttk.Button(btn_row1, text="最小化到托盘", command=self._hide_to_tray).pack(side=tk.RIGHT)

        btn_row2 = ttk.Frame(self._action_bar)
        btn_row2.pack(fill=tk.X)
        ttk.Button(btn_row2, text="登录专属 Edge", command=self._on_manual_login_clicked).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        ttk.Button(btn_row2, text="授权移动端 OAuth", command=self._on_oauth_clicked).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        ttk.Button(btn_row2, text="刷新全部积分", command=lambda: self._auto_refresh_points(force=True)).pack(
            side=tk.LEFT, padx=(0, 6)
        )

        # Live logs
        log_frame = ttk.LabelFrame(self.dashboard_tab, text="实时运行日志（自动轮转保存至 logs/bing_rewards.log）", padding=6)
        log_frame.pack(fill=tk.BOTH, expand=True)

        self.log_text = scrolledtext.ScrolledText(
            log_frame,
            wrap=tk.WORD,
            state=tk.DISABLED,
            font=("Microsoft YaHei UI", 9),
            width=20,
            height=8,
        )
        self.log_text.pack(fill=tk.BOTH, expand=True)
        self.log_text.tag_configure("WARNING", foreground="#B26A00")
        self.log_text.tag_configure("ERROR", foreground="#C62828")

    def _build_log_center_tab(self) -> None:
        self._log_center_lines: list[tuple[str, str]] = []
        sub_nb = ttk.Notebook(self.log_center_tab)
        sub_nb.pack(fill=tk.BOTH, expand=True)

        run_log_tab = ttk.Frame(sub_nb, padding=8)
        daily_rec_tab = ttk.Frame(sub_nb, padding=8)
        sub_nb.add(run_log_tab, text=" 运行日志 ")
        sub_nb.add(daily_rec_tab, text=" 每日记录 (近30天) ")

        # --- Sub-tab 1: Run Logs ---
        bar1 = ttk.Frame(run_log_tab)
        bar1.pack(fill=tk.X, pady=(0, 6))

        ttk.Label(bar1, text="日志文件:").pack(side=tk.LEFT)
        self.var_log_file = tk.StringVar(value=LOG_FILE_PATH.name)
        self.log_file_combo = ttk.Combobox(
            bar1, textvariable=self.var_log_file, state="readonly", width=18
        )
        self.log_file_combo.pack(side=tk.LEFT, padx=(4, 8))
        self.log_file_combo.bind("<<ComboboxSelected>>", lambda _e: self._reload_log_center_view())

        ttk.Label(bar1, text="级别:").pack(side=tk.LEFT)
        self.var_log_level = tk.StringVar(value="ALL")
        level_combo = ttk.Combobox(
            bar1,
            textvariable=self.var_log_level,
            values=["ALL", "INFO", "WARNING", "ERROR"],
            state="readonly",
            width=8,
        )
        level_combo.pack(side=tk.LEFT, padx=(4, 8))
        level_combo.bind("<<ComboboxSelected>>", lambda _e: self._reload_log_center_view())

        ttk.Label(bar1, text="关键词:").pack(side=tk.LEFT)
        self.var_log_keyword = tk.StringVar(value="")
        kw_entry = ttk.Entry(bar1, textvariable=self.var_log_keyword, width=10)
        kw_entry.pack(side=tk.LEFT, padx=(4, 6), fill=tk.X, expand=True)
        kw_entry.bind("<Return>", lambda _e: self._reload_log_center_view())
        ttk.Button(bar1, text="筛选", command=self._reload_log_center_view, width=6).pack(
            side=tk.LEFT, padx=(0, 4)
        )
        ttk.Button(bar1, text="刷新", command=self._refresh_log_center_files, width=6).pack(side=tk.LEFT)

        bar2 = ttk.Frame(run_log_tab)
        bar2.pack(fill=tk.X, pady=(0, 6))

        ttk.Button(bar2, text="打开日志目录", command=self._open_log_dir).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(bar2, text="导出当前日志", command=self._export_current_log).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(bar2, text="复制筛选结果", command=self._copy_filtered_logs).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(bar2, text="清空显示", command=self._clear_log_center_display).pack(side=tk.LEFT, padx=(0, 10))

        self.var_log_autoscroll = tk.BooleanVar(value=True)
        ttk.Checkbutton(bar2, text="自动滚动", variable=self.var_log_autoscroll).pack(side=tk.LEFT)

        self.log_center_count_var = tk.StringVar(value="共 0 行")
        ttk.Label(bar2, textvariable=self.log_center_count_var, foreground="#666666").pack(side=tk.RIGHT)

        self.log_center_text = scrolledtext.ScrolledText(
            run_log_tab,
            wrap=tk.WORD,
            state=tk.DISABLED,
            font=("Microsoft YaHei UI", 9),
            width=20,
        )
        self.log_center_text.pack(fill=tk.BOTH, expand=True)
        self.log_center_text.tag_configure("WARNING", foreground="#B26A00")
        self.log_center_text.tag_configure("ERROR", foreground="#C62828")
        self.log_center_text.tag_configure("CRITICAL", foreground="#C62828")
        self.log_center_text.tag_configure("MATCH", background="#FFF3B0")

        # --- Sub-tab 2: Daily Records (Last 30 Days) ---
        rec_bar = ttk.Frame(daily_rec_tab)
        rec_bar.pack(fill=tk.X, pady=(0, 6))

        ttk.Button(rec_bar, text="刷新记录", command=self._refresh_daily_records_table).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        ttk.Button(rec_bar, text="导出 CSV 报表", command=self._export_daily_records_csv).pack(
            side=tk.LEFT, padx=(0, 12)
        )
        self.daily_summary_var = tk.StringVar(value="近 30 天记录统计加载中...")
        ttk.Label(rec_bar, textvariable=self.daily_summary_var, foreground="#444444").pack(side=tk.LEFT)

        table_frame = ttk.Frame(daily_rec_tab)
        table_frame.pack(fill=tk.BOTH, expand=True)
        table_frame.rowconfigure(0, weight=1)
        table_frame.columnconfigure(0, weight=1)

        cols = ("day", "status", "pc", "searches", "daily_set", "desktop", "edge_30m", "instant_win", "checkin", "read", "updated")
        self.daily_tree = ttk.Treeview(table_frame, columns=cols, show="headings", height=16)
        headings = [
            ("day", "日期", 84),
            ("status", "完成状态", 72),
            ("pc", "PC 搜索", 76),
            ("searches", "次数", 52),
            ("daily_set", "每日任务/活动", 118),
            ("desktop", "桌面任务", 66),
            ("edge_30m", "Edge浏览", 72),
            ("instant_win", "免费抽奖", 68),
            ("checkin", "移动签到", 68),
            ("read", "移动阅读", 98),
            ("updated", "最后更新", 116),
        ]
        for col_id, col_label, col_width in headings:
            self.daily_tree.heading(col_id, text=col_label)
            self.daily_tree.column(col_id, width=self._px(col_width), minwidth=self._px(48), anchor=tk.CENTER)

        tree_scroll_y = ttk.Scrollbar(table_frame, orient="vertical", command=self.daily_tree.yview)
        tree_scroll_x = ttk.Scrollbar(table_frame, orient="horizontal", command=self.daily_tree.xview)
        self.daily_tree.configure(yscrollcommand=tree_scroll_y.set, xscrollcommand=tree_scroll_x.set)
        self.daily_tree.grid(row=0, column=0, sticky="nsew")
        tree_scroll_y.grid(row=0, column=1, sticky="ns")
        tree_scroll_x.grid(row=1, column=0, sticky="ew")
        self.daily_tree.tag_configure("done", foreground="#107C10")

    def _on_main_tab_changed(self, _event=None) -> None:
        selected = self.notebook.select()
        if selected == str(self.log_center_tab):
            self._refresh_log_center_files()
            self._refresh_daily_records_table()

    def _refresh_log_center_files(self) -> None:
        files = list_log_files(LOG_DIR)
        names = [p.name for p in files] or [LOG_FILE_PATH.name]
        self.log_file_combo.config(values=names)
        if self.var_log_file.get() not in names:
            self.var_log_file.set(names[0])
        self._reload_log_center_view()

    def _reload_log_center_view(self) -> None:
        filename = self.var_log_file.get() or LOG_FILE_PATH.name
        path = LOG_DIR / filename
        level = self.var_log_level.get() or "ALL"
        keyword = self.var_log_keyword.get().strip()
        lines = read_and_filter_log(path, level=level, keyword=keyword, max_lines=MAX_LOG_LINES_IN_CENTER)
        self._log_center_lines = lines

        self.log_center_text.config(state=tk.NORMAL)
        self.log_center_text.delete("1.0", tk.END)
        if lines:
            self.log_center_text.insert("1.0", "\n".join(line for _, line in lines) + "\n")
            for idx, (rec_level, _line) in enumerate(lines, start=1):
                if rec_level in ("WARNING", "ERROR", "CRITICAL"):
                    self.log_center_text.tag_add(rec_level, f"{idx}.0", f"{idx}.end")

        if keyword:
            self._highlight_keyword_in_log_center(keyword)

        if self.var_log_autoscroll.get():
            self.log_center_text.see(tk.END)
        self.log_center_text.config(state=tk.DISABLED)
        self.log_center_count_var.set(f"共 {len(lines)} 行 ({filename})")

    def _highlight_keyword_in_log_center(self, keyword: str) -> None:
        self.log_center_text.tag_remove("MATCH", "1.0", tk.END)
        if not keyword:
            return
        start = "1.0"
        while True:
            pos = self.log_center_text.search(keyword, start, stopindex=tk.END, nocase=True)
            if not pos:
                break
            end = f"{pos}+{len(keyword)}c"
            self.log_center_text.tag_add("MATCH", pos, end)
            start = end

    def _open_log_dir(self) -> None:
        try:
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            os.startfile(str(LOG_DIR))
        except Exception as exc:
            messagebox.showerror("打开失败", f"无法打开日志目录：{exc}")

    def _export_current_log(self) -> None:
        default_name = f"bing_rewards_export_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log"
        dest = filedialog.asksaveasfilename(
            title="导出当前筛选日志",
            initialfile=default_name,
            defaultextension=".log",
            filetypes=[("日志文件", "*.log"), ("文本文件", "*.txt"), ("所有文件", "*.*")],
        )
        if not dest:
            return
        try:
            export_log_lines(self._log_center_lines, Path(dest))
            messagebox.showinfo("导出成功", f"已导出 {len(self._log_center_lines)} 行日志至：\n{dest}")
        except Exception as exc:
            messagebox.showerror("导出失败", f"导出日志失败：{exc}")

    def _copy_filtered_logs(self) -> None:
        content = "\n".join(line for _, line in self._log_center_lines)
        self.root.clipboard_clear()
        self.root.clipboard_append(content)
        self.log_center_count_var.set(f"已复制 {len(self._log_center_lines)} 行到剪贴板")

    def _clear_log_center_display(self) -> None:
        self._log_center_lines = []
        self.log_center_text.config(state=tk.NORMAL)
        self.log_center_text.delete("1.0", tk.END)
        self.log_center_text.config(state=tk.DISABLED)
        self.log_center_count_var.set("已清空界面显示（磁盘日志文件保留）")

    def _refresh_daily_records_table(self) -> None:
        records = self.orchestrator.state_store.list_daily_states(limit=30)
        for item in self.daily_tree.get_children():
            self.daily_tree.delete(item)

        completed_days = 0
        for rec in records:
            if rec.completed:
                completed_days += 1
            upd_str = (
                datetime.fromtimestamp(rec.updated_at).strftime("%Y-%m-%d %H:%M")
                if rec.updated_at > 0
                else "-"
            )
            more_cell = (
                f" · 活动{rec.more_act_done}/{rec.more_act_total}({rec.more_act_points}分)"
                if rec.more_act_total > 0
                else ""
            )
            edge_min = rec.edge_browse_seconds // 60
            edge_cell = f"{edge_min}分 ✓" if rec.edge_browse_done else (f"{edge_min}分" if edge_min > 0 else "未执行")
            values = (
                rec.day,
                "已完成 ✓" if rec.completed else "进行中/未满",
                f"{rec.pc_points}/{rec.pc_max_points} 分",
                f"{rec.pc_searches_done} 次",
                f"{rec.daily_set_done}/{rec.daily_set_total}({rec.daily_set_points}分){more_cell}",
                "已完成 ✓" if rec.desktop_rewards_done else "未执行",
                edge_cell,
                "🎉 中奖!" if rec.instant_win_won else ("已完成 ✓" if rec.instant_win_done else "未执行"),
                "已完成 ✓" if rec.mobile_checkin_done else "未完成",
                f"{rec.mobile_read_count}次 ({rec.mobile_read_points}/{rec.mobile_read_max_points}分)",
                upd_str,
            )
            tag = ("done",) if rec.completed else ()
            self.daily_tree.insert("", tk.END, values=values, tags=tag)

        self.daily_summary_var.set(f"共 {len(records)} 天记录，其中已全部完成 {completed_days} 天")

    def _export_daily_records_csv(self) -> None:
        default_name = f"bing_rewards_daily_{datetime.now().strftime('%Y%m%d')}.csv"
        dest = filedialog.asksaveasfilename(
            title="导出每日积分记录 (CSV)",
            initialfile=default_name,
            defaultextension=".csv",
            filetypes=[("CSV 表格", "*.csv"), ("所有文件", "*.*")],
        )
        if not dest:
            return
        try:
            records = self.orchestrator.state_store.list_daily_states(limit=90)
            with open(dest, "w", encoding="utf-8-sig", newline="") as fh:
                writer = csv.writer(fh)
                writer.writerow(
                    ["日期", "状态", "PC积分", "PC上限", "搜索次数", "每日任务完成数", "每日任务积分", "更多活动完成数", "更多活动积分", "桌面端任务", "Edge浏览(分钟)", "Edge浏览达标", "每日免费抽奖", "抽奖结果", "移动端签到", "阅读次数", "阅读积分", "最后更新时间"]
                )
                for rec in records:
                    upd_str = (
                        datetime.fromtimestamp(rec.updated_at).strftime("%Y-%m-%d %H:%M:%S")
                        if rec.updated_at > 0
                        else ""
                    )
                    writer.writerow(
                        [
                            rec.day,
                            "已完成" if rec.completed else "未完成",
                            rec.pc_points,
                            rec.pc_max_points,
                            rec.pc_searches_done,
                            f"{rec.daily_set_done}/{rec.daily_set_total}",
                            rec.daily_set_points,
                            f"{rec.more_act_done}/{rec.more_act_total}",
                            rec.more_act_points,
                            "已完成" if rec.desktop_rewards_done else "未执行",
                            rec.edge_browse_seconds // 60,
                            "已完成" if rec.edge_browse_done else "未达标",
                            "已完成" if rec.instant_win_done else "未执行",
                            rec.instant_win_result,
                            "已完成" if rec.mobile_checkin_done else "未完成",
                            rec.mobile_read_count,
                            f"{rec.mobile_read_points}/{rec.mobile_read_max_points}",
                            upd_str,
                        ]
                    )
            messagebox.showinfo("导出成功", f"已导出 {len(records)} 天记录至：\n{dest}")
        except Exception as exc:
            messagebox.showerror("导出失败", f"导出 CSV 失败：{exc}")

    def _build_settings_tab(self) -> None:
        # Pin Save / Reset bar at bottom so it stays visible without scrolling
        save_bar = ttk.Frame(self.settings_tab)
        save_bar.pack(side=tk.BOTTOM, fill=tk.X, pady=(8, 2))
        ttk.Button(save_bar, text="保存配置", command=self._save_settings_clicked, width=14).pack(
            side=tk.LEFT, padx=(0, 8)
        )
        ttk.Button(save_bar, text="恢复默认配置", command=self._reset_settings_clicked, width=14).pack(side=tk.LEFT)
        ttk.Separator(self.settings_tab, orient="horizontal").pack(side=tk.BOTTOM, fill=tk.X, pady=(6, 0))

        # Scrollable canvas so all settings fit comfortably on any screen DPI
        scroll_container = ttk.Frame(self.settings_tab)
        scroll_container.pack(side=tk.TOP, fill=tk.BOTH, expand=True)

        canvas = tk.Canvas(scroll_container, highlightthickness=0)
        scrollbar = ttk.Scrollbar(scroll_container, orient="vertical", command=canvas.yview)
        inner = ttk.Frame(canvas, padding=(4, 4, 12, 8))
        win_id = canvas.create_window((0, 0), window=inner, anchor="nw")
        canvas.configure(yscrollcommand=scrollbar.set)

        def _on_inner_configure(e: tk.Event) -> None:
            size = (int(e.width), int(e.height))
            if size != self._settings_inner_size:
                self._settings_inner_size = size
                canvas.configure(scrollregion=(0, 0, size[0], size[1]))

        def _on_canvas_configure(e: tk.Event) -> None:
            w = int(e.width)
            if w <= 1 or w == self._settings_canvas_w:
                return
            self._settings_canvas_w = w
            canvas.itemconfigure(win_id, width=w)
            if abs(w - self._settings_wrap_w) >= self._px(8):
                self._settings_wrap_w = w
                wrap = max(self._px(240), w - self._px(52))
                for lbl in self._settings_wrap_labels:
                    try:
                        lbl.configure(wraplength=wrap)
                    except tk.TclError:
                        pass

        inner.bind("<Configure>", _on_inner_configure)
        canvas.bind("<Configure>", _on_canvas_configure)

        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self._settings_canvas = canvas
        self.root.bind_all("<MouseWheel>", self._on_settings_mousewheel, add="+")

        def _add_hint(parent: tk.Widget, text: str, pady: tuple[int, int] = (0, 4)) -> ttk.Label:
            lbl = ttk.Label(parent, text=text, foreground="#666666", wraplength=self._px(620), justify=tk.LEFT)
            lbl.pack(anchor=tk.W, fill=tk.X, pady=(self._px(pady[0]), self._px(pady[1])))
            self._settings_wrap_labels.append(lbl)
            return lbl

        # Group 1: Tasks & Targets
        g1 = ttk.LabelFrame(inner, text="任务范围与每日目标", padding=8)
        g1.pack(fill=tk.X, pady=(0, 8))

        self.var_enable_pc = tk.BooleanVar()
        self.var_enable_daily_set = tk.BooleanVar()
        self.var_enable_more_act = tk.BooleanVar()
        self.var_enable_desktop_rewards = tk.BooleanVar()
        self.var_enable_edge_30min = tk.BooleanVar()
        self.var_enable_instant_win = tk.BooleanVar()
        self.var_enable_checkin = tk.BooleanVar()
        self.var_enable_read = tk.BooleanVar()
        row_t = ttk.Frame(g1)
        row_t.pack(fill=tk.X, pady=(0, 6))
        ttk.Checkbutton(row_t, text="启用 PC 搜索", variable=self.var_enable_pc).grid(row=0, column=0, sticky=tk.W, padx=(0, 14), pady=2)
        ttk.Checkbutton(row_t, text="启用每日任务", variable=self.var_enable_daily_set).grid(row=0, column=1, sticky=tk.W, padx=(0, 14), pady=2)
        ttk.Checkbutton(row_t, text="启用更多活动", variable=self.var_enable_more_act).grid(row=0, column=2, sticky=tk.W, padx=(0, 14), pady=2)
        ttk.Checkbutton(row_t, text="启用桌面端奖励任务", variable=self.var_enable_desktop_rewards).grid(row=1, column=0, sticky=tk.W, padx=(0, 14), pady=2)
        ttk.Checkbutton(row_t, text="启用移动端签到", variable=self.var_enable_checkin).grid(row=1, column=1, sticky=tk.W, padx=(0, 14), pady=2)
        ttk.Checkbutton(row_t, text="启用移动端阅读", variable=self.var_enable_read).grid(row=1, column=2, sticky=tk.W, pady=2)
        ttk.Checkbutton(row_t, text="启用 Edge 浏览 30 分钟", variable=self.var_enable_edge_30min).grid(row=2, column=0, sticky=tk.W, padx=(0, 14), pady=2)
        ttk.Checkbutton(row_t, text="启用每日免费即时抽奖", variable=self.var_enable_instant_win).grid(row=2, column=1, columnspan=2, sticky=tk.W, pady=2)

        grid1 = ttk.Frame(g1)
        grid1.pack(fill=tk.X)
        ttk.Label(grid1, text="PC 目标上限积分:").grid(row=0, column=0, sticky=tk.W, pady=3)
        self.var_pc_override = tk.StringVar()
        ttk.Entry(grid1, textvariable=self.var_pc_override, width=8).grid(row=0, column=1, sticky=tk.W, padx=(6, 8))
        ttk.Label(grid1, text="0 = 自动读取官方上限", foreground="#666666").grid(row=0, column=2, sticky=tk.W, pady=3)

        ttk.Label(grid1, text="移动端阅读目标次数:").grid(row=1, column=0, sticky=tk.W, pady=3)
        self.var_read_target = tk.StringVar()
        ttk.Entry(grid1, textvariable=self.var_read_target, width=8).grid(row=1, column=1, sticky=tk.W, padx=(6, 8))
        ttk.Label(grid1, text="默认 10 次 (共 30 分)", foreground="#666666").grid(row=1, column=2, sticky=tk.W, pady=3)

        ttk.Label(grid1, text="Edge 浏览目标 (分钟):").grid(row=2, column=0, sticky=tk.W, pady=3)
        self.var_edge_browse_min = tk.StringVar()
        ttk.Entry(grid1, textvariable=self.var_edge_browse_min, width=8).grid(row=2, column=1, sticky=tk.W, padx=(6, 8))
        ttk.Label(grid1, text="默认 30 分钟 (5–120)", foreground="#666666").grid(row=2, column=2, sticky=tk.W, pady=3)

        _add_hint(
            g1,
            "说明：开启「Edge 浏览 30 分钟」会自动复用搜索时段累计时长并在不足时补足，且运行时会自动使用右下角小窗/非最小化并开启 Edge 统计；「免费即时抽奖」仅点免费机会，绝不消耗账户积分。",
            pady=(2, 4),
        )

        self.var_random_slack = tk.BooleanVar()
        ttk.Checkbutton(
            g1,
            text="开启防风控随机留白（偶尔少搜 1–2 次，不每天拉满）",
            variable=self.var_random_slack,
        ).pack(anchor=tk.W, pady=(4, 0))

        # Group 2: Cooldown & Humanization
        g2 = ttk.LabelFrame(inner, text="防风控节奏与冷却休眠（默认 5–8 分钟）", padding=8)
        g2.pack(fill=tk.X, pady=(0, 8))

        grid2 = ttk.Frame(g2)
        grid2.pack(fill=tk.X)
        ttk.Label(grid2, text="冷却模式:").grid(row=0, column=0, sticky=tk.W, pady=3)
        self.var_cooldown_mode = tk.StringVar()
        cb_cooldown = ttk.Combobox(
            grid2,
            textvariable=self.var_cooldown_mode,
            values=["adaptive", "fixed_batch"],
            state="readonly",
            width=14,
        )
        cb_cooldown.grid(row=0, column=1, columnspan=3, sticky=tk.W, padx=6)
        cb_cooldown.bind("<MouseWheel>", self._on_settings_mousewheel)

        cd_hint = ttk.Label(
            grid2,
            text="adaptive = 连续不加分触发冷却 / fixed_batch = 固定每批次数后冷却",
            foreground="#666666",
            wraplength=self._px(620),
            justify=tk.LEFT,
        )
        cd_hint.grid(row=1, column=0, columnspan=4, sticky=tk.W, pady=(0, 4))
        self._settings_wrap_labels.append(cd_hint)

        ttk.Label(grid2, text="自动休眠时长 (分钟):").grid(row=2, column=0, sticky=tk.W, pady=3)
        self.var_cd_min = tk.StringVar()
        self.var_cd_max = tk.StringVar()
        ttk.Entry(grid2, textvariable=self.var_cd_min, width=6).grid(row=2, column=1, sticky=tk.W, padx=6)
        ttk.Label(grid2, text="至").grid(row=2, column=2, sticky=tk.W)
        ttk.Entry(grid2, textvariable=self.var_cd_max, width=6).grid(row=2, column=3, sticky=tk.W, padx=6)

        ttk.Label(grid2, text="连续不加分阈值 / 固定每批次数:").grid(row=3, column=0, sticky=tk.W, pady=3)
        self.var_stagnant = tk.StringVar()
        self.var_batch_size = tk.StringVar()
        ttk.Entry(grid2, textvariable=self.var_stagnant, width=6).grid(row=3, column=1, sticky=tk.W, padx=6)
        ttk.Label(grid2, text="/").grid(row=3, column=2, sticky=tk.W)
        ttk.Entry(grid2, textvariable=self.var_batch_size, width=6).grid(row=3, column=3, sticky=tk.W, padx=6)

        ttk.Label(grid2, text="PC 搜索间隔 (秒):").grid(row=4, column=0, sticky=tk.W, pady=3)
        self.var_s_min = tk.StringVar()
        self.var_s_max = tk.StringVar()
        ttk.Entry(grid2, textvariable=self.var_s_min, width=6).grid(row=4, column=1, sticky=tk.W, padx=6)
        ttk.Label(grid2, text="至").grid(row=4, column=2, sticky=tk.W)
        ttk.Entry(grid2, textvariable=self.var_s_max, width=6).grid(row=4, column=3, sticky=tk.W, padx=6)

        ttk.Label(grid2, text="随机点击结果概率 (0–1):").grid(row=5, column=0, sticky=tk.W, pady=3)
        self.var_click_prob = tk.StringVar()
        ttk.Entry(grid2, textvariable=self.var_click_prob, width=8).grid(row=5, column=1, sticky=tk.W, padx=6)

        # Group 3: Schedule & Autostart
        g3 = ttk.LabelFrame(inner, text="每日随机窗口定时与系统托盘", padding=8)
        g3.pack(fill=tk.X, pady=(0, 8))

        self.var_sched_enabled = tk.BooleanVar()
        self.var_catchup_enabled = tk.BooleanVar()
        self.var_autostart = tk.BooleanVar()
        self.var_minimize_close = tk.BooleanVar()
        self.var_topmost = tk.BooleanVar()
        self.var_exit_after_run = tk.BooleanVar()
        self.var_auto_check_update = tk.BooleanVar()

        row_s1 = ttk.Frame(g3)
        row_s1.pack(fill=tk.X, pady=2)
        ttk.Checkbutton(row_s1, text="开启每日随机窗口自动运行", variable=self.var_sched_enabled).pack(side=tk.LEFT, padx=(0, 12))
        ttk.Label(row_s1, text="窗口:").pack(side=tk.LEFT)
        self.var_win_start = tk.StringVar()
        self.var_win_end = tk.StringVar()
        ttk.Entry(row_s1, textvariable=self.var_win_start, width=6).pack(side=tk.LEFT, padx=4)
        ttk.Label(row_s1, text="–").pack(side=tk.LEFT)
        ttk.Entry(row_s1, textvariable=self.var_win_end, width=6).pack(side=tk.LEFT, padx=4)

        row_s2 = ttk.Frame(g3)
        row_s2.pack(fill=tk.X, pady=2)
        ttk.Checkbutton(row_s2, text="晚于窗口开机时延迟自动补跑 (分钟):", variable=self.var_catchup_enabled).pack(side=tk.LEFT)
        self.var_catchup_delay = tk.StringVar()
        ttk.Entry(row_s2, textvariable=self.var_catchup_delay, width=5).pack(side=tk.LEFT, padx=6)

        grid_s_opts = ttk.Frame(g3)
        grid_s_opts.pack(fill=tk.X, pady=(4, 0))
        ttk.Checkbutton(grid_s_opts, text="开机自启（静默最小化到托盘）", variable=self.var_autostart).grid(
            row=0, column=0, sticky=tk.W, padx=(0, 16), pady=2
        )
        ttk.Checkbutton(grid_s_opts, text="点关闭按钮时隐藏到托盘", variable=self.var_minimize_close).grid(
            row=0, column=1, sticky=tk.W, pady=2
        )
        ttk.Checkbutton(grid_s_opts, text="运行完退出软件（完成后自动退出）", variable=self.var_exit_after_run).grid(
            row=1, column=0, sticky=tk.W, padx=(0, 16), pady=2
        )
        ttk.Checkbutton(grid_s_opts, text="启动时自动检查更新", variable=self.var_auto_check_update).grid(
            row=1, column=1, sticky=tk.W, pady=2
        )
        ttk.Checkbutton(grid_s_opts, text="窗口置顶", variable=self.var_topmost).grid(
            row=2, column=0, sticky=tk.W, pady=2
        )

        row_s5 = ttk.Frame(g3)
        row_s5.pack(fill=tk.X, pady=(6, 2))
        ttk.Label(row_s5, text="日志总容量上限 (MB):").pack(side=tk.LEFT)
        self.var_log_max_mb = tk.StringVar()
        cb_log_mb = ttk.Combobox(
            row_s5,
            textvariable=self.var_log_max_mb,
            values=["2", "5", "10", "20", "50", "100"],
            width=8,
        )
        cb_log_mb.pack(side=tk.LEFT, padx=(6, 0))
        cb_log_mb.bind("<MouseWheel>", self._on_settings_mousewheel)
        _add_hint(g3, "可下拉选择或手动输入 1–500 MB，超出上限后自动滚动清理旧日志", pady=(0, 2))

        # Group 4: Browser, Network, Custom Keywords
        g4 = ttk.LabelFrame(inner, text="Edge 路径、国内直连与自定义搜索词", padding=8)
        g4.pack(fill=tk.X, pady=(0, 8))

        row_b = ttk.Frame(g4)
        row_b.pack(fill=tk.X, pady=2)
        ttk.Label(row_b, text="Edge 路径 (留空自动检测):").pack(side=tk.LEFT)
        self.var_edge_path = tk.StringVar()
        ttk.Entry(row_b, textvariable=self.var_edge_path, width=18).pack(side=tk.LEFT, padx=6, fill=tk.X, expand=True)
        ttk.Button(row_b, text="浏览...", command=self._browse_edge).pack(side=tk.LEFT)

        row_wm = ttk.Frame(g4)
        row_wm.pack(fill=tk.X, pady=(6, 2))
        ttk.Label(row_wm, text="Edge 窗口模式:").pack(side=tk.LEFT)
        self.var_edge_window_mode = tk.StringVar()
        cb_edge_mode = ttk.Combobox(
            row_wm,
            textvariable=self.var_edge_window_mode,
            values=["minimized", "small_corner", "normal"],
            state="readonly",
            width=14,
        )
        cb_edge_mode.pack(side=tk.LEFT, padx=(6, 0))
        cb_edge_mode.bind("<MouseWheel>", self._on_settings_mousewheel)
        _add_hint(g4, "minimized = 最小化后台不抢焦点 / small_corner = 右下角小窗 / normal = 正常大窗", pady=(0, 4))

        self.var_bypass_proxy = tk.BooleanVar()
        ttk.Checkbutton(
            g4,
            text="强制国内直连（Edge 与热词/移动端接口绕过系统代理）",
            variable=self.var_bypass_proxy,
        ).pack(anchor=tk.W, pady=(2, 4))

        row_upd = ttk.Frame(g4)
        row_upd.pack(fill=tk.X, pady=(2, 2))
        ttk.Label(row_upd, text="更新镜像/代理 (可选，留空自动):").pack(side=tk.LEFT)
        self.var_update_mirror = tk.StringVar()
        ttk.Entry(row_upd, textvariable=self.var_update_mirror, width=18).pack(
            side=tk.LEFT, padx=(6, 0), fill=tk.X, expand=True
        )
        _add_hint(g4, "示例：https://gh-proxy.com/ 或 http://127.0.0.1:7890（直连 GitHub 畅通可留空）", pady=(0, 6))

        kw_lbl = ttk.Label(
            g4,
            text="自定义优先搜索词（每行一个，留空则完全使用多源热词+本地词库）:",
            wraplength=self._px(620),
            justify=tk.LEFT,
        )
        kw_lbl.pack(anchor=tk.W, fill=tk.X)
        self._settings_wrap_labels.append(kw_lbl)
        self.custom_kw_text = tk.Text(g4, height=4, width=20, wrap=tk.WORD)
        self.custom_kw_text.pack(fill=tk.X, pady=(4, 0))

    def _on_settings_mousewheel(self, event: tk.Event) -> str | None:
        """Scroll settings canvas when wheeling anywhere inside the Settings tab."""
        canvas = getattr(self, "_settings_canvas", None)
        if canvas is None:
            return None
        try:
            if self.notebook.select() != str(self.settings_tab):
                return None
            target = self.root.winfo_containing(event.x_root, event.y_root) or event.widget
        except tk.TclError:
            return None
        if target is None:
            return None

        settings_prefix = str(self.settings_tab)
        target_str = str(target)
        if target_str != settings_prefix and not target_str.startswith(settings_prefix + "."):
            return None

        # Let custom keywords Text scroll itself only when its content actually overflows
        if target is self.custom_kw_text:
            try:
                if self.custom_kw_text.yview() != (0.0, 1.0):
                    return None
            except tk.TclError:
                return None

        bbox = canvas.bbox("all")
        if not bbox or (bbox[3] - bbox[1]) <= canvas.winfo_height():
            return "break" if isinstance(target, ttk.Combobox) else None

        delta = getattr(event, "delta", 0)
        if delta:
            units = -int(delta / 120)
            if units == 0:
                units = -1 if delta > 0 else 1
            canvas.yview_scroll(units, "units")
            return "break"
        return None

    # ---------- Config Sync ----------

    def _load_config_into_widgets(self) -> None:
        c = self.config
        self.var_enable_pc.set(c.enable_pc_search)
        self.var_enable_daily_set.set(c.enable_daily_set)
        self.var_enable_more_act.set(c.enable_more_activities)
        self.var_enable_desktop_rewards.set(c.enable_desktop_rewards)
        self.var_enable_edge_30min.set(c.enable_edge_browse_30min)
        self.var_enable_instant_win.set(c.enable_instant_win)
        self.var_enable_checkin.set(c.enable_mobile_checkin)
        self.var_enable_read.set(c.enable_mobile_read)
        self.var_pc_override.set(str(c.pc_target_points_override))
        self.var_read_target.set(str(c.mobile_read_target_count))
        self.var_edge_browse_min.set(str(c.edge_browse_target_minutes))
        self.var_random_slack.set(c.random_slack_enabled)

        self.var_cooldown_mode.set(c.cooldown_mode)
        self.var_cd_min.set(str(c.cooldown_min_minutes))
        self.var_cd_max.set(str(c.cooldown_max_minutes))
        self.var_stagnant.set(str(c.stagnant_threshold))
        self.var_batch_size.set(str(c.fixed_batch_size))
        self.var_s_min.set(str(c.search_delay_min_sec))
        self.var_s_max.set(str(c.search_delay_max_sec))
        self.var_click_prob.set(str(c.click_result_probability))

        self.var_sched_enabled.set(c.schedule_enabled)
        self.var_win_start.set(c.schedule_window_start)
        self.var_win_end.set(c.schedule_window_end)
        self.var_catchup_enabled.set(c.schedule_catchup_enabled)
        self.var_catchup_delay.set(str(c.schedule_catchup_delay_min))
        self.var_autostart.set(c.autostart_enabled)
        self.var_minimize_close.set(c.minimize_to_tray_on_close)
        self.var_topmost.set(c.topmost)
        self.var_exit_after_run.set(c.exit_after_run)
        self.var_auto_check_update.set(c.auto_check_update)
        self.var_log_max_mb.set(str(c.log_max_total_mb))

        self.var_edge_path.set(c.edge_path)
        self.var_edge_window_mode.set(c.edge_window_mode)
        self.var_bypass_proxy.set(c.bypass_proxy)
        self.var_update_mirror.set(c.update_mirror_url)
        self.custom_kw_text.delete("1.0", tk.END)
        if c.custom_keywords:
            self.custom_kw_text.insert("1.0", "\n".join(c.custom_keywords))

    def _save_settings_clicked(self) -> None:
        try:
            from dataclasses import replace

            new_cfg = replace(self.config)
            new_cfg.enable_pc_search = self.var_enable_pc.get()
            new_cfg.enable_daily_set = self.var_enable_daily_set.get()
            new_cfg.enable_more_activities = self.var_enable_more_act.get()
            new_cfg.enable_desktop_rewards = self.var_enable_desktop_rewards.get()
            new_cfg.enable_edge_browse_30min = self.var_enable_edge_30min.get()
            new_cfg.enable_instant_win = self.var_enable_instant_win.get()
            new_cfg.enable_mobile_checkin = self.var_enable_checkin.get()
            new_cfg.enable_mobile_read = self.var_enable_read.get()
            new_cfg.pc_target_points_override = int(self.var_pc_override.get().strip() or "0")
            new_cfg.mobile_read_target_count = int(self.var_read_target.get().strip() or "10")
            new_cfg.edge_browse_target_minutes = int(self.var_edge_browse_min.get().strip() or "30")
            new_cfg.random_slack_enabled = self.var_random_slack.get()

            new_cfg.cooldown_mode = self.var_cooldown_mode.get().strip() or "adaptive"
            new_cfg.cooldown_min_minutes = int(self.var_cd_min.get().strip() or "5")
            new_cfg.cooldown_max_minutes = int(self.var_cd_max.get().strip() or "8")
            new_cfg.stagnant_threshold = int(self.var_stagnant.get().strip() or "2")
            new_cfg.fixed_batch_size = int(self.var_batch_size.get().strip() or "4")
            new_cfg.search_delay_min_sec = int(self.var_s_min.get().strip() or "12")
            new_cfg.search_delay_max_sec = int(self.var_s_max.get().strip() or "25")
            new_cfg.click_result_probability = float(self.var_click_prob.get().strip() or "0.35")

            new_cfg.schedule_enabled = self.var_sched_enabled.get()
            new_cfg.schedule_window_start = self.var_win_start.get().strip() or "09:00"
            new_cfg.schedule_window_end = self.var_win_end.get().strip() or "11:30"
            new_cfg.schedule_catchup_enabled = self.var_catchup_enabled.get()
            new_cfg.schedule_catchup_delay_min = int(self.var_catchup_delay.get().strip() or "3")
            new_cfg.autostart_enabled = self.var_autostart.get()
            new_cfg.minimize_to_tray_on_close = self.var_minimize_close.get()
            new_cfg.topmost = self.var_topmost.get()
            new_cfg.exit_after_run = self.var_exit_after_run.get()
            new_cfg.auto_check_update = self.var_auto_check_update.get()
            new_cfg.log_max_total_mb = int(self.var_log_max_mb.get().strip() or "10")

            new_cfg.edge_path = self.var_edge_path.get().strip()
            new_cfg.edge_window_mode = self.var_edge_window_mode.get().strip() or "minimized"
            new_cfg.bypass_proxy = self.var_bypass_proxy.get()
            new_cfg.update_mirror_url = self.var_update_mirror.get().strip()
            raw_kw = self.custom_kw_text.get("1.0", tk.END).splitlines()
            new_cfg.custom_keywords = [line.strip() for line in raw_kw if line.strip()]

            new_cfg.validate()
            if new_cfg.schedule_window_start > new_cfg.schedule_window_end:
                messagebox.showerror(
                    "时间窗口无效",
                    f"定时窗口开始时间 ({new_cfg.schedule_window_start}) 不能晚于结束时间 ({new_cfg.schedule_window_end})。",
                )
                return

            prev_mode = self.config.edge_window_mode
            prev_edge_30m = self.config.enable_edge_browse_30min
            save_config(new_cfg)
            self.config = new_cfg
            set_autostart(new_cfg.autostart_enabled)
            self.root.attributes("-topmost", new_cfg.topmost)
            if not new_cfg.exit_after_run:
                self._cancel_auto_exit()
            freed_log_bytes = apply_log_size_limit(self.logger, new_cfg.log_max_total_mb)
            if freed_log_bytes > 0:
                self.logger.info(
                    "已按新日志上限 (%d MB) 清理超额历史日志 %.2f MB。",
                    new_cfg.log_max_total_mb,
                    freed_log_bytes / (1024 * 1024),
                )
            if new_cfg.edge_window_mode != prev_mode or new_cfg.enable_edge_browse_30min != prev_edge_30m:
                self.orchestrator.apply_live_window_mode(new_cfg.edge_window_mode)
            self._load_config_into_widgets()
            self.scheduler.recompute_plan()
            self.logger.info("配置已保存并生效。")
            messagebox.showinfo("保存成功", "配置已保存并立即生效。")
        except Exception as exc:
            messagebox.showerror("配置无效", f"请检查输入的数字或时间格式：{exc}")

    def _reset_settings_clicked(self) -> None:
        if not messagebox.askyesno("确认重置", "确定要恢复全部参数为默认配置吗？"):
            return
        self.config = AppConfig()
        save_config(self.config)
        set_autostart(False)
        self.root.attributes("-topmost", self.config.topmost)
        self._cancel_auto_exit()
        apply_log_size_limit(self.logger, self.config.log_max_total_mb)
        self._load_config_into_widgets()
        self.scheduler.recompute_plan()
        self.logger.info("已恢复默认配置。")

    def _browse_edge(self) -> None:
        selected = filedialog.askopenfilename(
            title="选择 Microsoft Edge 可执行文件 (msedge.exe)",
            filetypes=[("可执行文件", "*.exe"), ("所有文件", "*.*")],
        )
        if selected:
            self.var_edge_path.set(selected)

    # ---------- Actions & State Binding ----------

    def _on_start_clicked(self) -> None:
        self._cancel_auto_exit()
        if self.orchestrator.start():
            self.logger.info("已触发手动启动任务。")

    def _on_pause_clicked(self) -> None:
        paused = self.orchestrator.toggle_pause()
        self.pause_btn.config(text="继续" if paused else "暂停")

    def _on_stop_clicked(self) -> None:
        self.orchestrator.stop()

    def _on_manual_login_clicked(self) -> None:
        self.orchestrator.open_manual_login_browser_async()

    def _on_oauth_clicked(self) -> None:
        self.logger.info("正在打开微软移动端 OAuth 授权页面...")

        def _done(ok: bool, msg: str) -> None:
            self._post_ui(
                lambda: messagebox.showinfo("OAuth 授权", msg)
                if ok
                else messagebox.showwarning("OAuth 授权", msg)
            )

        self.orchestrator.run_oauth_authorization_async(on_done=_done)

    def _apply_snapshot(self, s: TaskSnapshot) -> None:
        status_map = {
            "IDLE": ("状态：空闲", "#0078D4"),
            "RUNNING": ("状态：运行中", "#107C10"),
            "COOLDOWN": ("状态：冷却休眠中", "#C76A00"),
            "PAUSED": ("状态：已暂停", "#7A7574"),
            "WAITING_USER": ("状态：等待人工处理", "#B00020"),
            "COMPLETED": ("状态：今日已完成", "#107C10"),
            "ERROR": ("状态：运行异常", "#B00020"),
        }
        badge_text, color = status_map.get(s.status, (f"状态：{s.status}", "#333333"))
        self.status_badge_var.set(badge_text)
        self.status_badge_label.config(foreground=color)
        self.detail_var.set(s.status_detail)
        self.balance_var.set(f"当前总积分：{s.total_balance}" if s.total_balance > 0 else "")

        pc_target = max(1, s.pc_target_points)
        self.pc_prog_text.set(
            f"{s.pc_points} / {s.pc_target_points} 分 (上限 {s.pc_max_points} · 已搜 {s.pc_searches_done} 次)"
        )
        self.pc_progressbar.config(maximum=pc_target, value=min(s.pc_points, pc_target))

        edge_target_sec = max(60, s.edge_browse_target_seconds or (self.config.edge_browse_target_minutes * 60))
        edge_target_min = max(1, edge_target_sec // 60)
        edge_done_min, edge_done_rem = divmod(max(0, s.edge_browse_seconds), 60)
        official_suffix = f" · 官方计 {s.edge_official_minutes} 分" if s.edge_official_minutes > 0 else " · 官方计 0 分"
        if not self.config.enable_edge_browse_30min:
            self.edge_browse_text.set("状态：已关闭（可在参数设置开启）")
            self.edge_browse_label.config(foreground="#888888")
            self.edge_browse_progressbar.config(maximum=edge_target_sec, value=0)
        elif s.edge_browse_done:
            shown_min = max(edge_done_min, edge_target_min)
            self.edge_browse_text.set(f"已完成 ✓ ({shown_min}/{edge_target_min} 分钟{official_suffix})")
            self.edge_browse_label.config(foreground="#107C10")
            self.edge_browse_progressbar.config(maximum=edge_target_sec, value=edge_target_sec)
        else:
            self.edge_browse_text.set(
                f"已运行：{edge_done_min}分{edge_done_rem:02d}秒 / {edge_target_min}分{official_suffix}"
            )
            self.edge_browse_label.config(foreground="#333333")
            self.edge_browse_progressbar.config(maximum=edge_target_sec, value=min(s.edge_browse_seconds, edge_target_sec))

        combined_pts = s.daily_set_points + s.more_act_points
        combined_max = max(1, s.daily_set_max_points + s.more_act_max_points)
        if s.more_act_total > 0:
            self.daily_set_text.set(
                f"每日集 {s.daily_set_done}/{s.daily_set_total}({s.daily_set_points}分) · "
                f"活动 {s.more_act_done}/{s.more_act_total}({s.more_act_points}分)"
            )
        else:
            self.daily_set_text.set(
                f"每日集 {s.daily_set_done}/{s.daily_set_total}({s.daily_set_points}/{s.daily_set_max_points}分)"
            )
        self.daily_set_progressbar.config(maximum=combined_max, value=min(combined_pts, combined_max))

        if not self.config.enable_desktop_rewards:
            self.extra_tasks_text.set("桌面任务：已关闭")
            self.extra_tasks_label.config(foreground="#888888")
        elif s.desktop_rewards_done:
            self.extra_tasks_text.set("桌面任务：已完成 ✓")
            self.extra_tasks_label.config(foreground="#107C10")
        else:
            self.extra_tasks_text.set("桌面任务：待执行")
            self.extra_tasks_label.config(foreground="#555555")

        if not self.config.enable_instant_win:
            self.instant_win_text.set("免费抽奖：已关闭")
            self.instant_win_label.config(foreground="#888888")
        elif s.instant_win_won:
            self.instant_win_text.set("免费抽奖：🎉 已中奖！请及时领奖")
            self.instant_win_label.config(foreground="#C75000")
        elif s.instant_win_done:
            self.instant_win_text.set("免费抽奖：已完成 ✓")
            self.instant_win_label.config(foreground="#107C10")
        else:
            self.instant_win_text.set("免费抽奖：待执行")
            self.instant_win_label.config(foreground="#555555")

        if s.mobile_checkin_done:
            streak_txt = f" (连续 {s.mobile_checkin_streak} 天)" if s.mobile_checkin_streak > 0 else ""
            self.checkin_text.set(f"状态：已完成 ✓{streak_txt}")
        else:
            self.checkin_text.set("状态：未完成")
        self.checkin_label.config(foreground="#107C10" if s.mobile_checkin_done else "#555555")
        self.oauth_state_text.set("OAuth：已授权 ✓" if s.oauth_connected else "OAuth：未授权")

        read_max = max(1, s.mobile_read_max_points)
        self.read_prog_text.set(
            f"{s.mobile_read_count} / {s.mobile_read_max_count} 次 ({s.mobile_read_points} / {s.mobile_read_max_points} 分)"
        )
        self.read_progressbar.config(maximum=read_max, value=min(s.mobile_read_points, read_max))

        # Button enablement
        running = s.status in ("RUNNING", "COOLDOWN", "PAUSED", "WAITING_USER")
        self.start_btn.config(state=tk.DISABLED if running else tk.NORMAL)
        self.pause_btn.config(
            state=tk.NORMAL if s.status in ("RUNNING", "COOLDOWN", "PAUSED") else tk.DISABLED,
            text="继续" if s.status == "PAUSED" else "暂停",
        )
        self.stop_btn.config(state=tk.NORMAL if running else tk.DISABLED)

        # Intervention banner
        if s.status == "WAITING_USER" and s.intervention_message:
            self.intervention_msg_var.set(s.intervention_message)
            if not self.intervention_frame.winfo_ismapped():
                self.intervention_frame.pack(fill=tk.X, pady=(0, 8), before=self._action_bar)
        else:
            if self.intervention_frame.winfo_ismapped():
                self.intervention_frame.pack_forget()

        if s.status == "COMPLETED":
            self.schedule_status_var.set("今日任务已完成")

        # Update tray tooltip
        if self._tray_icon is not None:
            try:
                self._tray_icon.set_tooltip(f"Bing Rewards 助手 - {badge_text}")
            except Exception:
                pass

    def _drain_log_queue(self) -> None:
        if self._exiting:
            return
        new_batch: list[tuple[str, str]] = []
        while True:
            try:
                level, line = self._log_queue.get_nowait()
            except queue.Empty:
                break
            new_batch.append((level, line))

        if new_batch:
            self.log_text.config(state=tk.NORMAL)
            for level, line in new_batch:
                tag = level if level in ("WARNING", "ERROR") else ""
                if tag:
                    self.log_text.insert(tk.END, line + "\n", tag)
                else:
                    self.log_text.insert(tk.END, line + "\n")
            # Trim old lines to keep memory & UI snappy during long tray sessions
            line_count = int(self.log_text.index("end-1c").split(".")[0])
            if line_count > MAX_LOG_LINES_IN_UI:
                self.log_text.delete("1.0", f"{line_count - MAX_LOG_LINES_IN_UI}.0")
            self.log_text.see(tk.END)
            self.log_text.config(state=tk.DISABLED)

            # Live-append into Log Center only when the Log Center tab is actually active
            try:
                log_center_active = self.notebook.select() == str(self.log_center_tab)
            except tk.TclError:
                log_center_active = False
            if log_center_active and self.var_log_file.get() == LOG_FILE_PATH.name:
                sel_level = self.var_log_level.get() or "ALL"
                kw = self.var_log_keyword.get().strip()
                kw_low = kw.lower()
                matched = [
                    (lv, ln)
                    for lv, ln in new_batch
                    if (sel_level == "ALL" or lv == sel_level)
                    and (not kw_low or kw_low in ln.lower())
                ]
                if matched:
                    self._log_center_lines.extend(matched)
                    if len(self._log_center_lines) > MAX_LOG_LINES_IN_CENTER:
                        self._log_center_lines = self._log_center_lines[-MAX_LOG_LINES_IN_CENTER:]
                    self.log_center_text.config(state=tk.NORMAL)
                    insert_start = self.log_center_text.index("end-1c")
                    for lv, ln in matched:
                        tag = lv if lv in ("WARNING", "ERROR", "CRITICAL") else ""
                        if tag:
                            self.log_center_text.insert(tk.END, ln + "\n", tag)
                        else:
                            self.log_center_text.insert(tk.END, ln + "\n")
                    center_lines = int(self.log_center_text.index("end-1c").split(".")[0])
                    if center_lines > MAX_LOG_LINES_IN_CENTER:
                        self.log_center_text.delete("1.0", f"{center_lines - MAX_LOG_LINES_IN_CENTER}.0")
                        if kw:
                            self._highlight_keyword_in_log_center(kw)
                    elif kw:
                        start = insert_start
                        while True:
                            pos = self.log_center_text.search(kw, start, stopindex=tk.END, nocase=True)
                            if not pos:
                                break
                            end = f"{pos}+{len(kw)}c"
                            self.log_center_text.tag_add("MATCH", pos, end)
                            start = end
                    if self.var_log_autoscroll.get():
                        self.log_center_text.see(tk.END)
                    self.log_center_text.config(state=tk.DISABLED)
                    self.log_center_count_var.set(
                        f"共 {len(self._log_center_lines)} 行 ({LOG_FILE_PATH.name})"
                    )

        self.root.after(150, self._drain_log_queue)

    # ---------- System Tray ----------

    def _start_tray(self) -> None:
        self._tray_icon = WindowsTrayIcon(
            title="Bing Rewards 自动化助手",
            on_show=lambda: self._post_ui(self._show_window),
            on_start=lambda: self._post_ui(self._on_start_clicked),
            on_pause=lambda: self._post_ui(self._on_pause_clicked),
            on_exit=lambda: self._post_ui(self._exit_app),
            logger=self.logger,
            on_balloon_click=lambda: self._post_ui(self._on_tray_balloon_clicked),
        )
        self._tray_icon.start()

    def _on_instant_win_prize_from_thread(self, prize_detail: str) -> None:
        self._post_ui(self._start_win_alert, prize_detail)

    def _start_win_alert(self, prize_detail: str) -> None:
        """Start repeating 20-second Windows notifications until user clicks notification or enters app."""
        if self._exiting:
            return
        self._cancel_auto_exit()
        self._win_alert_active = True
        self._win_alert_detail = (prize_detail or "检测到每日免费即时抽奖中奖，请及时前往领奖！").strip()
        self._win_alert_count = 0
        self.win_alert_msg_var.set(f"恭喜！每日免费即时抽奖中奖：{self._win_alert_detail}")
        if not self.win_alert_frame.winfo_ismapped():
            self.win_alert_frame.pack(fill=tk.X, pady=(0, 8), before=self._action_bar)
        if self._win_alert_after_id is not None:
            try:
                self.root.after_cancel(self._win_alert_after_id)
            except Exception:
                pass
            self._win_alert_after_id = None
        self._fire_win_alert_tick()

    def _fire_win_alert_tick(self) -> None:
        self._win_alert_after_id = None
        if self._exiting or not self._win_alert_active:
            return
        self._win_alert_count += 1
        msg = f"{self._win_alert_detail[:170]}\n点击通知或进入脚本窗口即可停止提醒（第 {self._win_alert_count} 次）。"
        if self._tray_icon is not None:
            try:
                self._tray_icon.notify(msg[:240], "🎉 恭喜！必应每日抽奖中奖了！", urgent=True)
            except Exception:
                pass
        try:
            self._win_alert_after_id = self.root.after(WIN_ALERT_INTERVAL_MS, self._fire_win_alert_tick)
        except tk.TclError:
            pass

    def _acknowledge_win_alert(self, reason: str = "") -> None:
        """Stop the 20-second repeating winning notification once user enters app or clicks notification."""
        if not self._win_alert_active:
            return
        self._win_alert_active = False
        if self._win_alert_after_id is not None:
            try:
                self.root.after_cancel(self._win_alert_after_id)
            except Exception:
                pass
            self._win_alert_after_id = None
        self.logger.info(
            "已停止每 20 秒中奖提醒（%s，共发送 %d 次通知）。",
            reason or "用户已查看",
            self._win_alert_count,
        )

    def _on_tray_balloon_clicked(self) -> None:
        was_win_alert = self._win_alert_active
        self._acknowledge_win_alert("点击中奖通知进入")
        self._show_window()
        if was_win_alert:
            try:
                self.notebook.select(self.dashboard_tab)
            except tk.TclError:
                pass

    def _on_user_entered_app(self, _event=None) -> None:
        if self._win_alert_active:
            self._acknowledge_win_alert("直接进入脚本窗口")

    def _open_instant_win_claim_page(self) -> None:
        self._acknowledge_win_alert("点击打开领奖页面")
        try:
            webbrowser.open(REWARDS_INSTANT_WIN_URL)
        except Exception:
            pass

    def _dismiss_win_alert_banner(self) -> None:
        self._acknowledge_win_alert("手动关闭中奖提醒")
        if self.win_alert_frame.winfo_ismapped():
            self.win_alert_frame.pack_forget()

    def _reveal_window_smoothly(self, focus: bool = True) -> None:
        """Show window only after layout & first paint finish to avoid a DWM black frame flash."""
        if self._window_hicon is None:
            self._window_hicon = apply_tk_window_icon(self.root)
        hidden_for_paint = False
        try:
            self.root.attributes("-alpha", 0.0)
            hidden_for_paint = True
        except tk.TclError:
            pass
        try:
            self.root.deiconify()
            self.root.state("normal")
            self.root.update_idletasks()
            self._sync_body_host_now()
            self.root.update_idletasks()
        finally:
            if hidden_for_paint:
                try:
                    self.root.attributes("-alpha", 1.0)
                except tk.TclError:
                    pass
        self.root.lift()
        if focus:
            self.root.focus_force()

    def _show_window(self) -> None:
        self._acknowledge_win_alert("打开主窗口")
        self._reveal_window_smoothly(focus=True)
        # Automatically refresh points when restored from system tray (including after autostart)
        self.root.after(200, self._auto_refresh_points)

    def _hide_to_tray(self) -> None:
        self.root.withdraw()
        if not self._tray_notified_hide and self._tray_icon is not None:
            self._tray_notified_hide = True
            try:
                self._tray_icon.notify("助手已最小化到系统托盘，后台定时与任务将继续运行。", "Bing Rewards 助手")
            except Exception:
                pass

    def _on_window_close(self) -> None:
        if (
            self.config.minimize_to_tray_on_close
            and self._tray_icon is not None
            and self._tray_icon.is_registered()
        ):
            self._hide_to_tray()
        else:
            self._exit_app()

    def _on_check_update_clicked(self) -> None:
        if self._update_busy:
            return
        if self._latest_update_info is not None and self._latest_update_info.has_update:
            self._prompt_install_update(self._latest_update_info)
            return
        self._start_update_check(silent=False)

    def _start_update_check(self, silent: bool = False) -> None:
        if self._exiting or self._update_busy:
            return
        self._update_busy = True
        if not silent:
            self.update_btn.config(state=tk.DISABLED, text="检查更新中...")
        mirror = self.config.update_mirror_url

        def _worker() -> None:
            try:
                info = check_for_updates(current_version=APP_VERSION, mirror_or_proxy=mirror)
                self._post_ui(self._on_update_check_done, info, None, silent)
            except Exception as exc:
                self._post_ui(self._on_update_check_done, None, str(exc), silent)

        threading.Thread(target=_worker, name="UpdateChecker", daemon=True).start()

    def _on_update_check_done(
        self,
        info: UpdateInfo | None,
        error: str | None,
        silent: bool,
    ) -> None:
        self._update_busy = False
        if self._exiting:
            return
        self.update_btn.config(state=tk.NORMAL)

        if error:
            self.update_btn.config(text=f"检查更新 (v{APP_VERSION})")
            if not silent:
                self.logger.warning("检查更新失败: %s", error)
                messagebox.showwarning("检查更新失败", error)
            return

        if info is None:
            self.update_btn.config(text=f"检查更新 (v{APP_VERSION})")
            return

        self._latest_update_info = info
        if info.has_update:
            self.update_btn.config(text=f"发现新版本 v{info.latest_version}")
            self.logger.info(
                "检测到新版本 v%s（当前 v%s），点击顶部「发现新版本」按钮可一键热更新。",
                info.latest_version,
                info.current_version,
            )
            if not silent:
                self._prompt_install_update(info)
        else:
            self.update_btn.config(text=f"检查更新 (v{APP_VERSION})")
            if not silent:
                note = f"\n\n{info.release_notes}" if "尚未发布" in (info.release_notes or "") else ""
                messagebox.showinfo(
                    "已是最新版本",
                    f"当前版本 v{info.current_version} 已是最新（远端最新：v{info.latest_version}）。{note}",
                )

    def _prompt_install_update(self, info: UpdateInfo) -> None:
        if self._update_busy or self._exiting:
            return
        notes_preview = (info.release_notes or "无详细更新说明").strip()
        if len(notes_preview) > 500:
            notes_preview = notes_preview[:500].rstrip() + "..."

        if not info.download_url or not info.expected_sha256:
            if messagebox.askyesno(
                f"发现新版本 v{info.latest_version}",
                f"当前版本：v{info.current_version}\n"
                f"最新版本：v{info.latest_version}\n\n"
                f"更新说明：\n{notes_preview}\n\n"
                f"该版本未附带自动热更新包（或缺少 SHA-256 校验），是否打开 GitHub 发布页手动查看？",
            ):
                if info.release_url:
                    webbrowser.open(info.release_url)
            return

        size_kb = max(1, round(info.asset_size / 1024)) if info.asset_size > 0 else 80
        running_tip = (
            "\n⚠ 当前有任务正在运行，更新前会先安全停止并保存今日进度，重启后可继续。\n"
            if self.orchestrator.is_running()
            else ""
        )
        ok = messagebox.askyesno(
            f"发现新版本 v{info.latest_version}",
            f"当前版本：v{info.current_version}  →  最新版本：v{info.latest_version}\n"
            f"热更新包大小：约 {size_kb} KB（SHA-256 校验 · 保留全部 data 登录态）\n"
            f"{running_tip}\n"
            f"更新说明：\n{notes_preview}\n\n"
            f"是否立即下载并重启完成热更新？",
        )
        if not ok:
            return
        self._begin_download_and_apply_update(info)

    def _begin_download_and_apply_update(self, info: UpdateInfo) -> None:
        if self._update_busy or self._exiting:
            return
        self._update_busy = True
        self.update_btn.config(state=tk.DISABLED, text="正在下载更新...")
        mirror = self.config.update_mirror_url
        relaunch_args = "--minimized" if self._start_minimized else ""

        def _on_prog(done: int, total: int) -> None:
            if total > 0:
                pct = min(100, int(done * 100 / total))
                self._post_ui(lambda: self.update_btn.config(text=f"下载更新 {pct}%"))

        def _worker() -> None:
            try:
                download_and_stage_update(
                    info,
                    mirror_or_proxy=mirror,
                    relaunch_args=relaunch_args,
                    on_progress=_on_prog,
                )
                self._post_ui(self._on_update_staged_ready, info, None)
            except Exception as exc:
                self._post_ui(self._on_update_staged_ready, info, str(exc))

        threading.Thread(target=_worker, name="UpdateDownloader", daemon=True).start()

    def _on_update_staged_ready(self, info: UpdateInfo, error: str | None) -> None:
        self._update_busy = False
        if self._exiting:
            return
        if error:
            self.update_btn.config(state=tk.NORMAL, text=f"发现新版本 v{info.latest_version}")
            self.logger.error("下载/校验更新包失败: %s", error)
            messagebox.showerror("更新失败", f"下载或校验更新包失败：\n{error}")
            return

        self.logger.info("更新包 v%s 下载并校验通过，正在关闭当前实例并交由原生启动器完成替换重启...", info.latest_version)
        self.update_btn.config(state=tk.DISABLED, text="正在应用更新...")
        try:
            self.scheduler.stop()
            self.orchestrator.shutdown(timeout=5.0)
            trigger_launcher_apply_update()
            self._exit_app()
        except Exception as exc:
            self.update_btn.config(state=tk.NORMAL, text=f"发现新版本 v{info.latest_version}")
            self.logger.error("拉起启动器应用更新失败: %s", exc)
            messagebox.showerror("更新失败", f"无法启动更新应用器：{exc}")

    def _on_run_completed_from_thread(self) -> None:
        self._post_ui(self._handle_run_completed)

    def _cancel_auto_exit(self) -> None:
        if self._auto_exit_after_id is not None:
            try:
                self.root.after_cancel(self._auto_exit_after_id)
            except Exception:
                pass
            self._auto_exit_after_id = None

    def _handle_run_completed(self) -> None:
        if self._exiting or not self.config.exit_after_run:
            return
        if self._win_alert_active:
            self.logger.info("检测到每日抽奖中奖提醒尚未确认，已暂缓「运行完退出软件」，等待你查看后再退出。")
            return
        self._cancel_auto_exit()
        self.logger.info("已开启「运行完退出软件」，将在 3 秒后自动退出程序...")
        try:
            self._auto_exit_after_id = self.root.after(3000, self._execute_auto_exit)
        except tk.TclError:
            pass

    def _execute_auto_exit(self) -> None:
        self._auto_exit_after_id = None
        if self._exiting or not self.config.exit_after_run:
            return
        if self.orchestrator.is_running():
            return
        self.logger.info("任务已完成，正在自动退出软件...")
        self._exit_app()

    def _exit_app(self) -> None:
        if self._exiting:
            return
        self._exiting = True
        self._cancel_auto_exit()
        self._win_alert_active = False
        if self._win_alert_after_id is not None:
            try:
                self.root.after_cancel(self._win_alert_after_id)
            except Exception:
                pass
            self._win_alert_after_id = None
        if self._resize_after_id is not None:
            try:
                self.root.after_cancel(self._resize_after_id)
            except Exception:
                pass
            self._resize_after_id = None
        self.scheduler.stop()
        # Wait cleanly for worker to close dedicated Edge & prune caches (prevents orphan msedge.exe)
        self.orchestrator.shutdown(timeout=5.0)
        if self._tray_icon is not None:
            try:
                self._tray_icon.stop()
            except Exception:
                pass
        if self._window_hicon is not None:
            destroy_hicon(self._window_hicon)
            self._window_hicon = None
        try:
            self.root.destroy()
        except Exception:
            pass

    def run(self) -> None:
        self.root.mainloop()
