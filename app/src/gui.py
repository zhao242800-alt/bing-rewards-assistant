"""Lightweight Tkinter GUI + native Windows ctypes System Tray for Bing Rewards Assistant."""

from __future__ import annotations

import csv
from dataclasses import replace
from datetime import datetime
import logging
import os
from pathlib import Path
import queue
import re
import threading
import time
import tkinter as tk
from tkinter import filedialog, font as tkfont, messagebox, scrolledtext, ttk
from typing import Callable
import webbrowser

from .account_store import TASK_OVERRIDE_FIELDS, TASK_OVERRIDE_LABELS
from .autostart import is_autostart_enabled, migrate_legacy_autostart, set_autostart
from .config import AppConfig, save_config
from .fast_table import FastRecordTable
from .logging_setup import apply_log_size_limit, export_log_lines, list_log_files, read_and_filter_log
from .multi_manager import MultiAccountManager
from .orchestrator import RewardsOrchestrator, TaskSnapshot
from .paths import LOG_DIR, LOG_FILE_PATH
from .pc_search import REWARDS_INSTANT_WIN_URL
from .proxy_utils import mask_proxy_url, parse_proxy_url, verify_proxy_connectivity
from .scheduler import DailyScheduler, MultiAccountScheduler
from .updater import (
    UpdateInfo,
    check_for_updates,
    consume_last_updated_marker,
    download_and_stage_update,
    trigger_launcher_apply_update,
)
from .version import APP_VERSION, GITHUB_RELEASES_URL, GITHUB_REPO_URL
from .win_tray import (
    WindowsTrayIcon,
    apply_tk_window_backdrop_brush,
    apply_tk_window_icon,
    destroy_hicon,
    enable_windows_dpi_awareness,
    get_window_dpi,
    is_primary_mouse_button_down,
    set_tk_window_cloaked,
)

MAX_LOG_LINES_IN_UI = 400
MAX_LOG_LINES_IN_CENTER = 1000
WIN_ALERT_INTERVAL_MS = 20_000
SETTINGS_AUTOSAVE_DEBOUNCE_MS = 450
_HHMM_RE = re.compile(r"^(\d{1,2}):(\d{2})$")

_COOLDOWN_MODE_OPTIONS: tuple[tuple[str, str], ...] = (
    ("adaptive", "自适应（连续不加分触发）"),
    ("fixed_batch", "固定批次（按每批次数冷却）"),
)
_COOLDOWN_MODE_TO_LABEL = dict(_COOLDOWN_MODE_OPTIONS)
_COOLDOWN_MODE_FROM_LABEL = {label: key for key, label in _COOLDOWN_MODE_OPTIONS}

_MULTI_MODE_OPTIONS: tuple[tuple[str, str], ...] = (
    ("sequential", "顺序轮流"),
    ("concurrent", "同时并发"),
)
_MULTI_MODE_TO_LABEL = dict(_MULTI_MODE_OPTIONS)
_MULTI_MODE_FROM_LABEL = {label: key for key, label in _MULTI_MODE_OPTIONS}

_EDGE_WINDOW_MODE_OPTIONS: tuple[tuple[str, str], ...] = (
    ("minimized", "最小化后台"),
    ("small_corner", "右下角小窗"),
    ("normal", "正常大窗"),
)
_EDGE_WINDOW_MODE_TO_LABEL = dict(_EDGE_WINDOW_MODE_OPTIONS)
_EDGE_WINDOW_MODE_FROM_LABEL = {label: key for key, label in _EDGE_WINDOW_MODE_OPTIONS}

_LOG_LEVEL_OPTIONS: tuple[tuple[str, str], ...] = (
    ("ALL", "全部"),
    ("INFO", "信息"),
    ("WARNING", "警告"),
    ("ERROR", "错误"),
)
_LOG_LEVEL_TO_LABEL = dict(_LOG_LEVEL_OPTIONS)
_LOG_LEVEL_FROM_LABEL = {label: key for key, label in _LOG_LEVEL_OPTIONS}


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
        ]
        | None = None,
        scheduler_factory: Callable[
            [
                Callable[[], AppConfig],
                Callable[[], bool],
                Callable[[], None],
                Callable[[str], None],
            ],
            DailyScheduler,
        ]
        | None = None,
        logger: logging.Logger | None = None,
        start_minimized: bool = False,
        *,
        multi_manager_factory: Callable[..., MultiAccountManager] | None = None,
        multi_scheduler_factory: Callable[..., MultiAccountScheduler] | None = None,
    ) -> None:
        self.config = config
        self.logger = logger or logging.getLogger("bing_rewards")
        self._start_minimized = start_minimized
        self._log_queue: queue.Queue[tuple[str, str]] = queue.Queue()
        self._live_log_history: list[tuple[str, str]] = []
        self._tray_icon: WindowsTrayIcon | None = None
        self._tray_notified_hide = False
        self._exiting = False
        self._auto_exit_after_id: str | None = None
        self._win_alert_active = False
        self._win_alert_after_id: str | None = None
        self._win_alert_detail = ""
        self._win_alert_count = 0
        self._win_alert_winners: dict[str, tuple[str, str]] = {}
        self._last_auto_refresh_ts: float = 0.0
        self._update_busy = False
        self._latest_update_info: UpdateInfo | None = None
        self._resize_after_id: str | None = None
        self._pending_root_size: tuple[int, int] = (860, 640)
        self._applied_root_size: tuple[int, int] = (0, 0)
        self._root_was_unmapped: bool = False
        self._revealing_window: bool = False
        self._backdrop_brush_applied: bool = False
        self._loading_settings: bool = False
        self._settings_save_after_id: str | None = None
        self._settings_instant_vars: list[tk.Variable] = []
        self._settings_debounced_vars: list[tk.Variable] = []
        self._settings_canvas_w: int = 0
        self._settings_wrap_w: int = 0
        self._settings_inner_size: tuple[int, int] = (0, 0)
        self._settings_wrap_labels: list[ttk.Label] = []
        self._dash_wrap_w: int = 0
        self._dash_full_wrap_labels: list[ttk.Label] = []
        self._dash_card_wrap_labels: list[ttk.Label] = []
        self._dash_account_id_by_label: dict[str, str] = {}
        self._selected_account_id: str = "default"
        self.multi_manager: MultiAccountManager | None = None
        self._legacy_orchestrator: RewardsOrchestrator | None = None
        self.scheduler: DailyScheduler | MultiAccountScheduler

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
        init_w = min(self._px(880), max(self._px(640), screen_w - self._px(40)))
        init_h = min(self._px(660), max(self._px(480), screen_h - self._px(80)))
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
        self._backdrop_brush_applied = apply_tk_window_backdrop_brush(self.root)

        if multi_manager_factory is not None and multi_scheduler_factory is not None:
            self.multi_manager = multi_manager_factory(
                self.get_config,
                self._on_account_snapshot_from_thread,
                self._on_accounts_changed_from_thread,
                self._on_notify_from_thread,
                self._on_multi_instant_win_prize_from_thread,
                self._on_run_completed_from_thread,
            )
            self._selected_account_id = self.multi_manager.default_account_id()
            self.scheduler = multi_scheduler_factory(
                self.get_config,
                self.multi_manager.scheduler_targets,
                self._trigger_scheduled_account_run,
                self._on_multi_schedule_from_thread,
            )
        else:
            assert orchestrator_factory is not None and scheduler_factory is not None
            self._legacy_orchestrator = orchestrator_factory(
                self.get_config,
                self._on_snapshot_from_thread,
                self._on_notify_from_thread,
            )
            self._legacy_orchestrator.set_on_run_completed(self._on_run_completed_from_thread)
            self._legacy_orchestrator.set_on_instant_win_prize(self._on_instant_win_prize_from_thread)
            self.scheduler = scheduler_factory(
                self.get_config,
                self._legacy_orchestrator.is_running,
                self._trigger_scheduled_run,
                self._on_schedule_text_from_thread,
            )

        self._build_ui()
        self._load_config_into_widgets()
        self._refresh_account_views()
        self._apply_snapshot(self._current_snapshot())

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

    @property
    def orchestrator(self) -> RewardsOrchestrator:
        """Return currently selected account's orchestrator (or legacy single orchestrator)."""
        if self.multi_manager is not None:
            rt = self.multi_manager.get_runtime(self._selected_account_id)
            if rt is None:
                self._selected_account_id = self.multi_manager.default_account_id()
                rt = self.multi_manager.get_runtime(self._selected_account_id)
            assert rt is not None
            return rt.orchestrator
        assert self._legacy_orchestrator is not None
        return self._legacy_orchestrator

    def _is_any_running(self) -> bool:
        if self.multi_manager is not None:
            return self.multi_manager.is_any_running()
        return self.orchestrator.is_running()

    def _current_snapshot(self) -> TaskSnapshot:
        if self.multi_manager is not None:
            return self.multi_manager.get_snapshot(self._selected_account_id)
        return self.orchestrator.get_snapshot()

    def _current_effective_config(self) -> AppConfig:
        if self.multi_manager is not None:
            return self.multi_manager.get_effective_config(self._selected_account_id)
        return self.config

    def _auto_refresh_points(self, force: bool = False) -> None:
        """Auto-refresh points on app launch or restore from system tray (10s debounce)."""
        if self._exiting:
            return
        if self.multi_manager is not None:
            now = time.monotonic()
            if not force and (now - self._last_auto_refresh_ts) < 10.0:
                return
            self._last_auto_refresh_ts = now
            self.multi_manager.refresh_all_accounts_status(quiet_if_no_token=not force)
            return
        if self.orchestrator.is_running():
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

    def _on_account_snapshot_from_thread(self, account_id: str, snapshot: TaskSnapshot) -> None:
        def _apply() -> None:
            if account_id == self._selected_account_id:
                self._apply_snapshot(snapshot)
            else:
                self._update_multi_global_controls()
            self._refresh_account_views()

        self._post_ui(_apply)

    def _on_accounts_changed_from_thread(self) -> None:
        def _refresh() -> None:
            self._refresh_account_views()
            self._apply_snapshot(self._current_snapshot())
            if isinstance(self.scheduler, MultiAccountScheduler):
                self.scheduler.recompute_plan()

        self._post_ui(_refresh)

    def _on_schedule_text_from_thread(self, text: str) -> None:
        self._post_ui(lambda t=text: self.schedule_status_var.set(t))

    def _on_multi_schedule_from_thread(self, summary: str, per_account: dict[str, str]) -> None:
        def _apply() -> None:
            if self.multi_manager is not None:
                self.multi_manager.set_schedule_texts(per_account)
            self.schedule_status_var.set(summary)
            self._refresh_accounts_table()

        self._post_ui(_apply)

    def _on_notify_from_thread(self, title: str, message: str) -> None:
        if self._tray_icon is not None:
            try:
                self._tray_icon.notify(message[:240], title[:64])
            except Exception:
                pass

    def _trigger_scheduled_run(self) -> None:
        self._post_ui(self.orchestrator.start)

    def _trigger_scheduled_account_run(self, account_id: str) -> None:
        if self.multi_manager is not None:
            self._post_ui(lambda aid=account_id: self.multi_manager.enqueue_scheduled_account(aid))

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
        self._tv_rowheight = tv_rowheight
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
        self.root.bind("<Unmap>", self._on_root_unmap, add="+")
        self.root.bind("<Map>", self._on_root_map, add="+")
        self.root.bind("<FocusIn>", self._on_user_entered_app, add="+")
        self.root.bind("<Button-1>", self._on_user_entered_app, add="+")
        self.root.bind("<Key>", self._on_user_entered_app, add="+")

        pad10 = self._px(10)
        self.notebook = ttk.Notebook(self._body_host)
        self.notebook.pack(fill=tk.BOTH, expand=True, padx=pad10, pady=pad10)

        self.dashboard_tab = ttk.Frame(self.notebook, padding=pad10)
        self.accounts_tab = ttk.Frame(self.notebook, padding=pad10)
        self.log_center_tab = ttk.Frame(self.notebook, padding=pad10)
        self.settings_tab = ttk.Frame(self.notebook, padding=pad10)
        self.notebook.add(self.dashboard_tab, text=" 主控台 ")
        self.notebook.add(self.accounts_tab, text=" 账户管理 ")
        self.notebook.add(self.log_center_tab, text=" 日志中心 ")
        self.notebook.add(self.settings_tab, text=" 参数设置 ")
        self.notebook.bind("<<NotebookTabChanged>>", self._on_main_tab_changed)

        self._build_dashboard_tab()
        self._build_accounts_tab()
        self._build_log_center_tab()
        self._build_settings_tab()
        self.dashboard_tab.bind("<Configure>", self._on_dashboard_configure, add="+")

    def _on_root_unmap(self, event: tk.Event) -> None:
        if event.widget is self.root:
            self._root_was_unmapped = True

    def _on_root_map(self, event: tk.Event) -> None:
        if event.widget is not self.root or self._exiting:
            return
        if not self._backdrop_brush_applied:
            self._backdrop_brush_applied = apply_tk_window_backdrop_brush(self.root)
        if self._root_was_unmapped:
            self._root_was_unmapped = False
            # Snap inner host immediately on taskbar restore so DWM never paints an empty gap
            self._sync_body_host_now()
            try:
                self.root.update_idletasks()
            except tk.TclError:
                pass

    def _on_root_configure(self, event: tk.Event) -> None:
        if event.widget is not self.root:
            return
        w, h = int(event.width), int(event.height)
        if w < 200 or h < 200:
            return
        if self._root_was_unmapped:
            self._root_was_unmapped = False
            self._pending_root_size = (w, h)
            self._applied_root_size = (w, h)
            try:
                self._body_host.place_configure(width=w, height=h)
            except tk.TclError:
                pass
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
        top_frame = ttk.LabelFrame(self.dashboard_tab, text="运行状态与定时", padding=p8)
        top_frame.pack(fill=tk.X, pady=(0, p6))

        # Multi-account quick switcher strip
        acct_row = ttk.Frame(top_frame)
        acct_row.pack(fill=tk.X, pady=(0, p4))
        ttk.Label(acct_row, text="当前查看账户:").pack(side=tk.LEFT)
        self.var_dash_account = tk.StringVar(value="默认账户")
        self.dash_account_combo = ttk.Combobox(
            acct_row,
            textvariable=self.var_dash_account,
            state="readonly",
            width=24,
        )
        self.dash_account_combo.pack(side=tk.LEFT, padx=(p4, p8))
        self.dash_account_combo.bind("<<ComboboxSelected>>", self._on_dash_account_selected)

        self.dash_multi_summary_var = tk.StringVar(value="")
        ttk.Label(
            acct_row,
            textvariable=self.dash_multi_summary_var,
            foreground="#555555",
        ).pack(side=tk.LEFT)

        self.update_btn = ttk.Button(
            acct_row,
            text=f"检查更新 (v{APP_VERSION})",
            command=self._on_check_update_clicked,
        )
        self.update_btn.pack(side=tk.RIGHT, padx=(p8, 0))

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
        self.start_btn = ttk.Button(btn_row1, text="启动全部", command=self._on_start_clicked, width=11)
        self.start_btn.pack(side=tk.LEFT, padx=(0, 6))

        self.start_single_btn = ttk.Button(
            btn_row1, text="仅跑当前", command=self._on_start_single_clicked, width=10
        )
        self.start_single_btn.pack(side=tk.LEFT, padx=(0, 6))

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
        ttk.Button(btn_row2, text="登录当前 Edge", command=self._on_manual_login_clicked).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        ttk.Button(btn_row2, text="授权当前 OAuth", command=self._on_oauth_clicked).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        ttk.Button(btn_row2, text="刷新全部积分", command=lambda: self._auto_refresh_points(force=True)).pack(
            side=tk.LEFT, padx=(0, 6)
        )

        self.var_dash_log_scope = tk.StringVar(value="全部账户")
        scope_cb = ttk.Combobox(
            btn_row2,
            textvariable=self.var_dash_log_scope,
            values=["全部账户", "仅当前账户"],
            state="readonly",
            width=11,
        )
        scope_cb.pack(side=tk.RIGHT)
        scope_cb.bind("<<ComboboxSelected>>", lambda _e: self._rerender_dashboard_live_logs())
        ttk.Label(btn_row2, text="实时日志:").pack(side=tk.RIGHT, padx=(0, 4))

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

    def _build_accounts_tab(self) -> None:
        p4, p6, p8 = self._px(4), self._px(6), self._px(8)
        top_bar = ttk.Frame(self.accounts_tab)
        top_bar.pack(fill=tk.X, pady=(0, p6))

        row1 = ttk.Frame(top_bar)
        row1.pack(fill=tk.X, pady=(0, p4))
        ttk.Button(row1, text="新增账户", command=lambda: self._open_account_dialog(None)).pack(
            side=tk.LEFT, padx=(0, p6)
        )
        ttk.Button(row1, text="编辑账户", command=self._on_edit_selected_account).pack(
            side=tk.LEFT, padx=(0, p6)
        )
        ttk.Button(row1, text="启用 / 停用", command=self._on_toggle_selected_account_enabled).pack(
            side=tk.LEFT, padx=(0, p6)
        )
        ttk.Button(row1, text="删除账户", command=self._on_delete_selected_account).pack(
            side=tk.LEFT, padx=(0, p6)
        )

        self.accounts_mode_hint_var = tk.StringVar(value="")
        ttk.Label(row1, textvariable=self.accounts_mode_hint_var, foreground="#555555").pack(side=tk.RIGHT)

        row2 = ttk.Frame(top_bar)
        row2.pack(fill=tk.X)
        ttk.Button(row2, text="单独启动", command=self._on_start_selected_account_row).pack(
            side=tk.LEFT, padx=(0, p6)
        )
        ttk.Button(row2, text="单独停止", command=self._on_stop_selected_account_row).pack(
            side=tk.LEFT, padx=(0, p6)
        )
        ttk.Button(row2, text="登录专属 Edge", command=self._on_login_selected_account_row).pack(
            side=tk.LEFT, padx=(0, p6)
        )
        ttk.Button(row2, text="授权移动端 OAuth", command=self._on_oauth_selected_account_row).pack(
            side=tk.LEFT, padx=(0, p6)
        )
        ttk.Button(row2, text="测试代理连通性", command=self._on_test_selected_account_proxy).pack(
            side=tk.LEFT, padx=(0, p6)
        )

        table_frame = ttk.Frame(self.accounts_tab)
        table_frame.pack(fill=tk.BOTH, expand=True)
        table_frame.rowconfigure(0, weight=1)
        table_frame.columnconfigure(0, weight=1)

        cols = ("enabled", "name", "status", "points", "oauth", "proxy", "tasks", "schedule")
        self.accounts_tree = ttk.Treeview(
            table_frame, columns=cols, show="headings", selectmode="browse", height=14
        )
        headings = [
            ("enabled", "启用", 50),
            ("name", "账户名称", 110),
            ("status", "运行状态", 88),
            ("points", "积分 / 今日PC", 120),
            ("oauth", "OAuth", 68),
            ("proxy", "独立代理", 142),
            ("tasks", "任务开关", 88),
            ("schedule", "今日错峰定时", 116),
        ]
        for col_id, col_label, col_width in headings:
            self.accounts_tree.heading(col_id, text=col_label)
            self.accounts_tree.column(col_id, width=self._px(col_width), minwidth=self._px(44), anchor=tk.CENTER)

        sy = ttk.Scrollbar(table_frame, orient="vertical", command=self.accounts_tree.yview)
        sx = ttk.Scrollbar(table_frame, orient="horizontal", command=self.accounts_tree.xview)
        self.accounts_tree.configure(yscrollcommand=sy.set, xscrollcommand=sx.set)
        self.accounts_tree.grid(row=0, column=0, sticky="nsew")
        sy.grid(row=0, column=1, sticky="ns")
        sx.grid(row=1, column=0, sticky="ew")
        self.accounts_tree.tag_configure("done", foreground="#107C10")
        self.accounts_tree.tag_configure("warn", foreground="#B00020")
        self.accounts_tree.tag_configure("disabled", foreground="#888888")
        self.accounts_tree.bind("<Double-1>", lambda _e: self._on_edit_selected_account())
        self.accounts_tree.bind("<<TreeviewSelect>>", self._on_accounts_tree_selected)

        hint_lbl = ttk.Label(
            self.accounts_tab,
            text="提示：每个账户拥有完全独立的 Edge 登录目录、移动端 OAuth 令牌与每日记录；配置独立代理后连不上会自动中止该账户防止泄露真实 IP；双击行可编辑账户。",
            foreground="#666666",
            wraplength=self._px(720),
            justify=tk.LEFT,
        )
        hint_lbl.pack(anchor=tk.W, fill=tk.X, pady=(p6, 0))
        self._dash_full_wrap_labels.append(hint_lbl)

    def _build_log_center_tab(self) -> None:
        self._log_center_lines: list[tuple[str, str]] = []
        sub_nb = ttk.Notebook(self.log_center_tab)
        sub_nb.pack(fill=tk.BOTH, expand=True)
        self._log_center_sub_nb = sub_nb

        run_log_tab = ttk.Frame(sub_nb, padding=8)
        daily_rec_tab = ttk.Frame(sub_nb, padding=8)
        self._run_log_subtab = run_log_tab
        self._daily_rec_subtab = daily_rec_tab
        sub_nb.add(run_log_tab, text=" 运行日志 ")
        sub_nb.add(daily_rec_tab, text=" 每日记录 (近30天) ")
        sub_nb.bind("<<NotebookTabChanged>>", self._on_log_center_subtab_changed)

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
        self.var_log_level = tk.StringVar(value=_LOG_LEVEL_TO_LABEL["ALL"])
        level_combo = ttk.Combobox(
            bar1,
            textvariable=self.var_log_level,
            values=[label for _k, label in _LOG_LEVEL_OPTIONS],
            state="readonly",
            width=8,
        )
        level_combo.pack(side=tk.LEFT, padx=(4, 8))
        level_combo.bind("<<ComboboxSelected>>", lambda _e: self._reload_log_center_view())

        ttk.Label(bar1, text="账户:").pack(side=tk.LEFT)
        self.var_log_account = tk.StringVar(value="全部账户")
        self.log_account_combo = ttk.Combobox(
            bar1,
            textvariable=self.var_log_account,
            values=["全部账户"],
            state="readonly",
            width=12,
        )
        self.log_account_combo.pack(side=tk.LEFT, padx=(4, 8))
        self.log_account_combo.bind("<<ComboboxSelected>>", lambda _e: self._reload_log_center_view())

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

        ttk.Label(rec_bar, text="账户:").pack(side=tk.LEFT)
        self.var_daily_account = tk.StringVar(value="全部账户")
        self.daily_account_combo = ttk.Combobox(
            rec_bar,
            textvariable=self.var_daily_account,
            values=["全部账户"],
            state="readonly",
            width=12,
        )
        self.daily_account_combo.pack(side=tk.LEFT, padx=(4, 8))
        self.daily_account_combo.bind("<<ComboboxSelected>>", lambda _e: self._refresh_daily_records_table())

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

        headings = [
            ("day", "日期", 84),
            ("account", "账户", 86),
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
        scaled_cols = [(col_id, col_label, self._px(col_width)) for col_id, col_label, col_width in headings]
        self.daily_tree = FastRecordTable(
            table_frame,
            scaled_cols,
            font=("Microsoft YaHei UI", 9),
            row_height=self._tv_rowheight,
            header_height=max(self._tv_rowheight + self._px(2), self._px(26)),
            visible_rows=16,
        )
        self.daily_tree.pack(fill=tk.BOTH, expand=True)
        self.daily_tree.tag_configure("done", foreground="#107C10")

    def _on_log_center_subtab_changed(self, _event=None) -> None:
        try:
            if self.notebook.select() != str(self.log_center_tab):
                return
            sub_sel = self._log_center_sub_nb.select()
        except tk.TclError:
            return
        if sub_sel == str(self._daily_rec_subtab):
            self._refresh_daily_records_table()
        else:
            self._refresh_log_center_files()

    def _on_main_tab_changed(self, _event=None) -> None:
        selected = self.notebook.select()
        if selected != str(self.settings_tab) and self._settings_save_after_id is not None:
            self._flush_auto_save_settings(normalize_inputs=True)
        if selected == str(self.accounts_tab):
            self._refresh_accounts_table()
        elif selected == str(self.log_center_tab):
            self._refresh_account_filter_combos()
            try:
                sub_sel = self._log_center_sub_nb.select()
            except tk.TclError:
                sub_sel = str(self._run_log_subtab)
            if sub_sel == str(self._daily_rec_subtab):
                self._refresh_daily_records_table()
            else:
                self._refresh_log_center_files()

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
        raw_level = self.var_log_level.get().strip() or "ALL"
        level = _LOG_LEVEL_FROM_LABEL.get(raw_level, raw_level)
        keyword = self.var_log_keyword.get().strip()
        acc_sel = self.var_log_account.get().strip()
        acc_filter = "" if acc_sel in ("", "全部账户") else acc_sel
        lines = read_and_filter_log(
            path,
            level=level,
            keyword=keyword,
            account_filter=acc_filter,
            max_lines=MAX_LOG_LINES_IN_CENTER,
        )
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

    def _selected_daily_filter_account_id(self) -> str | None:
        if self.multi_manager is None:
            return None
        sel_name = self.var_daily_account.get().strip()
        if sel_name in ("", "全部账户"):
            return None
        for rt in self.multi_manager.list_runtimes():
            if rt.profile.name == sel_name:
                return rt.profile.id
        return None

    def _refresh_daily_records_table(self) -> None:
        if self.multi_manager is not None:
            acc_id = self._selected_daily_filter_account_id()
            records = self.multi_manager.list_daily_records(account_id=acc_id, limit_per_account=30)
        else:
            records = [
                ("default", "默认账户", rec)
                for rec in self.orchestrator.state_store.list_daily_states(limit=30)
            ]

        rows_payload: list[tuple[tuple[str, ...], tuple[str, ...]]] = []
        completed_rows = 0
        for _acc_id, acc_name, rec in records:
            if rec.completed:
                completed_rows += 1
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
                acc_name,
                "已完成 ✓" if rec.completed else "进行中/未满",
                f"{rec.pc_points}/{rec.pc_max_points} 分",
                f"{rec.pc_searches_done} 次",
                f"{rec.daily_set_done}/{rec.daily_set_total}({rec.daily_set_points}分){more_cell}",
                "已完成 ✓" if rec.desktop_rewards_done else "未执行",
                edge_cell,
                "中奖!" if rec.instant_win_won else ("已完成 ✓" if rec.instant_win_done else "未执行"),
                "已完成 ✓" if rec.mobile_checkin_done else "未完成",
                f"{rec.mobile_read_count}次 ({rec.mobile_read_points}/{rec.mobile_read_max_points}分)",
                upd_str,
            )
            tags = ("done",) if rec.completed else ()
            rows_payload.append((values, tags))

        self.daily_tree.set_rows(rows_payload)
        self.daily_summary_var.set(f"共 {len(records)} 条记录，其中已全部完成 {completed_rows} 条")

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
            if self.multi_manager is not None:
                acc_id = self._selected_daily_filter_account_id()
                records = self.multi_manager.list_daily_records(account_id=acc_id, limit_per_account=90)
            else:
                records = [
                    ("default", "默认账户", rec)
                    for rec in self.orchestrator.state_store.list_daily_states(limit=90)
                ]
            with open(dest, "w", encoding="utf-8-sig", newline="") as fh:
                writer = csv.writer(fh)
                writer.writerow(
                    ["日期", "账户", "状态", "PC积分", "PC上限", "搜索次数", "每日任务完成数", "每日任务积分", "更多活动完成数", "更多活动积分", "桌面端任务", "Edge浏览(分钟)", "Edge浏览达标", "每日免费抽奖", "抽奖结果", "移动端签到", "阅读次数", "阅读积分", "最后更新时间"]
                )
                for _acc_id, acc_name, rec in records:
                    upd_str = (
                        datetime.fromtimestamp(rec.updated_at).strftime("%Y-%m-%d %H:%M:%S")
                        if rec.updated_at > 0
                        else ""
                    )
                    writer.writerow(
                        [
                            rec.day,
                            acc_name,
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
            messagebox.showinfo("导出成功", f"已导出 {len(records)} 条记录至：\n{dest}")
        except Exception as exc:
            messagebox.showerror("导出失败", f"导出 CSV 失败：{exc}")

    def _build_settings_tab(self) -> None:
        # Pin Reset button + live auto-save status bar at bottom (no manual Save button needed)
        save_bar = ttk.Frame(self.settings_tab)
        save_bar.pack(side=tk.BOTTOM, fill=tk.X, pady=(8, 2))
        ttk.Button(save_bar, text="恢复默认配置", command=self._reset_settings_clicked, width=14).pack(
            side=tk.LEFT, padx=(0, 12)
        )
        self.settings_status_var = tk.StringVar(value="更改选项后自动保存并立即生效")
        self._settings_status_lbl = ttk.Label(
            save_bar,
            textvariable=self.settings_status_var,
            foreground="#666666",
        )
        self._settings_status_lbl.pack(side=tk.LEFT, fill=tk.X, expand=True)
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
        ttk.Label(grid1, text="PC 目标上限积分 (0为自动):").grid(row=0, column=0, sticky=tk.W, pady=3)
        self.var_pc_override = tk.StringVar()
        ttk.Entry(grid1, textvariable=self.var_pc_override, width=8).grid(row=0, column=1, sticky=tk.W, padx=(6, 8))

        ttk.Label(grid1, text="移动端阅读目标次数:").grid(row=1, column=0, sticky=tk.W, pady=3)
        self.var_read_target = tk.StringVar()
        ttk.Entry(grid1, textvariable=self.var_read_target, width=8).grid(row=1, column=1, sticky=tk.W, padx=(6, 8))

        ttk.Label(grid1, text="Edge 浏览目标 (分钟):").grid(row=2, column=0, sticky=tk.W, pady=3)
        self.var_edge_browse_min = tk.StringVar()
        ttk.Entry(grid1, textvariable=self.var_edge_browse_min, width=8).grid(row=2, column=1, sticky=tk.W, padx=(6, 8))

        self.var_random_slack = tk.BooleanVar()
        ttk.Checkbutton(
            g1,
            text="开启防风控随机留白",
            variable=self.var_random_slack,
        ).pack(anchor=tk.W, pady=(4, 0))

        # Group 2: Cooldown & Humanization
        g2 = ttk.LabelFrame(inner, text="防风控节奏与冷却休眠", padding=8)
        g2.pack(fill=tk.X, pady=(0, 8))

        grid2 = ttk.Frame(g2)
        grid2.pack(fill=tk.X)
        ttk.Label(grid2, text="冷却模式:").grid(row=0, column=0, sticky=tk.W, pady=3)
        self.var_cooldown_mode = tk.StringVar()
        cb_cooldown = ttk.Combobox(
            grid2,
            textvariable=self.var_cooldown_mode,
            values=[label for _k, label in _COOLDOWN_MODE_OPTIONS],
            state="readonly",
            width=24,
        )
        cb_cooldown.grid(row=0, column=1, columnspan=3, sticky=tk.W, padx=6)
        cb_cooldown.bind("<MouseWheel>", self._on_settings_mousewheel)

        ttk.Label(grid2, text="自动休眠时长 (分钟):").grid(row=1, column=0, sticky=tk.W, pady=3)
        self.var_cd_min = tk.StringVar()
        self.var_cd_max = tk.StringVar()
        ttk.Entry(grid2, textvariable=self.var_cd_min, width=6).grid(row=1, column=1, sticky=tk.W, padx=6)
        ttk.Label(grid2, text="至").grid(row=1, column=2, sticky=tk.W)
        ttk.Entry(grid2, textvariable=self.var_cd_max, width=6).grid(row=1, column=3, sticky=tk.W, padx=6)

        ttk.Label(grid2, text="连续不加分阈值 / 固定每批次数:").grid(row=2, column=0, sticky=tk.W, pady=3)
        self.var_stagnant = tk.StringVar()
        self.var_batch_size = tk.StringVar()
        ttk.Entry(grid2, textvariable=self.var_stagnant, width=6).grid(row=2, column=1, sticky=tk.W, padx=6)
        ttk.Label(grid2, text="/").grid(row=2, column=2, sticky=tk.W)
        ttk.Entry(grid2, textvariable=self.var_batch_size, width=6).grid(row=2, column=3, sticky=tk.W, padx=6)

        ttk.Label(grid2, text="PC 搜索间隔 (秒):").grid(row=3, column=0, sticky=tk.W, pady=3)
        self.var_s_min = tk.StringVar()
        self.var_s_max = tk.StringVar()
        ttk.Entry(grid2, textvariable=self.var_s_min, width=6).grid(row=3, column=1, sticky=tk.W, padx=6)
        ttk.Label(grid2, text="至").grid(row=3, column=2, sticky=tk.W)
        ttk.Entry(grid2, textvariable=self.var_s_max, width=6).grid(row=3, column=3, sticky=tk.W, padx=6)

        ttk.Label(grid2, text="随机点击结果概率 (0–1):").grid(row=4, column=0, sticky=tk.W, pady=3)
        self.var_click_prob = tk.StringVar()
        ttk.Entry(grid2, textvariable=self.var_click_prob, width=8).grid(row=4, column=1, sticky=tk.W, padx=6)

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
        ttk.Checkbutton(grid_s_opts, text="运行完退出软件", variable=self.var_exit_after_run).grid(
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

        # Group 3.5: Multi-Account Execution Strategy
        g_multi = ttk.LabelFrame(inner, text="多账户执行策略", padding=8)
        g_multi.pack(fill=tk.X, pady=(0, 8))

        grid_m = ttk.Frame(g_multi)
        grid_m.pack(fill=tk.X)
        ttk.Label(grid_m, text="多账户执行模式:").grid(row=0, column=0, sticky=tk.W, pady=3)
        self.var_multi_mode = tk.StringVar()
        cb_multi_mode = ttk.Combobox(
            grid_m,
            textvariable=self.var_multi_mode,
            values=[label for _k, label in _MULTI_MODE_OPTIONS],
            state="readonly",
            width=14,
        )
        cb_multi_mode.grid(row=0, column=1, columnspan=3, sticky=tk.W, padx=6)
        cb_multi_mode.bind("<MouseWheel>", self._on_settings_mousewheel)

        ttk.Label(grid_m, text="顺序切换随机间隔 (分钟):").grid(row=1, column=0, sticky=tk.W, pady=3)
        self.var_multi_gap_min = tk.StringVar()
        self.var_multi_gap_max = tk.StringVar()
        ttk.Entry(grid_m, textvariable=self.var_multi_gap_min, width=6).grid(row=1, column=1, sticky=tk.W, padx=6)
        ttk.Label(grid_m, text="至").grid(row=1, column=2, sticky=tk.W)
        ttk.Entry(grid_m, textvariable=self.var_multi_gap_max, width=6).grid(row=1, column=3, sticky=tk.W, padx=6)

        ttk.Label(grid_m, text="并发最大同时运行数:").grid(row=2, column=0, sticky=tk.W, pady=3)
        self.var_multi_max_conc = tk.StringVar()
        cb_multi_conc = ttk.Combobox(
            grid_m,
            textvariable=self.var_multi_max_conc,
            values=["2", "3", "4", "5"],
            state="readonly",
            width=8,
        )
        cb_multi_conc.grid(row=2, column=1, sticky=tk.W, padx=6)
        cb_multi_conc.bind("<MouseWheel>", self._on_settings_mousewheel)

        # Group 4: Browser, Network, Custom Keywords
        g4 = ttk.LabelFrame(inner, text="Edge 路径、国内直连与自定义搜索词", padding=8)
        g4.pack(fill=tk.X, pady=(0, 8))

        row_b = ttk.Frame(g4)
        row_b.pack(fill=tk.X, pady=2)
        ttk.Label(row_b, text="Edge 路径:").pack(side=tk.LEFT)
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
            values=[label for _k, label in _EDGE_WINDOW_MODE_OPTIONS],
            state="readonly",
            width=14,
        )
        cb_edge_mode.pack(side=tk.LEFT, padx=(6, 0))
        cb_edge_mode.bind("<MouseWheel>", self._on_settings_mousewheel)

        self.var_bypass_proxy = tk.BooleanVar()
        ttk.Checkbutton(
            g4,
            text="强制国内直连",
            variable=self.var_bypass_proxy,
        ).pack(anchor=tk.W, pady=(4, 4))

        row_upd = ttk.Frame(g4)
        row_upd.pack(fill=tk.X, pady=(2, 6))
        ttk.Label(row_upd, text="更新镜像/代理:").pack(side=tk.LEFT)
        self.var_update_mirror = tk.StringVar()
        ttk.Entry(row_upd, textvariable=self.var_update_mirror, width=18).pack(
            side=tk.LEFT, padx=(6, 0), fill=tk.X, expand=True
        )

        ttk.Label(g4, text="自定义优先搜索词（每行一个）:").pack(anchor=tk.W)
        self.custom_kw_text = tk.Text(g4, height=4, width=20, wrap=tk.WORD)
        self.custom_kw_text.pack(fill=tk.X, pady=(4, 0))

        # Group 5: Project URL
        g_proj = ttk.LabelFrame(inner, text="项目地址", padding=8)
        g_proj.pack(fill=tk.X, pady=(0, 4))
        row_proj = ttk.Frame(g_proj)
        row_proj.pack(fill=tk.X)
        ttk.Label(row_proj, text="GitHub 仓库:").pack(side=tk.LEFT)
        self.project_url_label = ttk.Label(
            row_proj,
            text=GITHUB_REPO_URL,
            foreground="#0066CC",
            cursor="hand2",
            font=("Microsoft YaHei UI", 9, "underline"),
        )
        self.project_url_label.pack(side=tk.LEFT, padx=(6, 8))
        self.project_url_label.bind("<Button-1>", lambda _e: webbrowser.open(GITHUB_REPO_URL))
        ttk.Button(
            row_proj,
            text="复制地址",
            width=9,
            command=self._copy_project_url,
        ).pack(side=tk.RIGHT)

        self._wire_settings_auto_save(inner)

    def _wire_settings_auto_save(self, settings_root: tk.Widget) -> None:
        """Bind all Settings widgets so changes auto-save immediately or after short debounce."""
        self._settings_instant_vars = [
            self.var_enable_pc,
            self.var_enable_daily_set,
            self.var_enable_more_act,
            self.var_enable_desktop_rewards,
            self.var_enable_edge_30min,
            self.var_enable_instant_win,
            self.var_enable_checkin,
            self.var_enable_read,
            self.var_random_slack,
            self.var_sched_enabled,
            self.var_catchup_enabled,
            self.var_autostart,
            self.var_minimize_close,
            self.var_topmost,
            self.var_exit_after_run,
            self.var_auto_check_update,
            self.var_bypass_proxy,
            self.var_cooldown_mode,
            self.var_multi_mode,
            self.var_multi_max_conc,
            self.var_edge_window_mode,
        ]
        self._settings_debounced_vars = [
            self.var_pc_override,
            self.var_read_target,
            self.var_edge_browse_min,
            self.var_cd_min,
            self.var_cd_max,
            self.var_stagnant,
            self.var_batch_size,
            self.var_s_min,
            self.var_s_max,
            self.var_click_prob,
            self.var_win_start,
            self.var_win_end,
            self.var_catchup_delay,
            self.var_log_max_mb,
            self.var_multi_gap_min,
            self.var_multi_gap_max,
            self.var_edge_path,
            self.var_update_mirror,
        ]

        for var in self._settings_instant_vars:
            var.trace_add("write", lambda *_a: self._schedule_auto_save_settings(immediate=True))
        for var in self._settings_debounced_vars:
            var.trace_add("write", lambda *_a: self._schedule_auto_save_settings(immediate=False))

        # Flush pending debounced edits on FocusOut / Return / Combobox selection
        def _bind_tree(widget: tk.Widget) -> None:
            if isinstance(widget, ttk.Combobox):
                widget.bind(
                    "<<ComboboxSelected>>",
                    lambda _e: self._flush_auto_save_settings(normalize_inputs=True),
                    add="+",
                )
                widget.bind(
                    "<FocusOut>",
                    lambda _e: self._flush_auto_save_settings(normalize_inputs=True),
                    add="+",
                )
                widget.bind(
                    "<Return>",
                    lambda _e: self._flush_auto_save_settings(normalize_inputs=True),
                    add="+",
                )
            elif isinstance(widget, ttk.Entry):
                widget.bind(
                    "<FocusOut>",
                    lambda _e: self._flush_auto_save_settings(normalize_inputs=True),
                    add="+",
                )
                widget.bind(
                    "<Return>",
                    lambda _e: self._flush_auto_save_settings(normalize_inputs=True),
                    add="+",
                )
            for child in widget.winfo_children():
                _bind_tree(child)

        _bind_tree(settings_root)
        self.custom_kw_text.bind(
            "<KeyRelease>",
            lambda _e: self._schedule_auto_save_settings(immediate=False),
            add="+",
        )
        self.custom_kw_text.bind(
            "<FocusOut>",
            lambda _e: self._flush_auto_save_settings(normalize_inputs=False),
            add="+",
        )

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

    def _set_settings_status(self, text: str, color: str = "#666666") -> None:
        if hasattr(self, "settings_status_var"):
            self.settings_status_var.set(text)
        if hasattr(self, "_settings_status_lbl"):
            try:
                self._settings_status_lbl.configure(foreground=color)
            except tk.TclError:
                pass

    def _load_config_into_widgets(self) -> None:
        self._loading_settings = True
        try:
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

            self.var_cooldown_mode.set(_COOLDOWN_MODE_TO_LABEL.get(c.cooldown_mode, _COOLDOWN_MODE_TO_LABEL["adaptive"]))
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
            self.var_multi_mode.set(_MULTI_MODE_TO_LABEL.get(c.multi_account_mode, _MULTI_MODE_TO_LABEL["sequential"]))
            self.var_multi_gap_min.set(str(c.multi_account_gap_min_minutes))
            self.var_multi_gap_max.set(str(c.multi_account_gap_max_minutes))
            self.var_multi_max_conc.set(str(c.multi_account_max_concurrency))

            self.var_edge_path.set(c.edge_path)
            self.var_edge_window_mode.set(_EDGE_WINDOW_MODE_TO_LABEL.get(c.edge_window_mode, _EDGE_WINDOW_MODE_TO_LABEL["minimized"]))
            self.var_bypass_proxy.set(c.bypass_proxy)
            self.var_update_mirror.set(c.update_mirror_url)
            self.custom_kw_text.delete("1.0", tk.END)
            if c.custom_keywords:
                self.custom_kw_text.insert("1.0", "\n".join(c.custom_keywords))
        finally:
            self._loading_settings = False

    def _schedule_auto_save_settings(self, *, immediate: bool) -> None:
        if self._loading_settings or self._exiting:
            return
        if self._settings_save_after_id is not None:
            try:
                self.root.after_cancel(self._settings_save_after_id)
            except tk.TclError:
                pass
            self._settings_save_after_id = None
        if immediate:
            self._apply_settings_from_widgets(normalize_inputs=True)
        else:
            self._settings_save_after_id = self.root.after(
                SETTINGS_AUTOSAVE_DEBOUNCE_MS,
                self._on_debounced_auto_save,
            )

    def _on_debounced_auto_save(self) -> None:
        self._settings_save_after_id = None
        if not self._exiting:
            self._apply_settings_from_widgets(normalize_inputs=False)

    def _flush_auto_save_settings(self, *, normalize_inputs: bool = True) -> bool:
        if self._loading_settings or self._exiting:
            return False
        if self._settings_save_after_id is not None:
            try:
                self.root.after_cancel(self._settings_save_after_id)
            except tk.TclError:
                pass
            self._settings_save_after_id = None
        return self._apply_settings_from_widgets(normalize_inputs=normalize_inputs)

    @staticmethod
    def _parse_int_field(raw: str, label: str) -> int:
        s = raw.strip()
        if not s:
            raise ValueError(f"「{label}」不能为空")
        try:
            return int(s)
        except ValueError as exc:
            raise ValueError(f"「{label}」需为整数") from exc

    @staticmethod
    def _parse_float_field(raw: str, label: str) -> float:
        s = raw.strip()
        if not s:
            raise ValueError(f"「{label}」不能为空")
        try:
            return float(s)
        except ValueError as exc:
            raise ValueError(f"「{label}」需为数字") from exc

    @staticmethod
    def _parse_hhmm_field(raw: str, label: str) -> str:
        s = raw.strip()
        m = _HHMM_RE.match(s)
        if not m:
            raise ValueError(f"「{label}」需为 HH:MM 格式")
        hh, mm = int(m.group(1)), int(m.group(2))
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            raise ValueError(f"「{label}」超出 00:00–23:59")
        return f"{hh:02d}:{mm:02d}"

    def _sync_clamped_inputs_without_focus(self, cfg: AppConfig) -> None:
        """Write clamped/normalized values back to inputs without disrupting any focused editor."""
        focused = None
        try:
            focused = self.root.focus_get()
        except tk.TclError:
            focused = None
        focused_var_name = ""
        if isinstance(focused, (ttk.Entry, ttk.Combobox)):
            try:
                focused_var_name = str(focused.cget("textvariable") or "")
            except tk.TclError:
                focused_var_name = ""

        pairs: list[tuple[tk.StringVar, str]] = [
            (self.var_pc_override, str(cfg.pc_target_points_override)),
            (self.var_read_target, str(cfg.mobile_read_target_count)),
            (self.var_edge_browse_min, str(cfg.edge_browse_target_minutes)),
            (self.var_cd_min, str(cfg.cooldown_min_minutes)),
            (self.var_cd_max, str(cfg.cooldown_max_minutes)),
            (self.var_stagnant, str(cfg.stagnant_threshold)),
            (self.var_batch_size, str(cfg.fixed_batch_size)),
            (self.var_s_min, str(cfg.search_delay_min_sec)),
            (self.var_s_max, str(cfg.search_delay_max_sec)),
            (self.var_click_prob, str(cfg.click_result_probability)),
            (self.var_win_start, cfg.schedule_window_start),
            (self.var_win_end, cfg.schedule_window_end),
            (self.var_catchup_delay, str(cfg.schedule_catchup_delay_min)),
            (self.var_log_max_mb, str(cfg.log_max_total_mb)),
            (self.var_multi_gap_min, str(cfg.multi_account_gap_min_minutes)),
            (self.var_multi_gap_max, str(cfg.multi_account_gap_max_minutes)),
            (self.var_multi_max_conc, str(cfg.multi_account_max_concurrency)),
        ]
        self._loading_settings = True
        try:
            for var, expected in pairs:
                if focused_var_name and str(var) == focused_var_name:
                    continue
                if var.get().strip() != expected:
                    var.set(expected)
        finally:
            self._loading_settings = False

    def _apply_settings_from_widgets(self, *, normalize_inputs: bool = False) -> bool:
        """Validate widgets and automatically persist & apply any changed settings."""
        if self._loading_settings or self._exiting:
            return False
        try:
            new_cfg = replace(self.config)
            new_cfg.enable_pc_search = self.var_enable_pc.get()
            new_cfg.enable_daily_set = self.var_enable_daily_set.get()
            new_cfg.enable_more_activities = self.var_enable_more_act.get()
            new_cfg.enable_desktop_rewards = self.var_enable_desktop_rewards.get()
            new_cfg.enable_edge_browse_30min = self.var_enable_edge_30min.get()
            new_cfg.enable_instant_win = self.var_enable_instant_win.get()
            new_cfg.enable_mobile_checkin = self.var_enable_checkin.get()
            new_cfg.enable_mobile_read = self.var_enable_read.get()
            new_cfg.pc_target_points_override = self._parse_int_field(self.var_pc_override.get(), "PC目标上限")
            new_cfg.mobile_read_target_count = self._parse_int_field(self.var_read_target.get(), "阅读目标次数")
            new_cfg.edge_browse_target_minutes = self._parse_int_field(self.var_edge_browse_min.get(), "Edge浏览目标")
            new_cfg.random_slack_enabled = self.var_random_slack.get()

            raw_cd_mode = self.var_cooldown_mode.get().strip()
            new_cfg.cooldown_mode = _COOLDOWN_MODE_FROM_LABEL.get(raw_cd_mode, raw_cd_mode or "adaptive")
            new_cfg.cooldown_min_minutes = self._parse_int_field(self.var_cd_min.get(), "休眠最小时长")
            new_cfg.cooldown_max_minutes = self._parse_int_field(self.var_cd_max.get(), "休眠最大时长")
            new_cfg.stagnant_threshold = self._parse_int_field(self.var_stagnant.get(), "不加分阈值")
            new_cfg.fixed_batch_size = self._parse_int_field(self.var_batch_size.get(), "固定每批次数")
            new_cfg.search_delay_min_sec = self._parse_int_field(self.var_s_min.get(), "搜索最小间隔")
            new_cfg.search_delay_max_sec = self._parse_int_field(self.var_s_max.get(), "搜索最大间隔")
            new_cfg.click_result_probability = self._parse_float_field(self.var_click_prob.get(), "随机点击概率")

            new_cfg.schedule_enabled = self.var_sched_enabled.get()
            new_cfg.schedule_window_start = self._parse_hhmm_field(self.var_win_start.get(), "定时开始时间")
            new_cfg.schedule_window_end = self._parse_hhmm_field(self.var_win_end.get(), "定时结束时间")
            new_cfg.schedule_catchup_enabled = self.var_catchup_enabled.get()
            new_cfg.schedule_catchup_delay_min = self._parse_int_field(self.var_catchup_delay.get(), "补跑延迟")
            new_cfg.autostart_enabled = self.var_autostart.get()
            new_cfg.minimize_to_tray_on_close = self.var_minimize_close.get()
            new_cfg.topmost = self.var_topmost.get()
            new_cfg.exit_after_run = self.var_exit_after_run.get()
            new_cfg.auto_check_update = self.var_auto_check_update.get()
            new_cfg.log_max_total_mb = self._parse_int_field(self.var_log_max_mb.get(), "日志容量上限")
            raw_multi_mode = self.var_multi_mode.get().strip()
            new_cfg.multi_account_mode = _MULTI_MODE_FROM_LABEL.get(raw_multi_mode, raw_multi_mode or "sequential")
            new_cfg.multi_account_gap_min_minutes = self._parse_int_field(self.var_multi_gap_min.get(), "切换最小间隔")
            new_cfg.multi_account_gap_max_minutes = self._parse_int_field(self.var_multi_gap_max.get(), "切换最大间隔")
            new_cfg.multi_account_max_concurrency = self._parse_int_field(self.var_multi_max_conc.get(), "最大并发数")

            new_cfg.edge_path = self.var_edge_path.get().strip()
            raw_edge_mode = self.var_edge_window_mode.get().strip()
            new_cfg.edge_window_mode = _EDGE_WINDOW_MODE_FROM_LABEL.get(raw_edge_mode, raw_edge_mode or "minimized")
            new_cfg.bypass_proxy = self.var_bypass_proxy.get()
            new_cfg.update_mirror_url = self.var_update_mirror.get().strip()
            raw_kw = self.custom_kw_text.get("1.0", tk.END).splitlines()
            new_cfg.custom_keywords = [line.strip() for line in raw_kw if line.strip()]

            if new_cfg.schedule_window_start > new_cfg.schedule_window_end:
                self._set_settings_status(
                    f"暂未保存：定时开始时间 ({new_cfg.schedule_window_start}) 不能晚于结束时间 ({new_cfg.schedule_window_end})",
                    "#B26A00",
                )
                return False

            new_cfg.validate()
        except ValueError as exc:
            self._set_settings_status(f"暂未保存：{exc}（修正后自动保存）", "#B26A00")
            return False

        old_cfg = self.config
        if new_cfg == old_cfg:
            if normalize_inputs:
                self._sync_clamped_inputs_without_focus(new_cfg)
            return True

        try:
            save_config(new_cfg)
        except Exception as exc:
            self._set_settings_status(f"自动保存失败：{exc}", "#C62828")
            return False

        self.config = new_cfg
        if new_cfg.autostart_enabled != old_cfg.autostart_enabled:
            set_autostart(new_cfg.autostart_enabled)
        if new_cfg.topmost != old_cfg.topmost:
            self.root.attributes("-topmost", new_cfg.topmost)
        if not new_cfg.exit_after_run and old_cfg.exit_after_run:
            self._cancel_auto_exit()
        if new_cfg.log_max_total_mb != old_cfg.log_max_total_mb:
            freed_log_bytes = apply_log_size_limit(self.logger, new_cfg.log_max_total_mb)
            if freed_log_bytes > 0:
                self.logger.info(
                    "已按新日志上限 (%d MB) 清理超额历史日志 %.2f MB。",
                    new_cfg.log_max_total_mb,
                    freed_log_bytes / (1024 * 1024),
                )
        if (
            new_cfg.edge_window_mode != old_cfg.edge_window_mode
            or new_cfg.enable_edge_browse_30min != old_cfg.enable_edge_browse_30min
        ):
            if self.multi_manager is not None:
                self.multi_manager.apply_live_window_mode(new_cfg.edge_window_mode)
            else:
                self.orchestrator.apply_live_window_mode(new_cfg.edge_window_mode)
        if self.multi_manager is not None:
            self.multi_manager.notify_config_changed()

        if normalize_inputs:
            self._sync_clamped_inputs_without_focus(new_cfg)
        self._refresh_account_views()
        self._apply_snapshot(self._current_snapshot())

        sched_changed = (
            new_cfg.schedule_enabled != old_cfg.schedule_enabled
            or new_cfg.schedule_window_start != old_cfg.schedule_window_start
            or new_cfg.schedule_window_end != old_cfg.schedule_window_end
            or new_cfg.schedule_catchup_enabled != old_cfg.schedule_catchup_enabled
            or new_cfg.schedule_catchup_delay_min != old_cfg.schedule_catchup_delay_min
        )
        if sched_changed:
            self.scheduler.recompute_plan()

        self.logger.info("配置已自动保存并生效。")
        self._set_settings_status(
            f"已自动保存并生效 ({datetime.now().strftime('%H:%M:%S')})",
            "#107C10",
        )
        return True

    def _reset_settings_clicked(self) -> None:
        if not messagebox.askyesno("确认重置", "确定要恢复全部参数为默认配置吗？"):
            return
        if self._settings_save_after_id is not None:
            try:
                self.root.after_cancel(self._settings_save_after_id)
            except tk.TclError:
                pass
            self._settings_save_after_id = None
        self.config = AppConfig()
        save_config(self.config)
        set_autostart(False)
        self.root.attributes("-topmost", self.config.topmost)
        self._cancel_auto_exit()
        apply_log_size_limit(self.logger, self.config.log_max_total_mb)
        self._load_config_into_widgets()
        if self.multi_manager is not None:
            self.multi_manager.notify_config_changed()
        self._refresh_account_views()
        self._apply_snapshot(self._current_snapshot())
        self.scheduler.recompute_plan()
        self.logger.info("已恢复默认配置。")
        self._set_settings_status(
            f"已恢复默认配置 ({datetime.now().strftime('%H:%M:%S')})",
            "#107C10",
        )

    def _browse_edge(self) -> None:
        selected = filedialog.askopenfilename(
            title="选择 Microsoft Edge 可执行文件 (msedge.exe)",
            filetypes=[("可执行文件", "*.exe"), ("所有文件", "*.*")],
        )
        if selected:
            self.var_edge_path.set(selected)
            self._flush_auto_save_settings(normalize_inputs=True)

    def _copy_project_url(self) -> None:
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(GITHUB_REPO_URL)
            self._set_settings_status("已复制项目地址到剪贴板", "#107C10")
        except tk.TclError:
            pass

    # ---------- Multi-Account UI Helpers & Dialogs ----------

    @staticmethod
    def _short_status_label(status: str) -> str:
        return {
            "IDLE": "空闲",
            "QUEUED": "排队中",
            "RUNNING": "运行中",
            "COOLDOWN": "冷却中",
            "PAUSED": "已暂停",
            "WAITING_USER": "等处理",
            "NEEDS_ATTENTION": "需处理",
            "COMPLETED": "已完成",
            "ERROR": "异常",
        }.get(status, status)

    def _refresh_account_views(self) -> None:
        self._refresh_dash_account_switcher()
        self._refresh_accounts_table()
        self._refresh_account_filter_combos()
        self._update_multi_global_controls()

    def _refresh_dash_account_switcher(self) -> None:
        if self.multi_manager is None:
            self._dash_account_id_by_label = {"默认账户": "default"}
            self.dash_account_combo.config(values=["默认账户"])
            self.var_dash_account.set("默认账户")
            self.dash_multi_summary_var.set("")
            return

        runtimes = self.multi_manager.list_runtimes()
        if not runtimes:
            return
        if not any(rt.profile.id == self._selected_account_id for rt in runtimes):
            self._selected_account_id = runtimes[0].profile.id

        labels: list[str] = []
        mapping: dict[str, str] = {}
        selected_label = ""
        enabled_cnt = 0
        running_cnt = 0
        done_cnt = 0
        warn_cnt = 0

        for rt in runtimes:
            snap = rt.orchestrator.get_snapshot()
            st_txt = "已停用" if not rt.profile.enabled else self._short_status_label(snap.status)
            label = f"{rt.profile.name} [{st_txt}]"
            labels.append(label)
            mapping[label] = rt.profile.id
            if rt.profile.id == self._selected_account_id:
                selected_label = label
            if rt.profile.enabled:
                enabled_cnt += 1
            if snap.status in ("RUNNING", "COOLDOWN", "PAUSED", "WAITING_USER", "QUEUED"):
                running_cnt += 1
            elif snap.status == "COMPLETED":
                done_cnt += 1
            elif snap.status in ("NEEDS_ATTENTION", "ERROR"):
                warn_cnt += 1

        self._dash_account_id_by_label = mapping
        self.dash_account_combo.config(values=labels)
        if selected_label:
            self.var_dash_account.set(selected_label)

        if len(runtimes) == 1:
            self.dash_multi_summary_var.set("单账户模式（可在「账户管理」新增账户）")
        else:
            warn_part = f" · 需处理 {warn_cnt}" if warn_cnt > 0 else ""
            self.dash_multi_summary_var.set(
                f"共 {len(runtimes)} 号 · 启用 {enabled_cnt} · 运行/排队 {running_cnt} · 已完 {done_cnt}{warn_part}"
            )

    def _refresh_account_filter_combos(self) -> None:
        if self.multi_manager is None:
            names = ["全部账户", "默认账户"]
        else:
            names = ["全部账户"] + [rt.profile.name for rt in self.multi_manager.list_runtimes()]
        if hasattr(self, "log_account_combo"):
            self.log_account_combo.config(values=names)
            if self.var_log_account.get() not in names:
                self.var_log_account.set("全部账户")
        if hasattr(self, "daily_account_combo"):
            self.daily_account_combo.config(values=names)
            if self.var_daily_account.get() not in names:
                self.var_daily_account.set("全部账户")

    def _refresh_accounts_table(self) -> None:
        if not hasattr(self, "accounts_tree"):
            return
        mode_txt = (
            f"并发执行 (上限 {self.config.multi_account_max_concurrency})"
            if self.config.multi_account_mode == "concurrent"
            else f"顺序轮流 (间隔 {self.config.multi_account_gap_min_minutes}~{self.config.multi_account_gap_max_minutes} 分)"
        )
        self.accounts_mode_hint_var.set(f"当前策略：{mode_txt}")

        prev_sel = self.accounts_tree.selection()
        prev_id = prev_sel[0] if prev_sel else self._selected_account_id
        for item in self.accounts_tree.get_children():
            self.accounts_tree.delete(item)

        if self.multi_manager is None:
            snap = self._current_snapshot()
            self.accounts_tree.insert(
                "",
                tk.END,
                iid="default",
                values=(
                    "✓",
                    "默认账户",
                    self._short_status_label(snap.status),
                    f"{snap.total_balance} ({snap.pc_points}/{snap.pc_max_points})",
                    "已授权 ✓" if snap.oauth_connected else "未授权",
                    "跟随全局",
                    "跟随全局",
                    self.schedule_status_var.get(),
                ),
            )
            return

        for rt in self.multi_manager.list_runtimes():
            snap = rt.orchestrator.get_snapshot()
            status_lbl = self._short_status_label(snap.status)
            if not rt.profile.enabled and snap.status == "IDLE":
                status_lbl = "已停用"
            pts_txt = (
                f"{snap.total_balance} ({snap.pc_points}/{snap.pc_max_points})"
                if snap.total_balance > 0
                else f"PC {snap.pc_points}/{snap.pc_max_points}"
            )
            tags: tuple[str, ...] = ()
            if not rt.profile.enabled:
                tags = ("disabled",)
            elif snap.status == "COMPLETED":
                tags = ("done",)
            elif snap.status in ("NEEDS_ATTENTION", "ERROR", "WAITING_USER"):
                tags = ("warn",)
            self.accounts_tree.insert(
                "",
                tk.END,
                iid=rt.profile.id,
                values=(
                    "✓" if rt.profile.enabled else "✗",
                    rt.profile.name,
                    status_lbl,
                    pts_txt,
                    "已授权 ✓" if snap.oauth_connected else "未授权",
                    mask_proxy_url(rt.profile.proxy_url),
                    rt.profile.task_summary_label(),
                    rt.schedule_text or "-",
                ),
                tags=tags,
            )

        if prev_id and self.accounts_tree.exists(prev_id):
            self.accounts_tree.selection_set(prev_id)

    def _on_dash_account_selected(self, _event=None) -> None:
        label = self.var_dash_account.get()
        acc_id = self._dash_account_id_by_label.get(label)
        if acc_id and acc_id != self._selected_account_id:
            self._selected_account_id = acc_id
            self._apply_snapshot(self._current_snapshot())
            self._rerender_dashboard_live_logs()
            if hasattr(self, "accounts_tree") and self.accounts_tree.exists(acc_id):
                self.accounts_tree.selection_set(acc_id)

    def _on_accounts_tree_selected(self, _event=None) -> None:
        sel = self.accounts_tree.selection()
        if not sel:
            return
        acc_id = sel[0]
        if self.multi_manager is not None and acc_id != self._selected_account_id:
            self._selected_account_id = acc_id
            self._refresh_dash_account_switcher()
            self._apply_snapshot(self._current_snapshot())

    def _selected_account_row_id(self) -> str | None:
        sel = self.accounts_tree.selection()
        if sel:
            return sel[0]
        return self._selected_account_id if self.multi_manager is not None else None

    def _open_account_dialog(self, edit_account_id: str | None) -> None:
        if self.multi_manager is None:
            messagebox.showinfo("提示", "当前为兼容单账户模式，无法编辑多账户。")
            return

        existing = self.multi_manager.account_store.get_account(edit_account_id) if edit_account_id else None
        is_edit = existing is not None
        dlg = tk.Toplevel(self.root)
        dlg.title("编辑账户" if is_edit else "新增账户")
        dlg.transient(self.root)
        dlg.grab_set()
        dlg.resizable(True, False)
        dlg.minsize(self._px(440), self._px(340))

        p4, p6, p8, p10 = self._px(4), self._px(6), self._px(8), self._px(10)
        body = ttk.Frame(dlg, padding=p10)
        body.pack(fill=tk.BOTH, expand=True)

        var_name = tk.StringVar(value=existing.name if existing else f"小号{len(self.multi_manager.list_runtimes())}")
        var_enabled = tk.BooleanVar(value=existing.enabled if existing else True)
        var_proxy = tk.StringVar(value=existing.proxy_url if existing else "")
        var_custom_tasks = tk.BooleanVar(value=existing.custom_tasks_enabled if existing else False)

        row_n = ttk.Frame(body)
        row_n.pack(fill=tk.X, pady=(0, p6))
        ttk.Label(row_n, text="账户名称:", width=10).pack(side=tk.LEFT)
        ttk.Entry(row_n, textvariable=var_name, width=26).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(p4, p8))
        ttk.Checkbutton(row_n, text="启用该账户", variable=var_enabled).pack(side=tk.LEFT)

        row_p = ttk.Frame(body)
        row_p.pack(fill=tk.X, pady=(0, self._px(3)))
        ttk.Label(row_p, text="独立代理:", width=10).pack(side=tk.LEFT)
        ttk.Entry(row_p, textvariable=var_proxy, width=28).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(p4, p6))
        test_status_var = tk.StringVar(value="留空跟随全局设置；支持 http://、socks5:// 及 user:pass@host:port")

        test_btn = ttk.Button(row_p, text="测试代理", width=9)
        test_btn.pack(side=tk.LEFT)

        test_lbl = ttk.Label(
            body, textvariable=test_status_var, foreground="#666666", wraplength=self._px(440), justify=tk.LEFT
        )
        test_lbl.pack(anchor=tk.W, fill=tk.X, pady=(0, p8))

        def _do_test_proxy() -> None:
            raw_p = var_proxy.get().strip()
            if not raw_p:
                test_status_var.set("未填独立代理，将跟随全局「直连 / 系统代理」设置。")
                test_lbl.config(foreground="#555555")
                return
            test_btn.config(state=tk.DISABLED)
            test_status_var.set("正在校验代理连通性与认证（防漏 IP 检测）...")
            test_lbl.config(foreground="#0078D4")

            def _worker() -> None:
                ok, _ms, detail = verify_proxy_connectivity(raw_p, timeout=8.0)

                def _done() -> None:
                    if not dlg.winfo_exists():
                        return
                    test_btn.config(state=tk.NORMAL)
                    test_status_var.set(("✓ " if ok else "✗ ") + detail)
                    test_lbl.config(foreground="#107C10" if ok else "#B00020")

                self._post_ui(_done)

            threading.Thread(target=_worker, name="ProxyTestWorker", daemon=True).start()

        test_btn.config(command=_do_test_proxy)

        tasks_box = ttk.LabelFrame(body, text="账户任务开关", padding=p8)
        tasks_box.pack(fill=tk.X, pady=(0, p8))
        ttk.Checkbutton(
            tasks_box,
            text="为该账户单独配置任务开关（不勾选则始终跟随全局「参数设置」）",
            variable=var_custom_tasks,
        ).pack(anchor=tk.W, pady=(0, p6))

        task_grid = ttk.Frame(tasks_box)
        task_grid.pack(fill=tk.X)
        task_vars: dict[str, tk.BooleanVar] = {}
        task_cbs: list[ttk.Checkbutton] = []
        base_flags = existing.effective_task_flags(self.config) if existing else {
            k: bool(getattr(self.config, k)) for k in TASK_OVERRIDE_FIELDS
        }
        for idx, field_key in enumerate(TASK_OVERRIDE_FIELDS):
            v = tk.BooleanVar(value=base_flags.get(field_key, False))
            task_vars[field_key] = v
            cb = ttk.Checkbutton(task_grid, text=TASK_OVERRIDE_LABELS[field_key], variable=v)
            cb.grid(row=idx // 2, column=idx % 2, sticky=tk.W, padx=(0, self._px(16)), pady=2)
            task_cbs.append(cb)

        def _sync_task_cb_state(*_args) -> None:
            st = tk.NORMAL if var_custom_tasks.get() else tk.DISABLED
            for cb in task_cbs:
                cb.config(state=st)

        var_custom_tasks.trace_add("write", _sync_task_cb_state)
        _sync_task_cb_state()

        btn_row = ttk.Frame(body)
        btn_row.pack(fill=tk.X, pady=(p4, 0))

        def _save() -> None:
            name_val = var_name.get().strip()
            proxy_val = var_proxy.get().strip()
            if not name_val:
                messagebox.showwarning("输入无效", "账户名称不能为空。", parent=dlg)
                return
            if proxy_val:
                try:
                    parse_proxy_url(proxy_val)
                except Exception as exc:
                    messagebox.showerror("代理格式无效", str(exc), parent=dlg)
                    return
            overrides = {k: bool(v.get()) for k, v in task_vars.items()} if var_custom_tasks.get() else {}
            try:
                if is_edit and existing is not None:
                    self.multi_manager.update_account(
                        existing.id,
                        name=name_val,
                        enabled=var_enabled.get(),
                        proxy_url=proxy_val,
                        custom_tasks_enabled=var_custom_tasks.get(),
                        task_overrides=overrides,
                    )
                else:
                    created = self.multi_manager.add_account(
                        name_val,
                        enabled=var_enabled.get(),
                        proxy_url=proxy_val,
                        custom_tasks_enabled=var_custom_tasks.get(),
                        task_overrides=overrides,
                    )
                    self._selected_account_id = created.id
                dlg.destroy()
                self._refresh_account_views()
                self._apply_snapshot(self._current_snapshot())
                if isinstance(self.scheduler, MultiAccountScheduler):
                    self.scheduler.recompute_plan()
            except Exception as exc:
                messagebox.showerror("保存失败", str(exc), parent=dlg)

        ttk.Button(btn_row, text="保存", command=_save, width=10).pack(side=tk.RIGHT, padx=(p6, 0))
        ttk.Button(btn_row, text="取消", command=dlg.destroy, width=10).pack(side=tk.RIGHT)

        dlg.update_idletasks()
        try:
            rx = self.root.winfo_rootx() + max(0, (self.root.winfo_width() - dlg.winfo_width()) // 2)
            ry = self.root.winfo_rooty() + max(0, (self.root.winfo_height() - dlg.winfo_height()) // 2)
            dlg.geometry(f"+{rx}+{ry}")
        except tk.TclError:
            pass

    def _on_edit_selected_account(self) -> None:
        acc_id = self._selected_account_row_id()
        if not acc_id:
            return
        self._open_account_dialog(acc_id)

    def _on_toggle_selected_account_enabled(self) -> None:
        if self.multi_manager is None:
            return
        acc_id = self._selected_account_row_id()
        if not acc_id:
            return
        acc = self.multi_manager.account_store.get_account(acc_id)
        if acc is None:
            return
        self.multi_manager.update_account(acc_id, enabled=not acc.enabled)
        self._refresh_account_views()
        if isinstance(self.scheduler, MultiAccountScheduler):
            self.scheduler.recompute_plan()

    def _on_delete_selected_account(self) -> None:
        if self.multi_manager is None:
            return
        acc_id = self._selected_account_row_id()
        if not acc_id:
            return
        acc = self.multi_manager.account_store.get_account(acc_id)
        if acc is None:
            return
        if len(self.multi_manager.list_runtimes()) <= 1:
            messagebox.showwarning("无法删除", "至少需要保留一个账户，无法删除最后一个账户。")
            return
        if self.multi_manager.is_account_busy(acc_id):
            messagebox.showwarning("无法删除", f"账户「{acc.name}」正在运行或排队中，请先停止后再删除。")
            return
        ok = messagebox.askyesno(
            "确认删除账户",
            f"确定要删除账户「{acc.name}」吗？\n\n"
            f"此操作将同时清理该账户的本地 Edge 登录目录、OAuth 令牌和历史记录（不可恢复）。",
        )
        if not ok:
            return
        try:
            self.multi_manager.delete_account(acc_id, purge_files=True)
            self._selected_account_id = self.multi_manager.default_account_id()
            self._refresh_account_views()
            self._apply_snapshot(self._current_snapshot())
            if isinstance(self.scheduler, MultiAccountScheduler):
                self.scheduler.recompute_plan()
        except Exception as exc:
            messagebox.showerror("删除失败", str(exc))

    def _on_start_selected_account_row(self) -> None:
        if self.multi_manager is None:
            self._on_start_clicked()
            return
        acc_id = self._selected_account_row_id()
        if not acc_id:
            return
        self._cancel_auto_exit()
        self._selected_account_id = acc_id
        self.multi_manager.start_single_account(acc_id)
        self._refresh_account_views()

    def _on_stop_selected_account_row(self) -> None:
        if self.multi_manager is None:
            self._on_stop_clicked()
            return
        acc_id = self._selected_account_row_id()
        if not acc_id:
            return
        self.multi_manager.stop_account(acc_id)
        self._refresh_account_views()

    def _on_login_selected_account_row(self) -> None:
        if self.multi_manager is None:
            self._on_manual_login_clicked()
            return
        acc_id = self._selected_account_row_id()
        if acc_id:
            self.multi_manager.open_manual_login(acc_id)

    def _on_oauth_selected_account_row(self) -> None:
        if self.multi_manager is None:
            self._on_oauth_clicked()
            return
        acc_id = self._selected_account_row_id()
        if not acc_id:
            return
        rt = self.multi_manager.get_runtime(acc_id)
        acc_name = rt.profile.name if rt else acc_id
        self.logger.info("[%s] 正在打开微软移动端 OAuth 授权页面...", acc_name)

        def _done(ok: bool, msg: str) -> None:
            self._post_ui(
                lambda: messagebox.showinfo(f"OAuth 授权 ({acc_name})", msg)
                if ok
                else messagebox.showwarning(f"OAuth 授权 ({acc_name})", msg)
            )

        self.multi_manager.run_oauth_authorization(acc_id, on_done=_done)

    def _on_test_selected_account_proxy(self) -> None:
        if self.multi_manager is None:
            return
        acc_id = self._selected_account_row_id()
        if not acc_id:
            return
        acc = self.multi_manager.account_store.get_account(acc_id)
        if acc is None:
            return
        if not acc.proxy_url:
            messagebox.showinfo("代理测试", f"账户「{acc.name}」未配置独立代理（当前跟随全局直连/系统代理设置）。")
            return
        self.logger.info("[%s] 正在测试独立代理连通性 (%s)...", acc.name, mask_proxy_url(acc.proxy_url))

        def _worker() -> None:
            ok, _ms, detail = verify_proxy_connectivity(acc.proxy_url, timeout=8.0)

            def _done() -> None:
                if ok:
                    messagebox.showinfo(f"代理测试成功 ({acc.name})", detail)
                else:
                    messagebox.showerror(f"代理测试失败 ({acc.name})", detail)

            self._post_ui(_done)

        threading.Thread(target=_worker, name="AccountProxyTest", daemon=True).start()

    # ---------- Actions & State Binding ----------

    def _on_start_clicked(self) -> None:
        self._cancel_auto_exit()
        if self.multi_manager is not None:
            started_cnt = self.multi_manager.start_all_enabled()
            if started_cnt > 0:
                self._refresh_account_views()
            return
        if self.orchestrator.start():
            self.logger.info("已触发手动启动任务。")

    def _on_start_single_clicked(self) -> None:
        self._cancel_auto_exit()
        if self.multi_manager is not None:
            if self.multi_manager.start_single_account(self._selected_account_id):
                self._refresh_account_views()
            return
        if self.orchestrator.start():
            self.logger.info("已触发手动启动任务。")

    def _on_pause_clicked(self) -> None:
        if self.multi_manager is not None:
            paused = self.multi_manager.toggle_pause_all()
            self.pause_btn.config(text="继续" if paused else "暂停")
            return
        paused = self.orchestrator.toggle_pause()
        self.pause_btn.config(text="继续" if paused else "暂停")

    def _on_stop_clicked(self) -> None:
        if self.multi_manager is not None:
            self.multi_manager.stop_all()
            self._refresh_account_views()
            return
        self.orchestrator.stop()

    def _on_manual_login_clicked(self) -> None:
        if self.multi_manager is not None:
            self.multi_manager.open_manual_login(self._selected_account_id)
            return
        self.orchestrator.open_manual_login_browser_async()

    def _on_oauth_clicked(self) -> None:
        if self.multi_manager is not None:
            rt = self.multi_manager.get_runtime(self._selected_account_id)
            acc_name = rt.profile.name if rt else self._selected_account_id
            self.logger.info("[%s] 正在打开微软移动端 OAuth 授权页面...", acc_name)

            def _done_multi(ok: bool, msg: str) -> None:
                self._post_ui(
                    lambda: messagebox.showinfo(f"OAuth 授权 ({acc_name})", msg)
                    if ok
                    else messagebox.showwarning(f"OAuth 授权 ({acc_name})", msg)
                )

            self.multi_manager.run_oauth_authorization(self._selected_account_id, on_done=_done_multi)
            return

        self.logger.info("正在打开微软移动端 OAuth 授权页面...")

        def _done(ok: bool, msg: str) -> None:
            self._post_ui(
                lambda: messagebox.showinfo("OAuth 授权", msg)
                if ok
                else messagebox.showwarning("OAuth 授权", msg)
            )

        self.orchestrator.run_oauth_authorization_async(on_done=_done)

    def _update_multi_global_controls(self) -> None:
        if self.multi_manager is None:
            return
        runtimes = self.multi_manager.list_runtimes()
        active_cnt, queued_cnt, enabled_total = self.multi_manager.running_counts()
        any_busy = (active_cnt + queued_cnt) > 0
        sel_busy = self.multi_manager.is_account_busy(self._selected_account_id)
        self.start_btn.config(
            text="启动全部" if len(runtimes) > 1 else "开始执行",
            state=tk.NORMAL if (enabled_total > 0 and not any_busy) else tk.DISABLED,
        )
        self.start_single_btn.config(state=tk.DISABLED if sel_busy else tk.NORMAL)
        any_pausable = any(
            rt.orchestrator.get_snapshot().status in ("RUNNING", "COOLDOWN", "PAUSED")
            for rt in runtimes
        )
        all_paused = any_pausable and all(
            rt.orchestrator.get_snapshot().status == "PAUSED"
            for rt in runtimes
            if rt.orchestrator.get_snapshot().status in ("RUNNING", "COOLDOWN", "PAUSED")
        )
        self.pause_btn.config(
            state=tk.NORMAL if any_pausable else tk.DISABLED,
            text="继续" if all_paused else "暂停",
        )
        self.stop_btn.config(state=tk.NORMAL if any_busy else tk.DISABLED)

        if self._tray_icon is not None:
            try:
                if len(runtimes) > 1:
                    done_cnt = sum(
                        1
                        for rt in runtimes
                        if rt.profile.enabled and rt.orchestrator.get_snapshot().status == "COMPLETED"
                    )
                    if any_busy:
                        tip = f"Bing Rewards 助手 - 运行中 {active_cnt} / 排队 {queued_cnt}"
                    else:
                        tip = f"Bing Rewards 助手 - 今日已完成 {done_cnt}/{enabled_total}"
                    self._tray_icon.set_tooltip(tip)
            except Exception:
                pass

    def _apply_snapshot(self, s: TaskSnapshot) -> None:
        eff_cfg = self._current_effective_config()
        status_map = {
            "IDLE": ("状态：空闲", "#0078D4"),
            "QUEUED": ("状态：排队等待中", "#0078D4"),
            "RUNNING": ("状态：运行中", "#107C10"),
            "COOLDOWN": ("状态：冷却休眠中", "#C76A00"),
            "PAUSED": ("状态：已暂停", "#7A7574"),
            "WAITING_USER": ("状态：等待人工处理", "#B00020"),
            "NEEDS_ATTENTION": ("状态：需人工处理（已跳过）", "#B00020"),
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

        edge_target_sec = max(60, s.edge_browse_target_seconds or (eff_cfg.edge_browse_target_minutes * 60))
        edge_target_min = max(1, edge_target_sec // 60)
        edge_done_min, edge_done_rem = divmod(max(0, s.edge_browse_seconds), 60)
        official_suffix = f" · 官方计 {s.edge_official_minutes} 分" if s.edge_official_minutes > 0 else " · 官方计 0 分"
        if not eff_cfg.enable_edge_browse_30min:
            self.edge_browse_text.set("状态：已关闭（可在参数设置或账户管理开启）")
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

        if not eff_cfg.enable_desktop_rewards:
            self.extra_tasks_text.set("桌面任务：已关闭")
            self.extra_tasks_label.config(foreground="#888888")
        elif s.desktop_rewards_done:
            self.extra_tasks_text.set("桌面任务：已完成 ✓")
            self.extra_tasks_label.config(foreground="#107C10")
        else:
            self.extra_tasks_text.set("桌面任务：待执行")
            self.extra_tasks_label.config(foreground="#555555")

        if not eff_cfg.enable_instant_win:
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
        if self.multi_manager is not None:
            self._update_multi_global_controls()
        else:
            running = s.status in ("RUNNING", "COOLDOWN", "PAUSED", "WAITING_USER")
            self.start_btn.config(text="开始执行", state=tk.DISABLED if running else tk.NORMAL)
            self.start_single_btn.config(state=tk.DISABLED if running else tk.NORMAL)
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

        if self.multi_manager is None and s.status == "COMPLETED":
            self.schedule_status_var.set("今日任务已完成")

        # Update tray tooltip (single-account fallback)
        if self._tray_icon is not None and (
            self.multi_manager is None or len(self.multi_manager.list_runtimes()) <= 1
        ):
            try:
                self._tray_icon.set_tooltip(f"Bing Rewards 助手 - {badge_text}")
            except Exception:
                pass

    def _matches_dash_log_scope(self, line: str) -> bool:
        if self.multi_manager is None or self.var_dash_log_scope.get() != "仅当前账户":
            return True
        rt = self.multi_manager.get_runtime(self._selected_account_id)
        if rt is None:
            return True
        return f"[{rt.profile.name}]" in line

    def _rerender_dashboard_live_logs(self) -> None:
        self.log_text.config(state=tk.NORMAL)
        self.log_text.delete("1.0", tk.END)
        for level, line in self._live_log_history:
            if not self._matches_dash_log_scope(line):
                continue
            tag = level if level in ("WARNING", "ERROR") else ""
            if tag:
                self.log_text.insert(tk.END, line + "\n", tag)
            else:
                self.log_text.insert(tk.END, line + "\n")
        self.log_text.see(tk.END)
        self.log_text.config(state=tk.DISABLED)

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
            self._live_log_history.extend(new_batch)
            if len(self._live_log_history) > MAX_LOG_LINES_IN_UI * 2:
                self._live_log_history = self._live_log_history[-MAX_LOG_LINES_IN_UI * 2 :]

            dash_matched = [(lv, ln) for lv, ln in new_batch if self._matches_dash_log_scope(ln)]
            if dash_matched:
                self.log_text.config(state=tk.NORMAL)
                for level, line in dash_matched:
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
                raw_sel_level = self.var_log_level.get().strip() or "ALL"
                sel_level = _LOG_LEVEL_FROM_LABEL.get(raw_sel_level, raw_sel_level)
                kw = self.var_log_keyword.get().strip()
                kw_low = kw.lower()
                acc_sel = self.var_log_account.get().strip()
                acc_tag_low = f"[{acc_sel}]".lower() if acc_sel not in ("", "全部账户") else ""
                matched = [
                    (lv, ln)
                    for lv, ln in new_batch
                    if (sel_level == "ALL" or lv == sel_level)
                    and (not acc_tag_low or acc_tag_low in ln.lower())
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

    def _on_multi_instant_win_prize_from_thread(self, account_id: str, account_name: str, prize_detail: str) -> None:
        self._post_ui(self._start_win_alert, prize_detail, account_id, account_name)

    def _start_win_alert(
        self,
        prize_detail: str,
        account_id: str = "",
        account_name: str = "",
    ) -> None:
        """Start repeating 20-second Windows notifications until user clicks notification or enters app."""
        if self._exiting:
            return
        self._cancel_auto_exit()
        self._win_alert_active = True
        clean_detail = (prize_detail or "检测到每日免费即时抽奖中奖，请及时前往领奖！").strip()
        if account_id:
            label = account_name or account_id
            self._win_alert_winners[account_id] = (label, clean_detail)
            summary_parts = [f"[{n}] {d}" for n, d in self._win_alert_winners.values()]
            self._win_alert_detail = " | ".join(summary_parts)
        else:
            self._win_alert_detail = clean_detail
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
        if self.multi_manager is not None and self._win_alert_winners:
            for acc_id in list(self._win_alert_winners.keys()):
                self.multi_manager.open_claim_page(acc_id)
            return
        if self.multi_manager is not None:
            self.multi_manager.open_claim_page(self._selected_account_id)
            return
        try:
            webbrowser.open(REWARDS_INSTANT_WIN_URL)
        except Exception:
            pass

    def _dismiss_win_alert_banner(self) -> None:
        self._acknowledge_win_alert("手动关闭中奖提醒")
        self._win_alert_winners.clear()
        if self.win_alert_frame.winfo_ismapped():
            self.win_alert_frame.pack_forget()

    def _reveal_window_smoothly(self, focus: bool = True) -> None:
        """Show window only after layout & first paint finish via DWMWA_CLOAK (no WS_EX_LAYERED)."""
        if self._revealing_window:
            return
        self._revealing_window = True
        try:
            if self._window_hicon is None:
                self._window_hicon = apply_tk_window_icon(self.root)
            if not self._backdrop_brush_applied:
                self._backdrop_brush_applied = apply_tk_window_backdrop_brush(self.root)
            cloaked = set_tk_window_cloaked(self.root, True)
            try:
                self.root.deiconify()
                self.root.state("normal")
                self.root.update_idletasks()
                self._sync_body_host_now()
                # Complete initial WM_PAINT while cloaked so presentation has zero black blocks
                self.root.update()
            finally:
                if cloaked:
                    set_tk_window_cloaked(self.root, False)
            self._root_was_unmapped = False
            self.root.lift()
            if focus:
                self.root.focus_force()
        finally:
            self._revealing_window = False

    def _show_window(self) -> None:
        self._acknowledge_win_alert("打开主窗口")
        self._reveal_window_smoothly(focus=True)
        # Automatically refresh points when restored from system tray (including after autostart)
        self.root.after(200, self._auto_refresh_points)

    def _hide_to_tray(self) -> None:
        if self._settings_save_after_id is not None:
            self._flush_auto_save_settings(normalize_inputs=True)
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

    def _show_update_dialog(
        self,
        title: str,
        message: str,
        *,
        release_url: str = "",
        primary_text: str = "",
        on_primary: Callable[[], None] | None = None,
        close_text: str = "关闭",
        is_error: bool = False,
    ) -> tk.Toplevel:
        """Show a clean update dialog with a clickable GitHub manual-update link."""
        target_url = (release_url or GITHUB_RELEASES_URL).strip() or GITHUB_RELEASES_URL
        dlg = tk.Toplevel(self.root)
        dlg.withdraw()
        dlg.title(title)
        dlg.transient(self.root)
        dlg.resizable(False, False)
        root_bg = self._style.lookup("TFrame", "background") or "#F0F0F0"
        try:
            dlg.configure(background=root_bg)
        except tk.TclError:
            pass

        p12, p8, p6 = self._px(12), self._px(8), self._px(6)
        body = ttk.Frame(dlg, padding=p12)
        body.pack(fill=tk.BOTH, expand=True)

        msg_fg = "#B00020" if is_error else "#1F1F1F"
        ttk.Label(
            body,
            text=message,
            foreground=msg_fg,
            wraplength=self._px(460),
            justify=tk.LEFT,
        ).pack(anchor=tk.W, fill=tk.X)

        ttk.Separator(body, orient="horizontal").pack(fill=tk.X, pady=(p8, p8))

        manual_frame = ttk.Frame(body)
        manual_frame.pack(fill=tk.X, pady=(0, p8))
        ttk.Label(
            manual_frame,
            text="若无法更新，请到 GitHub 手动更新：",
            foreground="#444444",
        ).pack(anchor=tk.W)
        link_lbl = ttk.Label(
            manual_frame,
            text=target_url,
            foreground="#0066CC",
            cursor="hand2",
            font=("Microsoft YaHei UI", 9, "underline"),
            wraplength=self._px(460),
            justify=tk.LEFT,
        )
        link_lbl.pack(anchor=tk.W, pady=(self._px(2), 0))
        link_lbl.bind("<Button-1>", lambda _e: webbrowser.open(target_url))

        btn_bar = ttk.Frame(body)
        btn_bar.pack(fill=tk.X, pady=(p6, 0))

        def _close() -> None:
            try:
                dlg.destroy()
            except tk.TclError:
                pass

        def _do_primary() -> None:
            _close()
            if on_primary is not None:
                on_primary()

        ttk.Button(btn_bar, text=close_text, command=_close, width=10).pack(side=tk.RIGHT)
        ttk.Button(
            btn_bar,
            text="前往 GitHub 手动更新",
            command=lambda: webbrowser.open(target_url),
        ).pack(side=tk.RIGHT, padx=(0, p8))
        if primary_text and on_primary is not None:
            ttk.Button(btn_bar, text=primary_text, command=_do_primary, width=13).pack(
                side=tk.RIGHT, padx=(0, p8)
            )

        apply_tk_window_backdrop_brush(dlg)
        apply_tk_window_icon(dlg)
        dlg.update_idletasks()
        w = max(self._px(480), dlg.winfo_reqwidth())
        h = dlg.winfo_reqheight()
        rx = self.root.winfo_rootx()
        ry = self.root.winfo_rooty()
        rw = max(self.root.winfo_width(), self._px(680))
        rh = max(self.root.winfo_height(), self._px(520))
        x = max(0, rx + (rw - w) // 2)
        y = max(0, ry + (rh - h) // 2)
        dlg.geometry(f"{w}x{h}+{x}+{y}")
        dlg.deiconify()
        dlg.grab_set()
        dlg.focus_force()
        return dlg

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
                self._show_update_dialog(
                    "检查更新失败",
                    error,
                    release_url=GITHUB_RELEASES_URL,
                    close_text="确定",
                    is_error=True,
                )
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
                self._show_update_dialog(
                    "已是最新版本",
                    f"当前版本 v{info.current_version} 已是最新（远端最新：v{info.latest_version}）。{note}",
                    release_url=info.release_url or GITHUB_RELEASES_URL,
                    close_text="确定",
                )

    def _prompt_install_update(self, info: UpdateInfo) -> None:
        if self._update_busy or self._exiting:
            return
        notes_preview = (info.release_notes or "无详细更新说明").strip()
        if len(notes_preview) > 500:
            notes_preview = notes_preview[:500].rstrip() + "..."
        rel_url = info.release_url or GITHUB_RELEASES_URL

        if not info.download_url or not info.expected_sha256:
            self._show_update_dialog(
                f"发现新版本 v{info.latest_version}",
                f"当前版本：v{info.current_version}\n"
                f"最新版本：v{info.latest_version}\n\n"
                f"更新说明：\n{notes_preview}\n\n"
                f"该版本未附带自动热更新包（或缺少 SHA-256 校验）。",
                release_url=rel_url,
                close_text="关闭",
            )
            return

        size_kb = max(1, round(info.asset_size / 1024)) if info.asset_size > 0 else 80
        running_tip = (
            "\n⚠ 当前有任务正在运行，更新前会先安全停止并保存今日进度，重启后可继续。\n"
            if self._is_any_running()
            else ""
        )
        self._show_update_dialog(
            f"发现新版本 v{info.latest_version}",
            f"当前版本：v{info.current_version}  →  最新版本：v{info.latest_version}\n"
            f"热更新包大小：约 {size_kb} KB（SHA-256 校验 · 保留全部 data 登录态）\n"
            f"{running_tip}\n"
            f"更新说明：\n{notes_preview}",
            release_url=rel_url,
            primary_text="立即热更新",
            on_primary=lambda: self._begin_download_and_apply_update(info),
            close_text="稍后再说",
        )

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
        rel_url = info.release_url or GITHUB_RELEASES_URL
        if error:
            self.update_btn.config(state=tk.NORMAL, text=f"发现新版本 v{info.latest_version}")
            self.logger.error("下载/校验更新包失败: %s", error)
            self._show_update_dialog(
                "更新失败",
                f"下载或校验更新包失败：\n{error}",
                release_url=rel_url,
                close_text="确定",
                is_error=True,
            )
            return

        self.logger.info("更新包 v%s 下载并校验通过，正在关闭当前实例并交由原生启动器完成替换重启...", info.latest_version)
        self.update_btn.config(state=tk.DISABLED, text="正在应用更新...")
        try:
            self.scheduler.stop()
            if self.multi_manager is not None:
                self.multi_manager.shutdown(timeout=5.0)
            else:
                self.orchestrator.shutdown(timeout=5.0)
            trigger_launcher_apply_update()
            self._exit_app()
        except Exception as exc:
            self.update_btn.config(state=tk.NORMAL, text=f"发现新版本 v{info.latest_version}")
            self.logger.error("拉起启动器应用更新失败: %s", exc)
            self._show_update_dialog(
                "更新失败",
                f"无法启动更新应用器：{exc}",
                release_url=rel_url,
                close_text="确定",
                is_error=True,
            )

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
        if self.multi_manager is not None and not self.multi_manager.all_enabled_done_for_today():
            return
        self._cancel_auto_exit()
        self.logger.info("今日全部启用账户已结束且已开启「运行完退出软件」，将在 3 秒后自动退出程序...")
        try:
            self._auto_exit_after_id = self.root.after(3000, self._execute_auto_exit)
        except tk.TclError:
            pass

    def _execute_auto_exit(self) -> None:
        self._auto_exit_after_id = None
        if self._exiting or not self.config.exit_after_run:
            return
        if self._win_alert_active or self._is_any_running():
            return
        if self.multi_manager is not None and not self.multi_manager.all_enabled_done_for_today():
            return
        self.logger.info("任务已完成，正在自动退出软件...")
        self._exit_app()

    def _exit_app(self) -> None:
        if self._exiting:
            return
        if self._settings_save_after_id is not None:
            self._flush_auto_save_settings(normalize_inputs=True)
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
        # Wait cleanly for workers to close dedicated Edge & prune caches (prevents orphan msedge.exe)
        if self.multi_manager is not None:
            self.multi_manager.shutdown(timeout=5.0)
        else:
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
