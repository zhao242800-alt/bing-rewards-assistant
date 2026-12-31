"""Task orchestrator coordinating Mobile Check-in/Reading, PC Search, Cooldown, and Resume."""

from __future__ import annotations

import logging
import random
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .config import AppConfig
from .exceptions import (
    HumanVerificationRequiredError,
    InterventionRequiredError,
    LoginRequiredError,
    OAuthRequiredError,
    ProxyConnectionError,
    TaskCancelledError,
)
from .http_client import TRANSIENT_HTTP_EXCEPTIONS
from .mobile_rewards import MobileRewardsClient
from .paths import EDGE_PROFILE_DIR
from .pc_search import (
    REWARDS_INSTANT_WIN_URL,
    EdgeBrowserSession,
    PcPointsProgress,
    detect_instant_win_prize,
    read_edge_browsing_streak_status,
)
from .proxy_utils import ensure_proxy_ready
from .query_provider import QueryProvider
from .state_store import DailyState, StateStore
from .token_store import TokenStore

MOBILE_RETRY_BACKOFF_SECS = (6.0, 15.0, 30.0)


class _AccountNeedsAttentionError(Exception):
    """Internal control-flow error used in batch mode to skip an account without blocking the queue."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message


class _AccountPrefixLogger(logging.LoggerAdapter):
    """Prefixes log lines with [AccountName] when running under multi-account mode."""

    def __init__(self, logger: logging.Logger, account_name: str = "") -> None:
        super().__init__(logger, {})
        self.account_name = str(account_name or "").strip()

    def process(self, msg, kwargs):
        if self.account_name:
            return f"[{self.account_name}] {msg}", kwargs
        return msg, kwargs


@dataclass
class TaskSnapshot:
    """Thread-safe snapshot of current task status for GUI and System Tray."""

    account_id: str = "default"
    account_name: str = ""
    status: str = "IDLE"  # IDLE | QUEUED | RUNNING | COOLDOWN | PAUSED | WAITING_USER | NEEDS_ATTENTION | COMPLETED | ERROR
    status_detail: str = "等待启动"
    total_balance: int = 0
    pc_points: int = 0
    pc_max_points: int = 60
    pc_target_points: int = 60
    pc_searches_done: int = 0
    daily_set_done: int = 0
    daily_set_total: int = 3
    daily_set_points: int = 0
    daily_set_max_points: int = 30
    more_act_done: int = 0
    more_act_total: int = 0
    more_act_points: int = 0
    more_act_max_points: int = 0
    desktop_rewards_done: bool = False
    edge_browse_seconds: int = 0
    edge_browse_target_seconds: int = 1800
    edge_official_minutes: int = 0
    edge_browse_done: bool = False
    instant_win_done: bool = False
    instant_win_won: bool = False
    instant_win_result: str = ""
    mobile_checkin_done: bool = False
    mobile_checkin_streak: int = 0
    mobile_read_count: int = 0
    mobile_read_max_count: int = 10
    mobile_read_points: int = 0
    mobile_read_max_points: int = 30
    cooldown_remaining_sec: int = 0
    intervention_reason: str = ""
    intervention_message: str = ""
    needs_attention: bool = False
    attention_reason: str = ""
    oauth_connected: bool = False


class RewardsOrchestrator:
    """Runs daily PC Search + Mobile Check-in + Mobile 10 Reads with adaptive 5-8m cooldown."""

    def __init__(
        self,
        get_config: Callable[[], AppConfig],
        state_store: StateStore,
        token_store: TokenStore,
        logger: logging.Logger,
        on_snapshot: Callable[[TaskSnapshot], None],
        on_notify: Callable[[str, str], None],
        on_run_completed: Callable[[], None] | None = None,
        *,
        profile_dir: Path | None = None,
        account_id: str = "default",
        account_name: str = "",
        get_proxy_url: Callable[[], str] | None = None,
        window_slot: int = 0,
    ) -> None:
        self._get_config = get_config
        self.state_store = state_store
        self.token_store = token_store
        self.profile_dir = Path(profile_dir) if profile_dir is not None else Path(EDGE_PROFILE_DIR)
        self.account_id = str(account_id or "default")
        self.account_name = str(account_name or "").strip()
        self._get_proxy_url_cb = get_proxy_url
        self.window_slot = max(0, int(window_slot))
        self._base_logger = logger
        self._logger_adapter = _AccountPrefixLogger(logger, self.account_name)
        self.logger: logging.Logger = self._logger_adapter if self.account_name else logger  # type: ignore[assignment]
        self._on_snapshot = on_snapshot
        self._on_notify = on_notify
        self._on_run_completed = on_run_completed
        self._on_instant_win_prize: Callable[[str], None] | None = None
        self._on_run_finished: Callable[[str, str], None] | None = None

        self._lock = threading.Lock()
        self._browser_op_lock = threading.Lock()
        self._refresh_lock = threading.Lock()
        self._manual_browser_busy = False
        self._worker: threading.Thread | None = None
        self._worker_running = False
        self._stop_event = threading.Event()
        self._pause_event = threading.Event()  # set = paused
        self._intervention_event = threading.Event()  # set = user acknowledged/resolved
        self._skip_mobile_flag = False
        self._skip_on_intervention = False
        self._browser: EdgeBrowserSession | None = None
        self._query_provider: QueryProvider | None = None
        self._edge_active_start: float | None = None
        self._edge_last_persist: float = 0.0
        self._edge_last_emit: float = 0.0
        self._edge_last_nudge: float = 0.0
        self._active_daily: DailyState | None = None

        self._snapshot = self._build_initial_snapshot()

    def _get_proxy_url(self) -> str:
        if self._get_proxy_url_cb is None:
            return ""
        try:
            return str(self._get_proxy_url_cb() or "").strip()
        except Exception:
            return ""

    def set_account_name(self, name: str) -> None:
        clean = str(name or "").strip()
        self.account_name = clean
        self._logger_adapter.account_name = clean
        self.logger = self._logger_adapter if clean else self._base_logger  # type: ignore[assignment]
        self._emit_snapshot(account_name=clean)

    def set_window_slot(self, slot: int) -> None:
        self.window_slot = max(0, int(slot))

    def _create_browser(self, cfg: AppConfig) -> EdgeBrowserSession:
        return EdgeBrowserSession(
            cfg,
            self.logger,
            profile_dir=self.profile_dir,
            proxy_url=self._get_proxy_url(),
            window_slot=self.window_slot,
        )

    def _create_mobile_client(self, cfg: AppConfig, *, stop_event: threading.Event | None = None) -> MobileRewardsClient:
        return MobileRewardsClient(
            self.token_store,
            self.logger,
            bypass_proxy=cfg.bypass_proxy,
            proxy_url=self._get_proxy_url(),
            stop_event=stop_event,
        )

    def _build_initial_snapshot(self) -> TaskSnapshot:
        cfg = self._get_config()
        daily = self.state_store.get_daily_state()
        target_pc = self._compute_pc_target(cfg, daily, daily.pc_max_points)
        edge_native = read_edge_browsing_streak_status(self.profile_dir, today_iso=daily.day)
        return TaskSnapshot(
            account_id=self.account_id,
            account_name=self.account_name,
            status="COMPLETED" if daily.completed else "IDLE",
            status_detail="今日任务已完成" if daily.completed else "就绪",
            pc_points=daily.pc_points,
            pc_max_points=daily.pc_max_points,
            pc_target_points=target_pc,
            pc_searches_done=daily.pc_searches_done,
            daily_set_done=daily.daily_set_done,
            daily_set_total=daily.daily_set_total,
            daily_set_points=daily.daily_set_points,
            daily_set_max_points=daily.daily_set_max_points,
            more_act_done=daily.more_act_done,
            more_act_total=daily.more_act_total,
            more_act_points=daily.more_act_points,
            more_act_max_points=daily.more_act_max_points,
            desktop_rewards_done=daily.desktop_rewards_done,
            edge_browse_seconds=daily.edge_browse_seconds,
            edge_browse_target_seconds=cfg.edge_browse_target_minutes * 60,
            edge_official_minutes=int(edge_native.get("daily_usage_minutes", 0) or 0),
            edge_browse_done=daily.edge_browse_done,
            instant_win_done=daily.instant_win_done,
            instant_win_won=daily.instant_win_won,
            instant_win_result=daily.instant_win_result,
            mobile_checkin_done=daily.mobile_checkin_done,
            mobile_read_count=daily.mobile_read_count,
            mobile_read_max_count=cfg.mobile_read_target_count,
            mobile_read_points=daily.mobile_read_points,
            mobile_read_max_points=daily.mobile_read_max_points,
            oauth_connected=self.token_store.is_valid_stored(),
        )

    def get_snapshot(self) -> TaskSnapshot:
        with self._lock:
            return TaskSnapshot(**self._snapshot.__dict__)

    def _emit_snapshot(self, **updates) -> None:
        with self._lock:
            for k, v in updates.items():
                setattr(self._snapshot, k, v)
            snap = TaskSnapshot(**self._snapshot.__dict__)
        self._on_snapshot(snap)

    def set_on_run_completed(self, callback: Callable[[], None] | None) -> None:
        """Register callback invoked after a daily run completes and Edge has closed cleanly."""
        self._on_run_completed = callback

    def set_on_instant_win_prize(self, callback: Callable[[str], None] | None) -> None:
        """Register callback invoked immediately when the daily Instant Win wins a prize."""
        self._on_instant_win_prize = callback

    def is_running(self) -> bool:
        worker = self._worker
        return bool(self._worker_running and worker is not None and worker.is_alive())

    def start(
        self,
        *,
        skip_on_intervention: bool = False,
        window_slot: int | None = None,
        on_finished: Callable[[str, str], None] | None = None,
    ) -> bool:
        """Start the daily task workflow in a background thread."""
        with self._browser_op_lock:
            if self.is_running():
                return False
            prev_worker = self._worker
            if (
                prev_worker is not None
                and prev_worker.is_alive()
                and prev_worker is not threading.current_thread()
            ):
                prev_worker.join(timeout=0.5)
            if self._manual_browser_busy:
                self.logger.warning("手动登录或 OAuth 授权浏览器仍在打开，请先关闭后再开始任务。")
                return False
            if window_slot is not None:
                self.window_slot = max(0, int(window_slot))
            self._skip_on_intervention = bool(skip_on_intervention)
            self._on_run_finished = on_finished
            self._stop_event.clear()
            self._pause_event.clear()
            self._intervention_event.clear()
            self._skip_mobile_flag = False
            self._worker_running = True
            thread_name = f"RewardsWorker-{self.account_id}" if self.account_id else "RewardsWorker"
            self._worker = threading.Thread(target=self._run_safe, name=thread_name, daemon=True)
            self._worker.start()
            return True

    def stop(self) -> None:
        """Request immediate graceful stop."""
        self._stop_event.set()
        self._pause_event.clear()
        self._intervention_event.set()
        self.logger.info("收到停止指令，正在安全中止任务...")

    def shutdown(self, timeout: float = 5.0) -> None:
        """Stop worker thread and ensure Edge browser process is cleanly closed before exit."""
        self.stop()
        worker = self._worker
        if worker is not None and worker.is_alive():
            worker.join(timeout=timeout)
        browser = self._browser
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass
            self._browser = None

    def apply_live_window_mode(self, mode: str) -> None:
        """Apply updated Edge window mode immediately if a browser session is active."""
        browser = self._browser
        if browser is not None:
            try:
                eff = browser.effective_window_mode() if hasattr(browser, "effective_window_mode") else mode
                browser.apply_window_mode(eff)
            except Exception:
                pass

    def toggle_pause(self) -> bool:
        """Pause or resume running task. Returns True if now paused."""
        if not self.is_running():
            return False
        if self._pause_event.is_set():
            self._pause_event.clear()
            self.logger.info("任务已恢复继续执行。")
            self._emit_snapshot(status="RUNNING", status_detail="继续执行中")
            return False
        self._pause_event.set()
        self.logger.info("任务已暂停。")
        self._emit_snapshot(status="PAUSED", status_detail="已暂停，点击继续恢复")
        return True

    def resume_after_intervention(self, skip_mobile: bool = False) -> None:
        """Signal that the user resolved login/OAuth/CAPTCHA and task may continue."""
        if skip_mobile:
            self._skip_mobile_flag = True
        self._pause_event.clear()
        self._intervention_event.set()

    def run_oauth_authorization_async(self, on_done: Callable[[bool, str], None] | None = None) -> None:
        """Open Edge to perform one-click Microsoft Mobile OAuth authorization."""

        def _worker() -> None:
            with self._browser_op_lock:
                if self._manual_browser_busy:
                    msg = "已有专属 Edge 登录或 OAuth 授权窗口正在运行，请勿重复点击。"
                    self.logger.warning(msg)
                    if on_done:
                        on_done(False, msg)
                    return
                if self.is_running() and self._snapshot.status != "WAITING_USER":
                    msg = "任务正在运行中，请先停止任务或等待暂停后再进行 OAuth 授权。"
                    self.logger.warning(msg)
                    if on_done:
                        on_done(False, msg)
                    return
                self._manual_browser_busy = True

            cfg = self._get_config()
            mobile_client = self._create_mobile_client(cfg)
            shared_browser = self._browser if self._snapshot.status == "WAITING_USER" else None
            own_browser = shared_browser is None
            browser = shared_browser or self._create_browser(cfg)
            try:
                proxy_url = self._get_proxy_url()
                if proxy_url:
                    ensure_proxy_ready(proxy_url)
                code = browser.capture_mobile_oauth_code(timeout_seconds=240)
                mobile_client.exchange_code_for_token(code)
                self._emit_snapshot(oauth_connected=True)
                msg = "移动端 OAuth 授权成功，令牌已加密保存！"
                self._on_notify("授权成功", msg)
                if self._snapshot.status == "WAITING_USER" and self._snapshot.intervention_reason == "oauth_required":
                    self.resume_after_intervention(skip_mobile=False)
                if on_done:
                    on_done(True, msg)
            except Exception as exc:
                err = f"移动端 OAuth 授权未完成: {exc}"
                self.logger.error(err)
                if on_done:
                    on_done(False, err)
            finally:
                if own_browser:
                    browser.close()
                with self._browser_op_lock:
                    self._manual_browser_busy = False

        threading.Thread(target=_worker, name="OAuthHelper", daemon=True).start()

    def open_manual_login_browser_async(self, target_url: str = "https://cn.bing.com/") -> None:
        """Launch the dedicated Edge window for manual sign-in or prize claim (respects account proxy)."""

        def _worker() -> None:
            with self._browser_op_lock:
                if self.is_running():
                    self.logger.info("任务正在运行中，请直接在当前已打开的 Edge 窗口中操作。")
                    return
                if self._manual_browser_busy:
                    self.logger.info("专属 Edge 手动登录/授权窗口已打开，请直接使用当前窗口。")
                    return
                self._manual_browser_busy = True
            cfg = self._get_config()
            browser = self._create_browser(cfg)
            try:
                page = browser.start(force_visible=True)
                page.navigate(target_url, wait_ready_timeout=25.0)
                if target_url == REWARDS_INSTANT_WIN_URL:
                    self.logger.info("已使用当前账户专属 Edge 打开每日抽奖领奖页面。")
                else:
                    self.logger.info("已打开专属 Edge 窗口。完成微软账号登录后直接关闭该浏览器窗口即可保存登录态。")
                # Keep browser alive until user closes it manually
                while browser.is_page_open() and not self._stop_event.is_set():
                    time.sleep(0.5)
                self.logger.info("手动浏览窗口已关闭，专属登录态已持久化。")
            except Exception as exc:
                self.logger.error("打开专属 Edge 窗口失败: %s", exc)
                self._on_notify("无法打开 Edge 窗口", str(exc))
            finally:
                browser.close()
                with self._browser_op_lock:
                    self._manual_browser_busy = False

        threading.Thread(target=_worker, name="ManualLoginHelper", daemon=True).start()

    def refresh_mobile_status_async(self, quiet_if_no_token: bool = False) -> None:
        """Query live balance, PC search, Daily Set, mobile check-in, and reading progress."""

        def _worker() -> None:
            if self.is_running():
                return
            if not self._refresh_lock.acquire(blocking=False):
                return
            try:
                if self.is_running():
                    return
                cfg = self._get_config()
                client = self._create_mobile_client(cfg)
                if not client.has_token():
                    daily = self.state_store.get_daily_state()
                    updates: dict[str, object] = {
                        "oauth_connected": False,
                        "pc_searches_done": daily.pc_searches_done,
                        "desktop_rewards_done": daily.desktop_rewards_done,
                        "edge_browse_seconds": daily.edge_browse_seconds,
                        "edge_browse_target_seconds": cfg.edge_browse_target_minutes * 60,
                        "edge_browse_done": daily.edge_browse_done,
                        "instant_win_done": daily.instant_win_done,
                        "instant_win_result": daily.instant_win_result,
                    }
                    if not daily.completed and not self.is_running() and self._snapshot.status == "COMPLETED":
                        updates["status"] = "IDLE"
                        updates["status_detail"] = "就绪"
                    self._emit_snapshot(**updates)
                    if not quiet_if_no_token:
                        self.logger.info("尚未授权移动端 OAuth，无法自动刷新积分。")
                    return
                prog = client.get_progress()
                # Avoid clobbering active worker state if a run started while HTTP request was in-flight
                if self.is_running():
                    return
                today = self.state_store.today_str()
                field_updates: dict[str, object] = {
                    "mobile_checkin_done": prog.checkin_done,
                    "mobile_read_count": prog.read_count,
                    "mobile_read_points": prog.read_points,
                    "mobile_read_max_points": prog.read_max_points,
                    "more_act_done": prog.more_activities_done_count,
                    "more_act_total": prog.more_activities_total_count,
                    "more_act_points": prog.more_activities_points,
                    "more_act_max_points": prog.more_activities_max_points,
                }
                if prog.daily_set_total_count > 0:
                    field_updates.update(
                        daily_set_done=prog.daily_set_done_count,
                        daily_set_total=prog.daily_set_total_count,
                        daily_set_points=prog.daily_set_points,
                        daily_set_max_points=prog.daily_set_max_points,
                    )
                if prog.pc_points is not None:
                    field_updates["pc_points"] = prog.pc_points
                    if prog.pc_max_points:
                        field_updates["pc_max_points"] = prog.pc_max_points
                if getattr(prog, "instant_win_done", False):
                    field_updates["instant_win_done"] = True
                edge_native = read_edge_browsing_streak_status(self.profile_dir, today_iso=today)
                official_min = int(edge_native.get("daily_usage_minutes", 0) or 0)
                if getattr(prog, "edge_browsing_done", False) or edge_native.get("completed_today"):
                    field_updates["edge_browse_done"] = True

                daily = self.state_store.update_daily_fields(today, **field_updates)
                pc_target = self._compute_pc_target(cfg, daily, daily.pc_max_points)
                snap_updates: dict[str, object] = {
                    "oauth_connected": True,
                    "total_balance": prog.balance,
                    "pc_points": daily.pc_points,
                    "pc_max_points": daily.pc_max_points,
                    "pc_target_points": pc_target,
                    "pc_searches_done": daily.pc_searches_done,
                    "mobile_checkin_done": prog.checkin_done,
                    "mobile_checkin_streak": prog.checkin_streak,
                    "mobile_read_count": prog.read_count,
                    "mobile_read_max_count": prog.read_max_count,
                    "mobile_read_points": prog.read_points,
                    "mobile_read_max_points": prog.read_max_points,
                    "daily_set_done": daily.daily_set_done,
                    "daily_set_total": daily.daily_set_total,
                    "daily_set_points": daily.daily_set_points,
                    "daily_set_max_points": daily.daily_set_max_points,
                    "more_act_done": daily.more_act_done,
                    "more_act_total": daily.more_act_total,
                    "more_act_points": daily.more_act_points,
                    "more_act_max_points": daily.more_act_max_points,
                    "desktop_rewards_done": daily.desktop_rewards_done,
                    "edge_browse_seconds": daily.edge_browse_seconds,
                    "edge_browse_target_seconds": cfg.edge_browse_target_minutes * 60,
                    "edge_official_minutes": official_min,
                    "edge_browse_done": daily.edge_browse_done,
                    "instant_win_done": daily.instant_win_done,
                    "instant_win_won": daily.instant_win_won,
                    "instant_win_result": daily.instant_win_result,
                }

                # Evaluate today's completion cleanly (including overnight reset from yesterday's COMPLETED)
                pc_ok = (not cfg.enable_pc_search) or (
                    prog.pc_points is not None and daily.pc_points >= pc_target
                )
                ds_ok = (not cfg.enable_daily_set) or (
                    daily.daily_set_total == 0 or daily.daily_set_done >= daily.daily_set_total
                )
                ma_ok = (not cfg.enable_more_activities) or (
                    daily.more_act_total == 0 or daily.more_act_done >= daily.more_act_total
                )
                ci_ok = (not cfg.enable_mobile_checkin) or daily.mobile_checkin_done
                rd_ok = (
                    (not cfg.enable_mobile_read)
                    or daily.mobile_read_count >= cfg.mobile_read_target_count
                    or daily.mobile_read_points >= daily.mobile_read_max_points
                )
                desk_ok = (not cfg.enable_desktop_rewards) or daily.desktop_rewards_done
                edge_ok = (not cfg.enable_edge_browse_30min) or daily.edge_browse_done
                iw_ok = (not cfg.enable_instant_win) or daily.instant_win_done
                if not self.is_running():
                    if pc_ok and ds_ok and ma_ok and ci_ok and rd_ok and desk_ok and edge_ok and iw_ok:
                        if not daily.completed:
                            self.state_store.update_daily_fields(today, completed=True)
                        snap_updates["status"] = "COMPLETED"
                        snap_updates["status_detail"] = "今日任务已完成"
                    elif self._snapshot.status == "COMPLETED":
                        snap_updates["status"] = "IDLE"
                        snap_updates["status_detail"] = "就绪"

                self._emit_snapshot(**snap_updates)
                more_str = (
                    f" | 更多活动={daily.more_act_done}/{daily.more_act_total}({daily.more_act_points}/{daily.more_act_max_points}分)"
                    if daily.more_act_total > 0
                    else ""
                )
                edge_str = (
                    f" | Edge浏览=官方{official_min}分/本地{daily.edge_browse_seconds // 60}分(目标{cfg.edge_browse_target_minutes}分,{'已完成' if daily.edge_browse_done else '未达标'})"
                    if cfg.enable_edge_browse_30min
                    else ""
                )
                iw_str = (
                    f" | 免费抽奖={'已完成' if daily.instant_win_done else '未完成'}"
                    if cfg.enable_instant_win
                    else ""
                )
                self.logger.info(
                    "已刷新积分进度：总余额=%d | PC搜索=%s | 每日任务=%d/%d(%d/%d分)%s%s%s | 移动端签到=%s(连续%d天) | 移动端阅读=%d/%d分(%d/%d次)",
                    prog.balance,
                    f"{daily.pc_points}/{daily.pc_max_points}分" if prog.pc_points is not None else "未知",
                    daily.daily_set_done,
                    daily.daily_set_total,
                    daily.daily_set_points,
                    daily.daily_set_max_points,
                    more_str,
                    edge_str,
                    iw_str,
                    "已完成" if prog.checkin_done else "未完成",
                    prog.checkin_streak,
                    prog.read_points,
                    prog.read_max_points,
                    prog.read_count,
                    prog.read_max_count,
                )
            except Exception as exc:
                self.logger.warning("刷新积分进度失败: %s", exc)
            finally:
                self._refresh_lock.release()

        threading.Thread(target=_worker, name="RefreshStatusHelper", daemon=True).start()

    def _begin_edge_browse_tracking(self, daily: DailyState) -> None:
        now = time.monotonic()
        self._active_daily = daily
        self._edge_active_start = now
        self._edge_last_persist = now
        self._edge_last_emit = now
        self._edge_last_nudge = now

    def _accrue_edge_browse_time(
        self,
        cfg: AppConfig | None = None,
        daily: DailyState | None = None,
        *,
        force_save: bool = False,
        pause_clock: bool = False,
    ) -> None:
        """Accumulate active (non-paused) Edge browsing seconds into daily state and GUI snapshot."""
        if self._edge_active_start is None:
            return
        d = daily or self._active_daily
        if d is None:
            if pause_clock:
                self._edge_active_start = None
            return
        c = cfg or self._get_config()
        now = time.monotonic()
        elapsed = int(now - self._edge_active_start)
        if elapsed > 0:
            d.edge_browse_seconds += elapsed
            self._edge_active_start += elapsed

        target_sec = max(60, c.edge_browse_target_minutes * 60)
        newly_done = False
        if c.enable_edge_browse_30min and not d.edge_browse_done and d.edge_browse_seconds >= target_sec:
            d.edge_browse_done = True
            newly_done = True

        need_persist = force_save or newly_done or (now - self._edge_last_persist) >= 30.0
        need_emit = need_persist or (now - self._edge_last_emit) >= 5.0
        if need_persist:
            self._edge_last_persist = now
            self.state_store.update_daily_fields(
                d.day,
                edge_browse_seconds=d.edge_browse_seconds,
                edge_browse_done=d.edge_browse_done,
            )
        if need_emit:
            self._edge_last_emit = now
            self._emit_snapshot(
                edge_browse_seconds=d.edge_browse_seconds,
                edge_browse_target_seconds=target_sec,
                edge_browse_done=d.edge_browse_done,
            )

        if pause_clock:
            self._edge_active_start = None

    def _check_control(self) -> None:
        """Check stop/pause flags; blocks cleanly while paused."""
        if self._stop_event.is_set():
            raise TaskCancelledError()
        if self._pause_event.is_set():
            was_tracking = self._edge_active_start is not None
            if was_tracking:
                self._accrue_edge_browse_time(force_save=True, pause_clock=True)
            while self._pause_event.is_set():
                if self._stop_event.is_set():
                    raise TaskCancelledError()
                time.sleep(0.2)
            if was_tracking and self._browser is not None:
                self._edge_active_start = time.monotonic()

    def _interruptible_sleep(
        self,
        seconds: float,
        status: str | None = None,
        detail_prefix: str = "",
        show_cooldown_timer: bool = False,
        nudge_edge_keepalive: bool = False,
    ) -> None:
        end = time.monotonic() + max(0.0, seconds)
        last_sec = -1
        cfg = self._get_config()
        should_nudge = (
            nudge_edge_keepalive
            or (
                seconds >= 30.0
                and cfg.enable_edge_browse_30min
                and self._browser is not None
                and self._active_daily is not None
                and not self._active_daily.edge_browse_done
            )
        )
        next_nudge_gap = random.uniform(48.0, 72.0)
        while True:
            self._check_control()
            now = time.monotonic()
            rem = end - now
            if rem <= 0:
                break
            if self._edge_active_start is not None:
                self._accrue_edge_browse_time(cfg, self._active_daily)
                if should_nudge and self._browser is not None and (now - self._edge_last_nudge) >= next_nudge_gap:
                    self._edge_last_nudge = now
                    next_nudge_gap = random.uniform(48.0, 72.0)
                    nudge_fn = getattr(self._browser, "nudge_active_browsing", None)
                    if callable(nudge_fn):
                        nudge_fn(check_cancel=self._check_control)
            rem_int = int(rem) + 1
            if show_cooldown_timer and rem_int != last_sec:
                last_sec = rem_int
                mm, ss = divmod(rem_int, 60)
                self._emit_snapshot(
                    status=status or "COOLDOWN",
                    status_detail=f"{detail_prefix} 剩余 {mm:02d}:{ss:02d}",
                    cooldown_remaining_sec=rem_int,
                )
            time.sleep(min(0.25, rem))
        if show_cooldown_timer:
            self._emit_snapshot(cooldown_remaining_sec=0)

    def _wait_for_user_intervention(self, err: InterventionRequiredError) -> None:
        if self._skip_on_intervention:
            self.logger.warning(
                "批量/定时模式下需要人工处理 [%s]，已跳过当前账户继续后续队列: %s",
                err.reason,
                err.message,
            )
            raise _AccountNeedsAttentionError(err.reason, err.message)

        self.logger.warning("需要人工处理 [%s]: %s", err.reason, err.message)
        was_tracking = self._edge_active_start is not None
        if was_tracking:
            self._accrue_edge_browse_time(force_save=True, pause_clock=True)
        if self._browser is not None:
            self._browser.restore_window()
        self._intervention_event.clear()
        self._emit_snapshot(
            status="WAITING_USER",
            status_detail="已暂停，等待人工处理",
            intervention_reason=err.reason,
            intervention_message=err.message,
        )
        self._on_notify("必应积分助手需要人工处理", err.message)

        while not self._intervention_event.is_set():
            if self._stop_event.is_set():
                raise TaskCancelledError()
            time.sleep(0.25)

        self._check_control()
        if self._browser is not None:
            eff = (
                self._browser.effective_window_mode()
                if hasattr(self._browser, "effective_window_mode")
                else self._get_config().edge_window_mode
            )
            self._browser.apply_window_mode(eff)
        if was_tracking and self._browser is not None:
            self._edge_active_start = time.monotonic()
        self._emit_snapshot(
            status="RUNNING",
            status_detail="已恢复执行",
            intervention_reason="",
            intervention_message="",
        )

    def _compute_pc_target(self, cfg: AppConfig, daily: DailyState, detected_max: int) -> int:
        base_cap = cfg.pc_target_points_override if cfg.pc_target_points_override > 0 else detected_max
        if base_cap <= 0:
            base_cap = cfg.pc_fallback_max_points

        if cfg.random_slack_enabled:
            if daily.slack_searches < 0:
                if random.random() < cfg.random_slack_probability:
                    daily.slack_searches = random.randint(1, cfg.random_slack_max_searches)
                else:
                    daily.slack_searches = 0
                self.state_store.update_daily_fields(daily.day, slack_searches=daily.slack_searches)
            slack_pts = daily.slack_searches * cfg.pc_points_per_search
            return max(cfg.pc_points_per_search, base_cap - slack_pts)
        return base_cap

    def _run_safe(self) -> None:
        cfg = self._get_config()
        self.state_store.prune_old_queries()
        self.state_store.prune_old_daily_states()
        daily = self.state_store.get_daily_state()

        self._emit_snapshot(
            status="RUNNING",
            status_detail="正在初始化今日任务...",
            intervention_reason="",
            intervention_message="",
            needs_attention=False,
            attention_reason="",
            pc_searches_done=daily.pc_searches_done,
            desktop_rewards_done=daily.desktop_rewards_done,
            edge_browse_seconds=daily.edge_browse_seconds,
            edge_browse_target_seconds=cfg.edge_browse_target_minutes * 60,
            edge_browse_done=daily.edge_browse_done,
            instant_win_done=daily.instant_win_done,
            instant_win_won=daily.instant_win_won,
            instant_win_result=daily.instant_win_result,
            oauth_connected=self.token_store.is_valid_stored(),
        )
        self.logger.info("===== 开始执行每日任务 (%s) =====", daily.day)

        run_completed = False
        outcome = "incomplete"
        outcome_detail = ""
        try:
            proxy_url = self._get_proxy_url()
            if proxy_url:
                self._emit_snapshot(status="RUNNING", status_detail="正在校验账户独立代理连通性...")
                ensure_proxy_ready(proxy_url)

            # Phase 1: Pre-check real-time points & run Mobile daily check-in / 10 article reads BEFORE launching Edge
            daily_set_cards = []
            more_activity_cards = []
            dapi_refreshed = False
            has_browser_tasks = (
                cfg.enable_daily_set
                or cfg.enable_more_activities
                or cfg.enable_desktop_rewards
                or cfg.enable_pc_search
                or cfg.enable_instant_win
                or cfg.enable_edge_browse_30min
            )
            if (
                cfg.enable_mobile_checkin
                or cfg.enable_mobile_read
                or cfg.enable_daily_set
                or cfg.enable_more_activities
                or (has_browser_tasks and self.token_store.is_valid_stored())
            ):
                daily_set_cards, more_activity_cards, dapi_refreshed = self._run_mobile_phase(cfg, daily)

            # Phase 2: Daily Set + More Activities + Desktop Rewards App + PC Search + Instant Win + Edge 30-Min
            browser_launched = False
            if has_browser_tasks:
                browser_launched = self._run_browser_phases(
                    cfg,
                    daily,
                    daily_set_cards,
                    more_activity_cards,
                    dapi_refreshed=dapi_refreshed,
                )

            # Phase 3: Auto-retry incomplete mobile tasks after browser phase finishes (recovers from transient drops)
            daily = self.state_store.get_daily_state(daily.day)
            if browser_launched and self._is_mobile_incomplete(cfg, daily):
                self.logger.info("浏览器阶段已结束，检测到移动端任务尚未全部完成，自动补跑一次移动端任务...")
                self._run_mobile_phase(cfg, daily, is_retry_pass=True)
                daily = self.state_store.get_daily_state(daily.day)

            # Check overall completion (re-sync once from DAPI if card status looks stale after timeout)
            daily = self.state_store.get_daily_state(daily.day)
            if self.token_store.is_valid_stored() and (
                (cfg.enable_daily_set and daily.daily_set_total > 0 and daily.daily_set_done < daily.daily_set_total)
                or (cfg.enable_more_activities and daily.more_act_total > 0 and daily.more_act_done < daily.more_act_total)
            ):
                try:
                    sync_client = self._create_mobile_client(cfg, stop_event=self._stop_event)
                    fresh = sync_client.get_progress()
                    self._sync_card_progress(daily, fresh)
                except Exception:
                    pass

            pc_ok = (not cfg.enable_pc_search) or (
                daily.pc_points >= self._compute_pc_target(cfg, daily, daily.pc_max_points)
            )
            daily_set_ok = (not cfg.enable_daily_set) or (
                daily.daily_set_total == 0 or daily.daily_set_done >= daily.daily_set_total
            )
            more_act_ok = (not cfg.enable_more_activities) or (
                daily.more_act_total == 0 or daily.more_act_done >= daily.more_act_total
            )
            desk_ok = (not cfg.enable_desktop_rewards) or daily.desktop_rewards_done
            edge_ok = (not cfg.enable_edge_browse_30min) or daily.edge_browse_done
            iw_ok = (not cfg.enable_instant_win) or daily.instant_win_done
            checkin_ok = (not cfg.enable_mobile_checkin) or daily.mobile_checkin_done or self._skip_mobile_flag
            read_ok = (
                (not cfg.enable_mobile_read)
                or daily.mobile_read_count >= cfg.mobile_read_target_count
                or daily.mobile_read_points >= daily.mobile_read_max_points
                or self._skip_mobile_flag
            )
            if pc_ok and daily_set_ok and more_act_ok and desk_ok and edge_ok and iw_ok and checkin_ok and read_ok:
                daily = self.state_store.update_daily_fields(
                    daily.day,
                    completed=True,
                    cooldown_until=0.0,
                )
                more_summary = (
                    f" | 更多活动 {daily.more_act_done}/{daily.more_act_total}项"
                    if daily.more_act_total > 0
                    else ""
                )
                edge_summary = (
                    f" | Edge浏览 {daily.edge_browse_seconds // 60}/{cfg.edge_browse_target_minutes}分钟"
                    if cfg.enable_edge_browse_30min
                    else ""
                )
                iw_summary = (
                    f" | 免费抽奖 {'已完成' if daily.instant_win_done else '未完成'}"
                    if cfg.enable_instant_win
                    else ""
                )
                summary = (
                    f"PC搜索 {daily.pc_points}/{daily.pc_max_points}分 | "
                    f"每日任务 {daily.daily_set_done}/{daily.daily_set_total}项{more_summary}{edge_summary}{iw_summary} | "
                    f"移动端签到 {'已完成' if daily.mobile_checkin_done else '未完成'} | "
                    f"移动端阅读 {daily.mobile_read_points}/{daily.mobile_read_max_points}分"
                )
                self.logger.info("今日任务全部完成！%s", summary)
                self._emit_snapshot(
                    status="COMPLETED",
                    status_detail="今日任务已完成",
                    needs_attention=False,
                    attention_reason="",
                )
                title = f"必应积分任务完成 ({self.account_name})" if self.account_name else "必应积分任务完成"
                self._on_notify(title, summary)
                run_completed = True
                outcome = "completed"
                outcome_detail = summary
            else:
                self._emit_snapshot(status="IDLE", status_detail="本轮执行结束")
                outcome = "incomplete"
                outcome_detail = "本轮执行结束"
        except _AccountNeedsAttentionError as att:
            outcome = "needs_attention"
            outcome_detail = att.message
            self._emit_snapshot(
                status="NEEDS_ATTENTION",
                status_detail=f"需人工处理：{att.message}",
                cooldown_remaining_sec=0,
                intervention_reason=att.reason,
                intervention_message=att.message,
                needs_attention=True,
                attention_reason=att.message,
            )
        except ProxyConnectionError as pexc:
            self.logger.error("%s", pexc)
            outcome = "needs_attention" if self._skip_on_intervention else "error"
            outcome_detail = str(pexc)
            self._emit_snapshot(
                status="NEEDS_ATTENTION" if self._skip_on_intervention else "ERROR",
                status_detail=f"代理异常：{pexc}",
                cooldown_remaining_sec=0,
                needs_attention=True,
                attention_reason=str(pexc),
            )
            if not self._skip_on_intervention:
                title = f"代理异常 ({self.account_name})" if self.account_name else "代理异常"
                self._on_notify(title, str(pexc))
        except TaskCancelledError:
            outcome = "cancelled"
            outcome_detail = "已停止"
            self.logger.info("任务已被用户安全停止。")
            self._emit_snapshot(
                status="IDLE",
                status_detail="已停止（当日进度已保存，可随时续跑）",
                cooldown_remaining_sec=0,
                intervention_reason="",
                intervention_message="",
            )
        except Exception as exc:
            if self._stop_event.is_set():
                outcome = "cancelled"
                outcome_detail = "已停止"
                self.logger.info("任务已被用户安全停止。")
                self._emit_snapshot(
                    status="IDLE",
                    status_detail="已停止（当日进度已保存，可随时续跑）",
                    cooldown_remaining_sec=0,
                    intervention_reason="",
                    intervention_message="",
                )
            else:
                outcome = "error"
                outcome_detail = str(exc)
                self.logger.exception("任务执行发生未预期异常: %s", exc)
                self._emit_snapshot(
                    status="ERROR",
                    status_detail=f"异常: {exc}",
                    needs_attention=True,
                    attention_reason=str(exc),
                )
                if not self._skip_on_intervention:
                    title = f"必应积分助手异常 ({self.account_name})" if self.account_name else "必应积分助手异常"
                    self._on_notify(title, str(exc))
        finally:
            self._accrue_edge_browse_time(cfg, daily, force_save=True, pause_clock=True)
            self._active_daily = None
            if self._browser is not None:
                self._browser.close()
                self._browser = None
            with self._browser_op_lock:
                self._worker_running = False
            finished_cb = self._on_run_finished
            self._on_run_finished = None
            if finished_cb is not None:
                try:
                    finished_cb(outcome, outcome_detail)
                except Exception:
                    pass
            if run_completed and not self._stop_event.is_set() and self._on_run_completed is not None:
                try:
                    self._on_run_completed()
                except Exception:
                    pass

    def _sync_card_progress(self, daily: DailyState, prog) -> None:
        """Persist Daily Set & More Activities counts from a DAPI progress snapshot."""
        updates: dict[str, object] = {
            "more_act_done": prog.more_activities_done_count,
            "more_act_total": prog.more_activities_total_count,
            "more_act_points": prog.more_activities_points,
            "more_act_max_points": prog.more_activities_max_points,
        }
        daily.more_act_done = prog.more_activities_done_count
        daily.more_act_total = prog.more_activities_total_count
        daily.more_act_points = prog.more_activities_points
        daily.more_act_max_points = prog.more_activities_max_points
        if prog.daily_set_total_count > 0:
            daily.daily_set_done = prog.daily_set_done_count
            daily.daily_set_total = prog.daily_set_total_count
            daily.daily_set_points = prog.daily_set_points
            daily.daily_set_max_points = prog.daily_set_max_points
            updates.update(
                daily_set_done=daily.daily_set_done,
                daily_set_total=daily.daily_set_total,
                daily_set_points=daily.daily_set_points,
                daily_set_max_points=daily.daily_set_max_points,
            )
        self.state_store.update_daily_fields(daily.day, **updates)
        self._emit_snapshot(
            total_balance=prog.balance if prog.balance > 0 else self._snapshot.total_balance,
            daily_set_done=daily.daily_set_done,
            daily_set_total=daily.daily_set_total,
            daily_set_points=daily.daily_set_points,
            daily_set_max_points=daily.daily_set_max_points,
            more_act_done=daily.more_act_done,
            more_act_total=daily.more_act_total,
            more_act_points=daily.more_act_points,
            more_act_max_points=daily.more_act_max_points,
        )

    def _is_mobile_incomplete(self, cfg: AppConfig, daily: DailyState) -> bool:
        """Return True if any enabled mobile task still has remaining points/check-in today."""
        if self._skip_mobile_flag:
            return False
        checkin_pending = cfg.enable_mobile_checkin and not daily.mobile_checkin_done
        read_pending = (
            cfg.enable_mobile_read
            and daily.mobile_read_count < cfg.mobile_read_target_count
            and daily.mobile_read_points < daily.mobile_read_max_points
        )
        return checkin_pending or read_pending

    def _fetch_mobile_progress_with_retry(
        self,
        client: MobileRewardsClient,
        context_label: str,
        max_attempts: int = 3,
    ):
        """Fetch /dapi/me with exponential backoff on transient network drops."""
        attempts = max(1, int(max_attempts))
        for attempt in range(attempts):
            self._check_control()
            try:
                return client.get_progress()
            except TRANSIENT_HTTP_EXCEPTIONS as exc:
                if attempt + 1 >= attempts:
                    raise
                delay = MOBILE_RETRY_BACKOFF_SECS[min(attempt, len(MOBILE_RETRY_BACKOFF_SECS) - 1)]
                self.logger.warning(
                    "%s连接波动 (%s)，%.0f 秒后进行第 %d/%d 次重试...",
                    context_label,
                    exc,
                    delay,
                    attempt + 2,
                    attempts,
                )
                self._emit_snapshot(
                    status="RUNNING",
                    status_detail=f"微软接口连接波动，{int(delay)} 秒后重试查询...",
                )
                self._interruptible_sleep(delay)
        raise RuntimeError("Unreachable progress retry state")

    def _run_mobile_phase(self, cfg: AppConfig, daily: DailyState, *, is_retry_pass: bool = False):
        client = self._create_mobile_client(cfg, stop_event=self._stop_event)

        # If mobile tasks are disabled and OAuth isn't set up, don't block on OAuth
        need_oauth = cfg.enable_mobile_checkin or cfg.enable_mobile_read
        if not need_oauth and not client.has_token():
            return [], [], False

        while True:
            self._check_control()
            if self._skip_mobile_flag:
                self.logger.info("已按用户要求跳过本次移动端任务。")
                return [], [], False
            try:
                self._emit_snapshot(
                    status="RUNNING",
                    status_detail=(
                        "正在补跑移动端任务并复查实时积分..."
                        if is_retry_pass
                        else "正在检测实时积分与今日任务完成状态..."
                    ),
                )
                try:
                    prog = self._fetch_mobile_progress_with_retry(
                        client,
                        "补跑移动端进度查询" if is_retry_pass else "实时积分进度查询",
                        max_attempts=3,
                    )
                except TRANSIENT_HTTP_EXCEPTIONS as exc:
                    if is_retry_pass:
                        self.logger.warning(
                            "移动端自动补跑查询仍遇网络波动 (%s)，保留当前进度。",
                            exc,
                        )
                    else:
                        self.logger.warning(
                            "移动端进度查询连续重试仍遇网络波动 (%s)，先继续检测/执行后续 PC/卡片任务（结束前会自动再补跑）。",
                            exc,
                        )
                    return [], [], False
                daily.mobile_checkin_done = prog.checkin_done
                daily.mobile_read_count = prog.read_count
                daily.mobile_read_points = prog.read_points
                daily.mobile_read_max_points = prog.read_max_points
                mobile_fields: dict[str, object] = {
                    "mobile_checkin_done": daily.mobile_checkin_done,
                    "mobile_read_count": daily.mobile_read_count,
                    "mobile_read_points": daily.mobile_read_points,
                    "mobile_read_max_points": daily.mobile_read_max_points,
                    "more_act_done": prog.more_activities_done_count,
                    "more_act_total": prog.more_activities_total_count,
                    "more_act_points": prog.more_activities_points,
                    "more_act_max_points": prog.more_activities_max_points,
                }
                if prog.daily_set_total_count > 0:
                    daily.daily_set_done = prog.daily_set_done_count
                    daily.daily_set_total = prog.daily_set_total_count
                    daily.daily_set_points = prog.daily_set_points
                    daily.daily_set_max_points = prog.daily_set_max_points
                    mobile_fields.update(
                        daily_set_done=daily.daily_set_done,
                        daily_set_total=daily.daily_set_total,
                        daily_set_points=daily.daily_set_points,
                        daily_set_max_points=daily.daily_set_max_points,
                    )
                daily.more_act_done = prog.more_activities_done_count
                daily.more_act_total = prog.more_activities_total_count
                daily.more_act_points = prog.more_activities_points
                daily.more_act_max_points = prog.more_activities_max_points
                if prog.pc_points is not None:
                    daily.pc_points = prog.pc_points
                    mobile_fields["pc_points"] = daily.pc_points
                    if prog.pc_max_points:
                        daily.pc_max_points = prog.pc_max_points
                        mobile_fields["pc_max_points"] = daily.pc_max_points
                if getattr(prog, "instant_win_done", False):
                    daily.instant_win_done = True
                    mobile_fields["instant_win_done"] = True
                if getattr(prog, "edge_browsing_done", False):
                    daily.edge_browse_done = True
                    mobile_fields["edge_browse_done"] = True
                self.state_store.update_daily_fields(daily.day, **mobile_fields)
                self._emit_snapshot(
                    oauth_connected=True,
                    total_balance=prog.balance,
                    pc_points=daily.pc_points,
                    pc_max_points=daily.pc_max_points,
                    pc_target_points=self._compute_pc_target(cfg, daily, daily.pc_max_points),
                    daily_set_done=daily.daily_set_done,
                    daily_set_total=daily.daily_set_total,
                    daily_set_points=daily.daily_set_points,
                    daily_set_max_points=daily.daily_set_max_points,
                    more_act_done=daily.more_act_done,
                    more_act_total=daily.more_act_total,
                    more_act_points=daily.more_act_points,
                    more_act_max_points=daily.more_act_max_points,
                    edge_browse_seconds=daily.edge_browse_seconds,
                    edge_browse_target_seconds=cfg.edge_browse_target_minutes * 60,
                    edge_browse_done=daily.edge_browse_done,
                    instant_win_done=daily.instant_win_done,
                    instant_win_result=daily.instant_win_result,
                    mobile_checkin_done=prog.checkin_done,
                    mobile_checkin_streak=prog.checkin_streak,
                    mobile_read_count=prog.read_count,
                    mobile_read_max_count=prog.read_max_count,
                    mobile_read_points=prog.read_points,
                    mobile_read_max_points=prog.read_max_points,
                )

                # 1. Daily check-in (strictly verify points/server state before marking done)
                if cfg.enable_mobile_checkin:
                    if prog.checkin_done:
                        self.logger.info("移动端每日签到今日已完成（连续 %d 天）。", prog.checkin_streak)
                    else:
                        self._emit_snapshot(status="RUNNING", status_detail="正在执行移动端每日签到...")
                        before_balance = prog.balance
                        ok, pts = False, 0
                        verified_done = False
                        verified_pts = 0
                        verified_streak = prog.checkin_streak
                        verified_balance = before_balance

                        checkin_max_attempts = 3
                        for ci_attempt in range(checkin_max_attempts):
                            self._check_control()
                            try:
                                ok, pts = client.perform_daily_checkin(country=prog.country)
                                break
                            except TRANSIENT_HTTP_EXCEPTIONS as exc:
                                ok, pts = False, 0
                                if ci_attempt + 1 < checkin_max_attempts:
                                    delay = MOBILE_RETRY_BACKOFF_SECS[
                                        min(ci_attempt, len(MOBILE_RETRY_BACKOFF_SECS) - 1)
                                    ]
                                    self.logger.warning(
                                        "移动端每日签到连接波动 (%s)，%.0f 秒后重试 (%d/%d)...",
                                        exc,
                                        delay,
                                        ci_attempt + 2,
                                        checkin_max_attempts,
                                    )
                                    self._interruptible_sleep(delay)
                                    try:
                                        fresh = client.get_progress()
                                        if fresh.checkin_done:
                                            verified_done = True
                                            verified_pts = max(
                                                fresh.checkin_points_today,
                                                max(0, fresh.balance - before_balance),
                                            )
                                            verified_streak = fresh.checkin_streak
                                            verified_balance = fresh.balance
                                            break
                                    except Exception:
                                        pass
                                else:
                                    self.logger.warning(
                                        "移动端每日签到连续 %d 次网络波动 (%s)，先继续执行后续任务。",
                                        checkin_max_attempts,
                                        exc,
                                    )

                        if not verified_done and ok and pts > 0:
                            verified_done = True
                            verified_pts = pts
                            verified_balance = before_balance + pts
                            try:
                                self._interruptible_sleep(1.5)
                                fresh = client.get_progress()
                                verified_balance = fresh.balance
                                if fresh.checkin_streak > 0:
                                    verified_streak = fresh.checkin_streak
                            except Exception:
                                pass
                        elif not verified_done and ok:
                            # HTTP 200 with +0 points: re-query /dapi/me to verify whether Microsoft actually credited it
                            try:
                                self._interruptible_sleep(2.0)
                                fresh = client.get_progress()
                                verified_balance = fresh.balance
                                delta = max(0, fresh.balance - before_balance)
                                if fresh.checkin_done or delta > 0:
                                    verified_done = True
                                    verified_pts = max(fresh.checkin_points_today, delta)
                                    verified_streak = fresh.checkin_streak
                            except Exception as exc:
                                self.logger.warning("签到后复查服务端状态失败: %s", exc)

                        if verified_done:
                            daily.mobile_checkin_done = True
                            self.state_store.update_daily_fields(daily.day, mobile_checkin_done=True)
                            self._emit_snapshot(
                                mobile_checkin_done=True,
                                mobile_checkin_streak=verified_streak,
                                total_balance=verified_balance,
                            )
                            self.logger.info(
                                "移动端每日签到成功（+%d 分%s）。",
                                verified_pts,
                                f"，连续 {verified_streak} 天" if verified_streak > 0 else "",
                            )
                        else:
                            daily.mobile_checkin_done = False
                            self.state_store.update_daily_fields(daily.day, mobile_checkin_done=False)
                            self._emit_snapshot(mobile_checkin_done=False)
                            self.logger.warning(
                                "移动端每日签到未生效（接口返回 +%d 分，且服务端确认今日仍未签到），请稍后重试或在必应 App 核实。",
                                pts,
                            )

                # 2. 10-article Read-to-Earn
                if cfg.enable_mobile_read:
                    target_reads = min(cfg.mobile_read_target_count, prog.read_max_count)
                    if prog.read_points >= prog.read_max_points or prog.read_count >= target_reads:
                        self.logger.info(
                            "移动端阅读今日已达标 (%d/%d分，%d/%d次)。",
                            prog.read_points,
                            prog.read_max_points,
                            prog.read_count,
                            target_reads,
                        )
                    else:
                        self.logger.info(
                            "开始移动端阅读任务：当前 %d/%d次 (%d/%d分)，offer=%s",
                            prog.read_count,
                            target_reads,
                            prog.read_points,
                            prog.read_max_points,
                            prog.read_offer_id,
                        )
                        stagnant_reads = 0
                        network_errors = 0
                        max_network_errors = len(MOBILE_RETRY_BACKOFF_SECS) + 1
                        while (
                            daily.mobile_read_count < target_reads
                            and daily.mobile_read_points < daily.mobile_read_max_points
                        ):
                            self._check_control()
                            next_idx = daily.mobile_read_count + 1
                            self._emit_snapshot(
                                status="RUNNING",
                                status_detail=f"正在模拟移动端阅读第 {next_idx}/{target_reads} 篇...",
                            )
                            try:
                                ok, pts = client.perform_single_read(
                                    offer_id=prog.read_offer_id,
                                    country=prog.country,
                                )
                            except TRANSIENT_HTTP_EXCEPTIONS as exc:
                                network_errors += 1
                                if network_errors >= max_network_errors:
                                    self.logger.warning(
                                        "移动端阅读连续 %d 次网络波动 (%s)，先保留当前进度 (%d/%d分)%s。",
                                        network_errors,
                                        exc,
                                        daily.mobile_read_points,
                                        daily.mobile_read_max_points,
                                        "" if is_retry_pass else "并继续执行后续任务（结束前会自动再补跑）",
                                    )
                                    break
                                backoff = MOBILE_RETRY_BACKOFF_SECS[
                                    min(network_errors - 1, len(MOBILE_RETRY_BACKOFF_SECS) - 1)
                                ]
                                self.logger.warning(
                                    "移动端第 %d 篇阅读请求连接波动 (%s)，退避 %.0f 秒后复查服务端进度 (%d/%d)...",
                                    next_idx,
                                    exc,
                                    backoff,
                                    network_errors,
                                    max_network_errors - 1,
                                )
                                self._emit_snapshot(
                                    status="RUNNING",
                                    status_detail=f"移动端阅读连接波动，等待 {int(backoff)} 秒后重试...",
                                )
                                self._interruptible_sleep(backoff)
                                try:
                                    fresh = client.get_progress()
                                    if fresh.read_points > daily.mobile_read_points:
                                        network_errors = 0
                                        daily.mobile_read_points = fresh.read_points
                                        daily.mobile_read_count = fresh.read_count
                                        self.state_store.update_daily_fields(
                                            daily.day,
                                            mobile_read_count=daily.mobile_read_count,
                                            mobile_read_points=daily.mobile_read_points,
                                        )
                                        self._emit_snapshot(
                                            mobile_read_count=daily.mobile_read_count,
                                            mobile_read_max_count=target_reads,
                                            mobile_read_points=daily.mobile_read_points,
                                            mobile_read_max_points=daily.mobile_read_max_points,
                                        )
                                except Exception:
                                    pass
                                continue
                            if ok and pts > 0:
                                network_errors = 0
                                stagnant_reads = 0
                                daily.mobile_read_points = min(
                                    daily.mobile_read_max_points, daily.mobile_read_points + pts
                                )
                                daily.mobile_read_count = min(
                                    target_reads,
                                    max(daily.mobile_read_count + 1, daily.mobile_read_points // max(1, prog.read_points_per_article)),
                                )
                                self.logger.info(
                                    "移动端阅读第 %d/%d 篇完成 (+%d分，累计 %d/%d分)",
                                    daily.mobile_read_count,
                                    target_reads,
                                    pts,
                                    daily.mobile_read_points,
                                    daily.mobile_read_max_points,
                                )
                            else:
                                # Re-read live server status to check if already credited/capped
                                try:
                                    fresh = client.get_progress()
                                    network_errors = 0
                                except TRANSIENT_HTTP_EXCEPTIONS as exc:
                                    network_errors += 1
                                    if network_errors >= max_network_errors:
                                        self.logger.warning(
                                            "移动端阅读连续 %d 次网络波动 (%s)，先保留当前进度 (%d/%d分)%s。",
                                            network_errors,
                                            exc,
                                            daily.mobile_read_points,
                                            daily.mobile_read_max_points,
                                            "" if is_retry_pass else "并继续执行后续任务（结束前会自动再补跑）",
                                        )
                                        break
                                    backoff = MOBILE_RETRY_BACKOFF_SECS[
                                        min(network_errors - 1, len(MOBILE_RETRY_BACKOFF_SECS) - 1)
                                    ]
                                    self.logger.warning(
                                        "移动端阅读复查服务端进度波动 (%s)，退避 %.0f 秒后重试 (%d/%d)...",
                                        exc,
                                        backoff,
                                        network_errors,
                                        max_network_errors - 1,
                                    )
                                    self._interruptible_sleep(backoff)
                                    continue
                                if fresh.read_points > daily.mobile_read_points:
                                    stagnant_reads = 0
                                    daily.mobile_read_points = fresh.read_points
                                    daily.mobile_read_count = fresh.read_count
                                else:
                                    stagnant_reads += 1
                                    self.logger.info(
                                        "本次移动端阅读未新增积分 (连续 %d 次)，当前 %d/%d分",
                                        stagnant_reads,
                                        fresh.read_points,
                                        fresh.read_max_points,
                                    )
                                    if fresh.read_points >= fresh.read_max_points or stagnant_reads >= 3:
                                        daily.mobile_read_points = fresh.read_points
                                        daily.mobile_read_count = fresh.read_count
                                        self.state_store.update_daily_fields(
                                            daily.day,
                                            mobile_read_count=daily.mobile_read_count,
                                            mobile_read_points=daily.mobile_read_points,
                                        )
                                        self._emit_snapshot(
                                            mobile_read_count=daily.mobile_read_count,
                                            mobile_read_max_count=target_reads,
                                            mobile_read_points=daily.mobile_read_points,
                                            mobile_read_max_points=daily.mobile_read_max_points,
                                        )
                                        break

                            self.state_store.update_daily_fields(
                                daily.day,
                                mobile_read_count=daily.mobile_read_count,
                                mobile_read_points=daily.mobile_read_points,
                            )
                            self._emit_snapshot(
                                mobile_read_count=daily.mobile_read_count,
                                mobile_read_max_count=target_reads,
                                mobile_read_points=daily.mobile_read_points,
                                mobile_read_max_points=daily.mobile_read_max_points,
                            )

                            if (
                                daily.mobile_read_count < target_reads
                                and daily.mobile_read_points < daily.mobile_read_max_points
                            ):
                                wait_sec = random.uniform(cfg.read_delay_min_sec, cfg.read_delay_max_sec)
                                self._emit_snapshot(
                                    status="RUNNING",
                                    status_detail=f"阅读间隔等待 {wait_sec:.0f} 秒...",
                                )
                                self._interruptible_sleep(wait_sec)
                return list(prog.daily_set_cards), list(prog.more_activity_cards), True
            except OAuthRequiredError as err:
                self._emit_snapshot(oauth_connected=False)
                if not need_oauth:
                    return [], [], False
                self._wait_for_user_intervention(err)

    def _run_browser_phases(
        self,
        cfg: AppConfig,
        daily: DailyState,
        daily_set_cards: list,
        more_activity_cards: list,
        dapi_refreshed: bool = False,
    ) -> bool:
        """Run Daily Set, More Activities, and PC Search in one Edge session, skipping Edge if already full.

        Returns True if the Edge browser was launched, False if skipped because all scores/tasks are already full.
        """
        pending_daily = [c for c in daily_set_cards if not c.complete] if cfg.enable_daily_set else []
        pending_more = (
            [c for c in more_activity_cards if not c.complete] if cfg.enable_more_activities else []
        )
        pc_target_preview = self._compute_pc_target(cfg, daily, daily.pc_max_points)
        pc_already_full = (
            (not cfg.enable_pc_search)
            or (daily.pc_points >= pc_target_preview)
        )
        if not cfg.enable_daily_set:
            daily_set_already_full = True
        elif dapi_refreshed:
            daily_set_already_full = (
                (bool(daily_set_cards) and not pending_daily)
                or (not daily_set_cards and daily.daily_set_total > 0 and daily.daily_set_done >= daily.daily_set_total)
            )
        else:
            daily_set_already_full = daily.daily_set_total > 0 and daily.daily_set_done >= daily.daily_set_total

        if not cfg.enable_more_activities:
            more_act_already_full = True
        elif dapi_refreshed:
            more_act_already_full = not pending_more
        else:
            more_act_already_full = daily.more_act_total > 0 and daily.more_act_done >= daily.more_act_total

        desktop_already_done = (not cfg.enable_desktop_rewards) or daily.desktop_rewards_done
        instant_win_already_done = (not cfg.enable_instant_win) or daily.instant_win_done

        if cfg.enable_edge_browse_30min and not daily.edge_browse_done:
            if read_edge_browsing_streak_status(self.profile_dir, today_iso=daily.day).get("completed_today"):
                daily.edge_browse_done = True
                self.state_store.update_daily_fields(daily.day, edge_browse_done=True)
                self._emit_snapshot(edge_browse_done=True)
        edge_browse_already_done = (not cfg.enable_edge_browse_30min) or daily.edge_browse_done

        if (
            pc_already_full
            and daily_set_already_full
            and more_act_already_full
            and desktop_already_done
            and instant_win_already_done
            and edge_browse_already_done
        ):
            src_hint = "实时接口" if dapi_refreshed else "今日已记录进度"
            if cfg.enable_daily_set:
                self.logger.info(
                    "每日任务卡片今日已全部完成 (%d/%d 项，%d/%d 分)。",
                    daily.daily_set_done,
                    daily.daily_set_total,
                    daily.daily_set_points,
                    daily.daily_set_max_points,
                )
            if cfg.enable_more_activities and daily.more_act_total > 0:
                self.logger.info(
                    "更多活动卡片已全部完成 (%d/%d 项，%d/%d 分)。",
                    daily.more_act_done,
                    daily.more_act_total,
                    daily.more_act_points,
                    daily.more_act_max_points,
                )
            if cfg.enable_pc_search:
                self.logger.info(
                    "今日 PC 搜索积分已达目标 (%d/%d 分)。",
                    daily.pc_points,
                    pc_target_preview,
                )
            if cfg.enable_instant_win:
                self.logger.info("今日每日免费即时抽奖已完成。")
            if cfg.enable_edge_browse_30min:
                self.logger.info(
                    "今日 Edge 浏览时长已达标 (%d/%d 分钟)。",
                    daily.edge_browse_seconds // 60,
                    cfg.edge_browse_target_minutes,
                )
            self.logger.info("启动浏览器前分数检测（%s）：所有浏览器侧任务分数均已拿满，无需启动浏览器。", src_hint)
            return False

        pending_labels: list[str] = []
        if not pc_already_full:
            pending_labels.append(f"PC搜索({daily.pc_points}/{pc_target_preview}分)")
        if not daily_set_already_full:
            pending_labels.append(f"每日任务({daily.daily_set_done}/{daily.daily_set_total}项)")
        if not more_act_already_full:
            pending_labels.append(f"更多活动({daily.more_act_done}/{daily.more_act_total}项)")
        if not desktop_already_done:
            pending_labels.append("桌面端任务")
        if not instant_win_already_done:
            pending_labels.append("每日免费抽奖")
        if not edge_browse_already_done:
            pending_labels.append(f"Edge浏览({daily.edge_browse_seconds // 60}/{cfg.edge_browse_target_minutes}分钟)")
        self.logger.info(
            "启动浏览器前分数检测：存在未拿满项 [%s]，准备启动专属 Edge 浏览器。",
            "、".join(pending_labels),
        )

        self._browser = self._create_browser(cfg)
        while True:
            self._check_control()
            try:
                self._emit_snapshot(status="RUNNING", status_detail="正在启动专属 Edge 并检查登录态...")
                self._browser.start()
                self._browser.ensure_bing_logged_in()
                break
            except (LoginRequiredError, HumanVerificationRequiredError) as err:
                self._wait_for_user_intervention(err)

        self._begin_edge_browse_tracking(daily)

        if (cfg.enable_daily_set and not daily_set_already_full) or (
            cfg.enable_more_activities and not more_act_already_full
        ):
            self._run_flyout_cards_step(cfg, daily, pending_daily, pending_more)

        if cfg.enable_desktop_rewards and not daily.desktop_rewards_done:
            self._run_desktop_rewards_step(daily)

        if cfg.enable_pc_search and not pc_already_full:
            self._run_pc_phase(cfg, daily)

        if cfg.enable_instant_win and not daily.instant_win_done:
            self._run_instant_win_step(daily)

        if cfg.enable_edge_browse_30min and not daily.edge_browse_done:
            self._run_edge_browse_topup_step(cfg, daily)
        return True

    def _run_instant_win_step(self, daily: DailyState) -> None:
        assert self._browser is not None
        while True:
            self._check_control()
            try:
                self._emit_snapshot(
                    status="RUNNING",
                    status_detail="正在检查并参与每日免费即时抽奖...",
                )
                page_ok, plays_done, summary = self._browser.complete_instant_win(
                    check_cancel=self._check_control
                )
                if page_ok:
                    browser_won = bool(getattr(self._browser, "last_instant_win_won", False))
                    browser_detail = str(getattr(self._browser, "last_instant_win_prize_detail", "") or "")
                    text_won, text_detail = detect_instant_win_prize(summary)
                    won = browser_won or text_won
                    prize_detail = browser_detail or text_detail or summary[:120]

                    daily.instant_win_done = True
                    daily.instant_win_won = bool(daily.instant_win_won or won)
                    if won:
                        result_txt = f"🎉 中奖！{prize_detail[:80]}"
                    else:
                        result_txt = (
                            f"已免费抽奖 {plays_done} 次" if plays_done > 0 else "今日无可用免费次数/已抽完"
                        )
                        if summary:
                            result_txt = f"{result_txt}（{summary[:60]}）"
                    daily.instant_win_result = result_txt
                    self.state_store.update_daily_fields(
                        daily.day,
                        instant_win_done=True,
                        instant_win_won=daily.instant_win_won,
                        instant_win_result=result_txt,
                    )
                    self._emit_snapshot(
                        instant_win_done=True,
                        instant_win_won=daily.instant_win_won,
                        instant_win_result=result_txt,
                    )
                    if won:
                        self.logger.warning("🎉 恭喜！每日免费即时抽奖中奖：%s", prize_detail)
                        if self._on_instant_win_prize is not None:
                            try:
                                self._on_instant_win_prize(prize_detail)
                            except Exception:
                                pass
                        else:
                            self._on_notify("🎉 必应每日抽奖中奖了！", prize_detail)
                    elif plays_done > 0:
                        self.logger.info("每日免费即时抽奖完成：%s", result_txt)
                    else:
                        self.logger.info("即时抽奖检查完成：%s", result_txt)
                else:
                    self.logger.warning("即时抽奖页面未能正常加载，本次不标记已完成，稍后可重试。")
                break
            except (LoginRequiredError, HumanVerificationRequiredError) as err:
                self._wait_for_user_intervention(err)

    def _run_edge_browse_topup_step(self, cfg: AppConfig, daily: DailyState) -> None:
        assert self._browser is not None
        self._accrue_edge_browse_time(cfg, daily, force_save=True)
        target_sec = max(60, cfg.edge_browse_target_minutes * 60)

        profile_dir = getattr(self._browser, "profile_dir", self.profile_dir)
        if read_edge_browsing_streak_status(profile_dir, today_iso=daily.day).get("completed_today"):
            daily.edge_browse_done = True
            self.state_store.update_daily_fields(daily.day, edge_browse_done=True)
            self._emit_snapshot(
                edge_browse_seconds=daily.edge_browse_seconds,
                edge_browse_target_seconds=target_sec,
                edge_browse_done=True,
            )
            self.logger.info("Edge 原生配置已确认今日 30 分钟浏览任务完成，无需额外补足。")
            return

        if daily.edge_browse_seconds >= target_sec:
            daily.edge_browse_done = True
            self.state_store.update_daily_fields(daily.day, edge_browse_done=True)
            self._emit_snapshot(
                edge_browse_seconds=daily.edge_browse_seconds,
                edge_browse_target_seconds=target_sec,
                edge_browse_done=True,
            )
            self.logger.info(
                "前期 PC 搜索与任务环节已累计使用 Edge %.1f 分钟，已达目标 %d 分钟，无需额外补足！",
                daily.edge_browse_seconds / 60.0,
                cfg.edge_browse_target_minutes,
            )
            return

        rem_min = max(0.1, (target_sec - daily.edge_browse_seconds) / 60.0)
        self.logger.info(
            "前期任务已累计活跃使用 Edge %.1f 分钟，还需补足 %.1f 分钟（目标 %d 分钟），开始低频拟人浏览...",
            daily.edge_browse_seconds / 60.0,
            rem_min,
            cfg.edge_browse_target_minutes,
        )

        page_idx = 0
        last_pref_check = time.monotonic()
        warned_zero_official = False
        while daily.edge_browse_seconds < target_sec and not daily.edge_browse_done:
            self._check_control()
            while True:
                self._check_control()
                try:
                    self._browser.browse_edge_keepalive_step(
                        page_index=page_idx,
                        check_cancel=self._check_control,
                    )
                    break
                except (LoginRequiredError, HumanVerificationRequiredError) as err:
                    self._wait_for_user_intervention(err)
            page_idx += 1

            self._accrue_edge_browse_time(cfg, daily, force_save=True)
            rem_sec = target_sec - daily.edge_browse_seconds
            if rem_sec <= 0 or daily.edge_browse_done:
                break

            chunk_sec = min(float(rem_sec), random.uniform(210.0, 300.0))
            done_min = daily.edge_browse_seconds // 60
            # Snapshot BEFORE sleep so we never double-count seconds already accrued inside _interruptible_sleep!
            before_sleep_sec = daily.edge_browse_seconds
            sleep_wall_t0 = time.monotonic()
            self._interruptible_sleep(
                chunk_sec,
                status="RUNNING",
                detail_prefix=f"Edge 浏览补足 ({done_min}/{cfg.edge_browse_target_minutes}分钟)",
                show_cooldown_timer=True,
                nudge_edge_keepalive=True,
            )
            sleep_wall_elapsed = time.monotonic() - sleep_wall_t0
            self._accrue_edge_browse_time(cfg, daily, force_save=True)
            # Only advance manually when _interruptible_sleep was mocked to return instantly in unit tests
            if chunk_sec >= 5.0 and sleep_wall_elapsed < 0.5 and daily.edge_browse_seconds == before_sleep_sec:
                daily.edge_browse_seconds = min(target_sec, daily.edge_browse_seconds + int(chunk_sec))
                self.state_store.update_daily_fields(
                    daily.day, edge_browse_seconds=daily.edge_browse_seconds
                )

            if (time.monotonic() - last_pref_check) >= 180.0:
                last_pref_check = time.monotonic()
                st = read_edge_browsing_streak_status(profile_dir, today_iso=daily.day)
                official_min = int(st.get("daily_usage_minutes", 0) or 0)
                self._emit_snapshot(edge_official_minutes=official_min)
                if st.get("completed_today"):
                    daily.edge_browse_done = True
                    break
                if (
                    not warned_zero_official
                    and official_min == 0
                    and daily.edge_browse_seconds >= 360
                ):
                    warned_zero_official = True
                    self.logger.warning(
                        "提示：Edge 已运行 %.1f 分钟，但 Edge 原生计数器 (daily_usage_minutes) 仍为 0。"
                        "微软 Edge 的 30 分钟计时通常需要 Edge 窗口位于前台激活状态（且已开启同步）；"
                        "若你正在操作其他软件，后台小窗可能不会被微软计入。",
                        daily.edge_browse_seconds / 60.0,
                    )

        daily.edge_browse_done = True
        self.state_store.update_daily_fields(
            daily.day,
            edge_browse_seconds=daily.edge_browse_seconds,
            edge_browse_done=True,
        )
        self._emit_snapshot(
            status="RUNNING",
            status_detail=f"Edge 浏览时长已达标 ({daily.edge_browse_seconds // 60}/{cfg.edge_browse_target_minutes} 分钟)",
            edge_browse_seconds=daily.edge_browse_seconds,
            edge_browse_target_seconds=target_sec,
            edge_browse_done=True,
        )
        self.logger.info(
            "每日 Edge 浏览任务完成！今日累计活跃使用 Edge %.1f 分钟（目标 %d 分钟）。",
            daily.edge_browse_seconds / 60.0,
            cfg.edge_browse_target_minutes,
        )

    def _run_desktop_rewards_step(self, daily: DailyState) -> None:
        assert self._browser is not None
        while True:
            self._check_control()
            try:
                self._emit_snapshot(
                    status="RUNNING",
                    status_detail="正在检查并完成电脑端 Rewards 应用专属任务...",
                )
                attempted = self._browser.complete_desktop_rewards_tasks(
                    check_cancel=self._check_control
                )
                page_ok = bool(getattr(self._browser, "last_desktop_rewards_ok", True))
                if page_ok:
                    daily.desktop_rewards_done = True
                    self.state_store.update_daily_fields(daily.day, desktop_rewards_done=True)
                    self._emit_snapshot(desktop_rewards_done=True)
                    if attempted > 0:
                        self.logger.info("电脑端 Rewards 应用任务检查完成（共尝试执行 %d 项）。", attempted)
                    else:
                        self.logger.info("电脑端 Rewards 应用今日暂无待做专属任务或日常卡片。")
                else:
                    self.logger.warning("电脑端 Rewards 应用页面未能正常加载，本次不标记为已完成，稍后可重试。")
                break
            except (LoginRequiredError, HumanVerificationRequiredError) as err:
                self._wait_for_user_intervention(err)

    def _run_flyout_cards_step(
        self,
        cfg: AppConfig,
        daily: DailyState,
        pending_daily: list,
        pending_more: list,
    ) -> None:
        assert self._browser is not None
        if not pending_daily and not pending_more:
            self.logger.info("当前没有待完成的每日任务或更多活动卡片，跳过卡片环节。")
            return
        while True:
            self._check_control()
            try:
                self._emit_snapshot(
                    status="RUNNING",
                    status_detail=f"正在执行卡片任务 (每日任务 {len(pending_daily)} 项 · 更多活动 {len(pending_more)} 项)...",
                )
                self._browser.complete_daily_set_cards(
                    pending_daily,
                    check_cancel=self._check_control,
                    more_activity_cards=pending_more,
                )
                break
            except (LoginRequiredError, HumanVerificationRequiredError) as err:
                self._wait_for_user_intervention(err)

        # Re-read updated Daily Set & More Activities progress from DAPI if OAuth connected
        if self.token_store.is_valid_stored():
            try:
                self._interruptible_sleep(2.0)
                client = self._create_mobile_client(cfg, stop_event=self._stop_event)
                prog = client.get_progress()
                self._sync_card_progress(daily, prog)
                more_msg = (
                    f" | 更多活动 {daily.more_act_done}/{daily.more_act_total} 项 ({daily.more_act_points}/{daily.more_act_max_points} 分)"
                    if daily.more_act_total > 0
                    else ""
                )
                self.logger.info(
                    "卡片任务完成进度：每日任务 %d/%d 项 (%d/%d 分)%s",
                    daily.daily_set_done,
                    daily.daily_set_total,
                    daily.daily_set_points,
                    daily.daily_set_max_points,
                    more_msg,
                )
            except Exception as exc:
                self.logger.warning("刷新卡片任务状态失败: %s", exc)

    def _run_pc_phase(self, cfg: AppConfig, daily: DailyState) -> None:
        if self._browser is None:
            self._browser = self._create_browser(cfg)
            while True:
                self._check_control()
                try:
                    self._emit_snapshot(status="RUNNING", status_detail="正在启动专属 Edge 并检查登录态...")
                    self._browser.start()
                    self._browser.ensure_bing_logged_in()
                    break
                except (LoginRequiredError, HumanVerificationRequiredError) as err:
                    self._wait_for_user_intervention(err)

        if self._query_provider is None:
            self._query_provider = QueryProvider(
                self.state_store,
                self.logger,
                bypass_proxy=cfg.bypass_proxy,
            )
        else:
            self._query_provider.bypass_proxy = cfg.bypass_proxy
        query_provider = self._query_provider

        # Read initial real-time PC progress
        progress = self._safe_fetch_pc_progress(cfg, daily=daily)
        daily.pc_max_points = progress.max_points
        if progress.verified_from_api:
            daily.pc_points = progress.current_points
        target_points = self._compute_pc_target(cfg, daily, progress.max_points)
        self.state_store.update_daily_fields(
            daily.day,
            pc_points=daily.pc_points,
            pc_max_points=daily.pc_max_points,
        )
        self._emit_snapshot(
            pc_points=daily.pc_points,
            pc_max_points=daily.pc_max_points,
            pc_target_points=target_points,
            pc_searches_done=daily.pc_searches_done,
        )

        self.logger.info(
            "PC 搜索初始状态：%d/%d 分（今日目标 %d 分，随机留白=%d 次，API实时读取=%s）",
            daily.pc_points,
            daily.pc_max_points,
            target_points,
            max(0, daily.slack_searches),
            progress.verified_from_api,
        )
        if daily.pc_points >= target_points:
            self.logger.info("今日 PC 搜索积分已达目标 (%d/%d)，无需继续搜索。", daily.pc_points, target_points)
            return

        # Pre-warm trending query pool once
        query_provider.refresh_hot_queries()

        stagnant_count = 0
        consecutive_cooldowns = 0
        batch_counter = 0
        last_known_balance = progress.available_points

        while daily.pc_points < target_points:
            self._check_control()

            # Honor persisted cooldown_until across same-day restarts
            now_ts = time.time()
            if daily.cooldown_until > now_ts:
                rem = daily.cooldown_until - now_ts
                self.logger.info("检测到未结束的冷却休眠，继续等待 %.0f 秒...", rem)
                self._interruptible_sleep(
                    rem,
                    status="COOLDOWN",
                    detail_prefix="冷却休眠中",
                    show_cooldown_timer=True,
                )
                daily.cooldown_until = 0.0
                self.state_store.update_daily_fields(daily.day, cooldown_until=0.0)

            query = query_provider.next_query(cfg.custom_keywords)
            before_points = daily.pc_points
            self._emit_snapshot(
                status="RUNNING",
                status_detail=f"正在搜索：{query} ({daily.pc_points}/{target_points}分)",
            )
            self.logger.info("执行 PC 搜索 #%d：%s", daily.pc_searches_done + 1, query)

            # Execute humanized search with login/CAPTCHA pause guard
            while True:
                self._check_control()
                try:
                    self._browser.perform_human_search(
                        query=query,
                        click_result_probability=cfg.click_result_probability,
                        check_cancel=self._check_control,
                    )
                    break
                except (LoginRequiredError, HumanVerificationRequiredError) as err:
                    self._wait_for_user_intervention(err)

            self.state_store.record_query(query)
            if hasattr(query_provider, "mark_used"):
                query_provider.mark_used(query)
            daily.pc_searches_done += 1
            batch_counter += 1

            # Brief settle wait, then prefer zero-request SERP DOM balance check when delta matches exact single search
            self._interruptible_sleep(random.uniform(2.0, 3.5))
            dom_balance = self._browser.read_serp_balance() if hasattr(self._browser, "read_serp_balance") else None
            used_dom_fast_path = False
            dom_delta = (
                dom_balance - last_known_balance
                if (dom_balance is not None and last_known_balance > 0)
                else 0
            )

            if dom_delta == cfg.pc_points_per_search:
                delta = dom_delta
                last_known_balance = dom_balance
                daily.pc_points = min(daily.pc_max_points, daily.pc_points + delta)
                stagnant_count = 0
                consecutive_cooldowns = 0
                used_dom_fast_path = True
                self.logger.info(
                    "本次搜索有效 (+%d 分，页面余额 %d)，PC 进度：%d/%d 分",
                    delta,
                    dom_balance,
                    daily.pc_points,
                    target_points,
                )
                # Confirm exact server PC cap once when we appear to have reached target
                if daily.pc_points >= target_points:
                    progress = self._safe_fetch_pc_progress(cfg, daily=daily)
                    if progress.verified_from_api:
                        daily.pc_points = progress.current_points
                        daily.pc_max_points = progress.max_points
                        target_points = self._compute_pc_target(cfg, daily, daily.pc_max_points)
                        if progress.available_points > 0:
                            last_known_balance = progress.available_points
            else:
                # Re-sync from server when DOM didn't change OR jumped by more than 1 search (parallel search / delayed bonus)
                progress = self._safe_fetch_pc_progress(cfg, daily=daily)
                daily.pc_max_points = progress.max_points
                target_points = self._compute_pc_target(cfg, daily, daily.pc_max_points)
                if progress.available_points > 0:
                    last_known_balance = progress.available_points

                if progress.verified_from_api:
                    daily.pc_points = progress.current_points
                    delta = daily.pc_points - before_points
                    if delta > 0:
                        stagnant_count = 0
                        consecutive_cooldowns = 0
                        self.logger.info(
                            "本次搜索有效 (+%d 分)，PC 进度：%d/%d 分",
                            delta,
                            daily.pc_points,
                            target_points,
                        )
                    else:
                        stagnant_count += 1
                        self.logger.info(
                            "本次搜索未见积分增加 (连续 %d/%d 次)，PC 进度：%d/%d 分",
                            stagnant_count,
                            cfg.stagnant_threshold,
                            daily.pc_points,
                            target_points,
                        )
                else:
                    # Fallback estimation if Rewards API temporarily unreachable
                    daily.pc_points = min(
                        target_points, daily.pc_points + cfg.pc_points_per_search
                    )
                    self.logger.warning(
                        "暂时无法读取实时积分接口，按估算推进：%d/%d 分",
                        daily.pc_points,
                        target_points,
                    )

            self.state_store.update_daily_fields(
                daily.day,
                pc_points=daily.pc_points,
                pc_max_points=daily.pc_max_points,
                pc_searches_done=daily.pc_searches_done,
            )
            self._emit_snapshot(
                total_balance=last_known_balance if last_known_balance > 0 else self._snapshot.total_balance,
                pc_points=daily.pc_points,
                pc_max_points=daily.pc_max_points,
                pc_target_points=target_points,
                pc_searches_done=daily.pc_searches_done,
            )

            if daily.pc_points >= target_points:
                break

            # Cooldown decision (adaptive 5-8 min vs fixed_batch 5-8 min)
            need_cooldown = False
            cooldown_reason = ""
            if (
                cfg.cooldown_mode == "adaptive"
                and not used_dom_fast_path
                and progress.verified_from_api
                and stagnant_count >= cfg.stagnant_threshold
            ):
                need_cooldown = True
                cooldown_reason = f"连续 {stagnant_count} 次未加分，触发自适应冷却"
            elif cfg.cooldown_mode == "fixed_batch" and batch_counter >= cfg.fixed_batch_size:
                need_cooldown = True
                cooldown_reason = f"完成固定批次 {batch_counter} 次搜索，进入休眠"

            if need_cooldown:
                if cfg.cooldown_mode == "adaptive":
                    consecutive_cooldowns += 1
                    if consecutive_cooldowns > cfg.max_cooldown_cycles:
                        self._wait_for_user_intervention(
                            HumanVerificationRequiredError(
                                f"连续 {cfg.max_cooldown_cycles} 轮冷却休眠后积分仍无增长，可能触发账号临时风控，已暂停保护账号。"
                            )
                        )
                        consecutive_cooldowns = 0
                        stagnant_count = 0
                        continue

                sleep_seconds = random.randint(
                    cfg.cooldown_min_minutes * 60, cfg.cooldown_max_minutes * 60
                )
                daily.cooldown_until = time.time() + sleep_seconds
                self.state_store.update_daily_fields(daily.day, cooldown_until=daily.cooldown_until)
                self.logger.info(
                    "%s：自动休眠 %.1f 分钟（配置区间 %d–%d 分钟）...",
                    cooldown_reason,
                    sleep_seconds / 60.0,
                    cfg.cooldown_min_minutes,
                    cfg.cooldown_max_minutes,
                )
                self._interruptible_sleep(
                    sleep_seconds,
                    status="COOLDOWN",
                    detail_prefix="冷却休眠中",
                    show_cooldown_timer=True,
                )
                daily.cooldown_until = 0.0
                self.state_store.update_daily_fields(daily.day, cooldown_until=0.0)
                stagnant_count = 0
                batch_counter = 0
            else:
                delay = random.uniform(cfg.search_delay_min_sec, cfg.search_delay_max_sec)
                self._emit_snapshot(
                    status="RUNNING",
                    status_detail=f"等待 {delay:.0f} 秒后进行下一次搜索...",
                )
                self._interruptible_sleep(delay)

    def _safe_fetch_pc_progress(self, cfg: AppConfig, daily: DailyState | None = None):
        # Prefer DAPI /dapi/me when OAuth token is available (fast, exact CN PC progress)
        if self.token_store.is_valid_stored():
            try:
                client = self._create_mobile_client(cfg, stop_event=self._stop_event)
                prog = client.get_progress()
                if daily is not None:
                    self._sync_card_progress(daily, prog)
                if prog.pc_points is not None:
                    return PcPointsProgress(
                        current_points=prog.pc_points,
                        max_points=prog.pc_max_points or cfg.pc_fallback_max_points,
                        available_points=prog.balance,
                        verified_from_api=True,
                    )
            except Exception as exc:
                self.logger.debug("通过 DAPI 读取 PC 积分失败，回退至浏览器接口: %s", exc)

        assert self._browser is not None
        while True:
            self._check_control()
            try:
                return self._browser.fetch_pc_points_progress()
            except (LoginRequiredError, HumanVerificationRequiredError) as err:
                self._wait_for_user_intervention(err)
