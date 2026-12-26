"""Multi-account coordinator with sequential/concurrent queue, gap pacing, and batch reporting."""

from __future__ import annotations

import logging
import random
import threading
import time
from dataclasses import dataclass
from datetime import date
from typing import Callable

from .account_store import AccountPaths, AccountProfile, AccountStore
from .config import AppConfig
from .orchestrator import RewardsOrchestrator, TaskSnapshot
from .pc_search import REWARDS_INSTANT_WIN_URL
from .state_store import DailyState, StateStore
from .token_store import TokenStore


@dataclass
class AccountRuntime:
    """Live runtime bundle for a single managed account."""

    profile: AccountProfile
    paths: AccountPaths
    state_store: StateStore
    token_store: TokenStore
    orchestrator: RewardsOrchestrator
    schedule_text: str = ""
    queued: bool = False


class MultiAccountManager:
    """Manages multiple isolated Bing Rewards accounts with sequential or concurrent scheduling."""

    def __init__(
        self,
        account_store: AccountStore,
        get_global_config: Callable[[], AppConfig],
        logger: logging.Logger,
        *,
        on_account_snapshot: Callable[[str, TaskSnapshot], None] | None = None,
        on_accounts_changed: Callable[[], None] | None = None,
        on_notify: Callable[[str, str], None] | None = None,
        on_instant_win_prize: Callable[[str, str, str], None] | None = None,
        on_all_enabled_done: Callable[[], None] | None = None,
    ) -> None:
        self.account_store = account_store
        self._get_global_config = get_global_config
        self.logger = logger
        self._on_account_snapshot = on_account_snapshot
        self._on_accounts_changed = on_accounts_changed
        self._on_notify = on_notify
        self._on_instant_win_prize = on_instant_win_prize
        self._on_all_enabled_done = on_all_enabled_done

        self._lock = threading.RLock()
        self._runtimes: dict[str, AccountRuntime] = {}
        self._account_order: list[str] = []

        # Queue & concurrency state
        self._queue_cond = threading.Condition()
        self._queue: list[tuple[str, bool]] = []  # (account_id, batch_mode)
        self._active_slots: dict[str, int] = {}  # account_id -> window_slot
        self._active_start_ts: dict[str, float] = {}
        self._active_batch_mode: dict[str, bool] = {}
        self._stop_requested = False
        self._shutdown_flag = False
        self._paused_all = False
        self._sequential_gap_until: float = 0.0
        self._batch_session_active = False
        self._batch_attention: list[tuple[str, str]] = []  # (account_name, reason)
        self._terminal_outcomes_day: str = date.today().isoformat()
        self._terminal_outcomes: dict[str, str] = {}  # account_id -> outcome

        self._load_runtimes()
        self._dispatcher_thread = threading.Thread(
            target=self._dispatcher_loop,
            name="MultiAccountDispatcher",
            daemon=True,
        )
        self._dispatcher_thread.start()

    # ---------- Account Registry & Runtime Lifecycle ----------

    def _build_runtime(self, profile: AccountProfile) -> AccountRuntime:
        paths = self.account_store.get_paths(profile.id)
        paths.ensure()
        state_store = StateStore(paths.state_db_path)
        token_store = TokenStore(paths.token_path)

        acc_id = profile.id

        def _get_effective_cfg() -> AppConfig:
            base = self._get_global_config()
            latest = self.account_store.get_account(acc_id)
            return latest.resolve_config(base) if latest is not None else base

        def _get_proxy() -> str:
            latest = self.account_store.get_account(acc_id)
            return latest.proxy_url if latest is not None else ""

        def _on_snap(snap: TaskSnapshot) -> None:
            if self._on_account_snapshot is not None:
                self._on_account_snapshot(acc_id, snap)

        def _on_notify_cb(title: str, msg: str) -> None:
            if self._on_notify is not None:
                self._on_notify(title, msg)

        orch = RewardsOrchestrator(
            get_config=_get_effective_cfg,
            state_store=state_store,
            token_store=token_store,
            logger=self.logger,
            on_snapshot=_on_snap,
            on_notify=_on_notify_cb,
            profile_dir=paths.edge_profile_dir,
            account_id=profile.id,
            account_name=profile.name,
            get_proxy_url=_get_proxy,
        )
        orch.set_on_instant_win_prize(
            lambda detail, aid=acc_id: self._handle_instant_win_prize(aid, detail)
        )
        return AccountRuntime(
            profile=profile,
            paths=paths,
            state_store=state_store,
            token_store=token_store,
            orchestrator=orch,
        )

    def _load_runtimes(self) -> None:
        with self._lock:
            accounts = self.account_store.list_accounts()
            self._account_order = [a.id for a in accounts]
            for acc in accounts:
                if acc.id not in self._runtimes:
                    self._runtimes[acc.id] = self._build_runtime(acc)
                else:
                    self._runtimes[acc.id].profile = acc
                    self._runtimes[acc.id].orchestrator.set_account_name(acc.name)

    def _emit_accounts_changed(self) -> None:
        if self._on_accounts_changed is not None:
            try:
                self._on_accounts_changed()
            except Exception:
                pass

    def _handle_instant_win_prize(self, account_id: str, detail: str) -> None:
        rt = self.get_runtime(account_id)
        acc_name = rt.profile.name if rt is not None else account_id
        if self._on_instant_win_prize is not None:
            self._on_instant_win_prize(account_id, acc_name, detail)

    def list_runtimes(self) -> list[AccountRuntime]:
        with self._lock:
            return [self._runtimes[aid] for aid in self._account_order if aid in self._runtimes]

    def get_runtime(self, account_id: str) -> AccountRuntime | None:
        with self._lock:
            return self._runtimes.get(account_id)

    def default_account_id(self) -> str:
        with self._lock:
            return self._account_order[0] if self._account_order else "default"

    def get_effective_config(self, account_id: str) -> AppConfig:
        base = self._get_global_config()
        acc = self.account_store.get_account(account_id)
        return acc.resolve_config(base) if acc is not None else base

    def get_snapshot(self, account_id: str) -> TaskSnapshot:
        rt = self.get_runtime(account_id)
        if rt is None:
            return TaskSnapshot(account_id=account_id)
        return rt.orchestrator.get_snapshot()

    def set_schedule_texts(self, per_account: dict[str, str]) -> None:
        with self._lock:
            for acc_id, text in per_account.items():
                rt = self._runtimes.get(acc_id)
                if rt is not None:
                    rt.schedule_text = text

    def add_account(
        self,
        name: str,
        *,
        enabled: bool = True,
        proxy_url: str = "",
        custom_tasks_enabled: bool = False,
        task_overrides: dict[str, bool] | None = None,
    ) -> AccountProfile:
        acc = self.account_store.add_account(
            name,
            enabled=enabled,
            proxy_url=proxy_url,
            custom_tasks_enabled=custom_tasks_enabled,
            task_overrides=task_overrides,
        )
        with self._lock:
            self._runtimes[acc.id] = self._build_runtime(acc)
            self._account_order.append(acc.id)
        self.logger.info("已新增账户「%s」(启用=%s)。", acc.name, acc.enabled)
        self._emit_accounts_changed()
        return acc

    def update_account(
        self,
        account_id: str,
        *,
        name: str | None = None,
        enabled: bool | None = None,
        proxy_url: str | None = None,
        custom_tasks_enabled: bool | None = None,
        task_overrides: dict[str, bool] | None = None,
    ) -> AccountProfile:
        acc = self.account_store.update_account(
            account_id,
            name=name,
            enabled=enabled,
            proxy_url=proxy_url,
            custom_tasks_enabled=custom_tasks_enabled,
            task_overrides=task_overrides,
        )
        with self._lock:
            rt = self._runtimes.get(account_id)
            if rt is not None:
                rt.profile = acc
                rt.orchestrator.set_account_name(acc.name)
        self.logger.info("已更新账户「%s」配置。", acc.name)
        self._emit_accounts_changed()
        return acc

    def delete_account(self, account_id: str, purge_files: bool = True) -> AccountProfile:
        if self.is_account_busy(account_id):
            raise RuntimeError("该账户正在运行或排队中，请先停止后再删除。")
        rt = self.get_runtime(account_id)
        if rt is not None:
            rt.orchestrator.shutdown(timeout=2.0)
        removed = self.account_store.delete_account(account_id, purge_files=purge_files)
        with self._lock:
            self._runtimes.pop(account_id, None)
            self._account_order = [aid for aid in self._account_order if aid != account_id]
        self.logger.info("已删除账户「%s」（本地目录已清理=%s）。", removed.name, purge_files)
        self._emit_accounts_changed()
        return removed

    # ---------- Status Queries ----------

    def is_account_busy(self, account_id: str) -> bool:
        with self._queue_cond:
            if account_id in self._active_slots:
                return True
            if any(aid == account_id for aid, _bm in self._queue):
                return True
        rt = self.get_runtime(account_id)
        return bool(rt and rt.orchestrator.is_running())

    def is_any_running(self) -> bool:
        with self._queue_cond:
            if self._active_slots or self._queue:
                return True
        return any(rt.orchestrator.is_running() for rt in self.list_runtimes())

    def running_counts(self) -> tuple[int, int, int]:
        """Return (active_running_count, queued_count, enabled_total_count)."""
        runtimes = self.list_runtimes()
        enabled_total = sum(1 for rt in runtimes if rt.profile.enabled)
        with self._queue_cond:
            active_cnt = len(self._active_slots)
            queued_cnt = len(self._queue)
        # Also include any single-account manual run not tracked in _active_slots
        extra = sum(
            1
            for rt in runtimes
            if rt.orchestrator.is_running() and rt.profile.id not in self._active_slots
        )
        return active_cnt + extra, queued_cnt, enabled_total

    def scheduler_targets(self) -> list[tuple[str, str, bool, StateStore, Callable[[], bool]]]:
        """Provide target tuples for MultiAccountScheduler."""
        out = []
        for rt in self.list_runtimes():
            aid = rt.profile.id
            out.append(
                (
                    aid,
                    rt.profile.name,
                    rt.profile.enabled,
                    rt.state_store,
                    lambda account_id=aid: self.is_account_busy(account_id),
                )
            )
        return out

    # ---------- Execution Control ----------

    def start_all_enabled(self) -> int:
        """Enqueue all enabled accounts into the sequential/concurrent batch queue."""
        runtimes = [rt for rt in self.list_runtimes() if rt.profile.enabled]
        if not runtimes:
            self.logger.warning("没有已启用的账户可执行，请先在「账户管理」启用至少一个账户。")
            return 0

        added = 0
        with self._queue_cond:
            self._stop_requested = False
            self._paused_all = False
            if not self._active_slots and not self._queue:
                self._batch_attention.clear()
                self._sequential_gap_until = 0.0
            self._batch_session_active = True
            for rt in runtimes:
                aid = rt.profile.id
                if aid in self._active_slots or rt.orchestrator.is_running():
                    continue
                if any(q_aid == aid for q_aid, _ in self._queue):
                    continue
                self._queue.append((aid, True))
                rt.queued = True
                rt.orchestrator._emit_snapshot(status="QUEUED", status_detail="排队等待执行...")
                added += 1
            if added:
                self._queue_cond.notify_all()

        if added:
            cfg = self._get_global_config()
            mode_label = (
                f"并发执行 (上限 {cfg.multi_account_max_concurrency})"
                if cfg.multi_account_mode == "concurrent"
                else f"顺序轮流 (间隔 {cfg.multi_account_gap_min_minutes}~{cfg.multi_account_gap_max_minutes} 分钟)"
            )
            self.logger.info("已将 %d 个启用账户加入执行队列（模式：%s）。", added, mode_label)
            self._emit_accounts_changed()
        return added

    def enqueue_scheduled_account(self, account_id: str) -> bool:
        """Enqueue one account triggered by the staggered daily scheduler (batch mode)."""
        rt = self.get_runtime(account_id)
        if rt is None or not rt.profile.enabled:
            return False
        with self._queue_cond:
            self._stop_requested = False
            if account_id in self._active_slots or rt.orchestrator.is_running():
                return False
            if any(q_aid == account_id for q_aid, _ in self._queue):
                return False
            if not self._active_slots and not self._queue:
                self._batch_attention.clear()
            self._batch_session_active = True
            self._queue.append((account_id, True))
            rt.queued = True
            rt.orchestrator._emit_snapshot(status="QUEUED", status_detail="定时触发，排队等待执行...")
            self._queue_cond.notify_all()
        self._emit_accounts_changed()
        return True

    def start_single_account(self, account_id: str) -> bool:
        """Manually start one specific account interactively (pauses on intervention, never triggers auto-exit)."""
        rt = self.get_runtime(account_id)
        if rt is None:
            return False
        if self.is_account_busy(account_id):
            self.logger.info("[%s] 账户正在运行或排队中。", rt.profile.name)
            return False
        with self._queue_cond:
            self._stop_requested = False
            slot = self._allocate_slot_locked()
            self._active_slots[account_id] = slot
            self._active_start_ts[account_id] = time.monotonic()
            self._active_batch_mode[account_id] = False
        started = rt.orchestrator.start(
            skip_on_intervention=False,
            window_slot=slot,
            on_finished=lambda outcome, detail, aid=account_id: self._on_account_run_finished(
                aid, outcome, detail
            ),
        )
        if not started:
            with self._queue_cond:
                self._active_slots.pop(account_id, None)
                self._active_start_ts.pop(account_id, None)
                self._active_batch_mode.pop(account_id, None)
                self._queue_cond.notify_all()
            return False
        self._emit_accounts_changed()
        return True

    def stop_account(self, account_id: str) -> None:
        """Stop or dequeue a single account."""
        rt = self.get_runtime(account_id)
        if rt is None:
            return
        removed_from_queue = False
        with self._queue_cond:
            new_q = [(aid, bm) for aid, bm in self._queue if aid != account_id]
            if len(new_q) != len(self._queue):
                self._queue = new_q
                rt.queued = False
                removed_from_queue = True
                self._queue_cond.notify_all()
        if removed_from_queue:
            rt.orchestrator._emit_snapshot(status="IDLE", status_detail="已移出等待队列")
            self.logger.info("[%s] 已从等待队列移除。", rt.profile.name)
        if rt.orchestrator.is_running():
            rt.orchestrator.stop()
        self._emit_accounts_changed()

    def stop_all(self) -> None:
        """Cancel all queued accounts and gracefully stop all running accounts."""
        with self._queue_cond:
            self._stop_requested = True
            self._paused_all = False
            self._sequential_gap_until = 0.0
            self._batch_session_active = False
            queued_ids = [aid for aid, _ in self._queue]
            self._queue.clear()
            self._queue_cond.notify_all()

        for aid in queued_ids:
            rt = self.get_runtime(aid)
            if rt is not None:
                rt.queued = False
                rt.orchestrator._emit_snapshot(status="IDLE", status_detail="已取消排队")

        for rt in self.list_runtimes():
            if rt.orchestrator.is_running():
                rt.orchestrator.stop()
        self._emit_accounts_changed()

    def toggle_pause_all(self) -> bool:
        """Pause or resume all currently active accounts. Returns True if now paused."""
        running = [rt for rt in self.list_runtimes() if rt.orchestrator.is_running()]
        if not running:
            self._paused_all = False
            return False
        target_pause = not self._paused_all
        self._paused_all = target_pause
        for rt in running:
            currently_paused = rt.orchestrator.get_snapshot().status == "PAUSED"
            if target_pause and not currently_paused:
                rt.orchestrator.toggle_pause()
            elif (not target_pause) and currently_paused:
                rt.orchestrator.toggle_pause()
        self._emit_accounts_changed()
        return self._paused_all

    def apply_live_window_mode(self, mode: str) -> None:
        for rt in self.list_runtimes():
            rt.orchestrator.apply_live_window_mode(mode)

    def notify_config_changed(self) -> None:
        """Wake dispatcher immediately when user switches sequential/concurrent or concurrency cap."""
        with self._queue_cond:
            cfg = self._get_global_config()
            if cfg.multi_account_mode == "concurrent":
                self._sequential_gap_until = 0.0
            self._queue_cond.notify_all()

    # ---------- Queue Dispatcher ----------

    def _allocate_slot_locked(self) -> int:
        used = set(self._active_slots.values())
        slot = 0
        while slot in used:
            slot += 1
        return slot

    def _dispatcher_loop(self) -> None:
        while True:
            to_launch: list[tuple[str, bool, int]] = []
            gap_wait_sec = 0.0
            gap_next_aid = ""

            with self._queue_cond:
                if self._shutdown_flag:
                    return
                if not self._queue or self._stop_requested:
                    self._queue_cond.wait(timeout=0.5)
                    continue

                cfg = self._get_global_config()
                max_slots = (
                    max(2, min(5, int(cfg.multi_account_max_concurrency)))
                    if cfg.multi_account_mode == "concurrent"
                    else 1
                )

                # In sequential mode, enforce inter-account random gap before launching next account
                if max_slots == 1 and not self._active_slots and self._sequential_gap_until > 0.0:
                    rem = self._sequential_gap_until - time.monotonic()
                    if rem > 0.05:
                        gap_wait_sec = rem
                        gap_next_aid = self._queue[0][0]
                    else:
                        self._sequential_gap_until = 0.0

                if gap_wait_sec <= 0.0:
                    while self._queue and len(self._active_slots) < max_slots and not self._stop_requested:
                        aid, batch_mode = self._queue.pop(0)
                        rt = self.get_runtime(aid)
                        if rt is None:
                            continue
                        rt.queued = False
                        if rt.orchestrator.is_running():
                            continue
                        slot = self._allocate_slot_locked()
                        self._active_slots[aid] = slot
                        self._active_start_ts[aid] = time.monotonic()
                        self._active_batch_mode[aid] = batch_mode
                        to_launch.append((aid, batch_mode, slot))
                    if not to_launch:
                        self._queue_cond.wait(timeout=0.5)

            if gap_wait_sec > 0.0:
                rem_int = int(gap_wait_sec) + 1
                mm, ss = divmod(rem_int, 60)
                nxt_rt = self.get_runtime(gap_next_aid)
                if nxt_rt is not None and nxt_rt.queued:
                    nxt_rt.orchestrator._emit_snapshot(
                        status="QUEUED",
                        status_detail=f"顺序错峰等待中，约 {mm:02d}:{ss:02d} 后启动",
                    )
                with self._queue_cond:
                    self._queue_cond.wait(timeout=min(1.0, gap_wait_sec))
                continue

            for aid, batch_mode, slot in to_launch:
                rt = self.get_runtime(aid)
                if rt is None:
                    with self._queue_cond:
                        self._active_slots.pop(aid, None)
                        self._active_start_ts.pop(aid, None)
                        self._active_batch_mode.pop(aid, None)
                    continue
                started = rt.orchestrator.start(
                    skip_on_intervention=batch_mode,
                    window_slot=slot,
                    on_finished=lambda outcome, detail, account_id=aid: self._on_account_run_finished(
                        account_id, outcome, detail
                    ),
                )
                if not started:
                    self._on_account_run_finished(aid, "error", "无法启动账户工作线程")
            if to_launch:
                self._emit_accounts_changed()

    def _on_account_run_finished(self, account_id: str, outcome: str, detail: str) -> None:
        rt = self.get_runtime(account_id)
        acc_name = rt.profile.name if rt is not None else account_id
        batch_summary_msg: str | None = None
        should_notify_all_done = False

        with self._queue_cond:
            self._active_slots.pop(account_id, None)
            started_ts = self._active_start_ts.pop(account_id, time.monotonic())
            was_batch = self._active_batch_mode.pop(account_id, False)
            elapsed = max(0.0, time.monotonic() - started_ts)

            today = date.today().isoformat()
            if self._terminal_outcomes_day != today:
                self._terminal_outcomes_day = today
                self._terminal_outcomes.clear()
            if was_batch and outcome in ("completed", "needs_attention", "error", "incomplete"):
                self._terminal_outcomes[account_id] = outcome

            if was_batch and outcome in ("needs_attention", "error"):
                self._batch_attention.append((acc_name, detail or "需要人工处理"))

            # Schedule inter-account random gap in sequential mode if more queued accounts remain
            cfg = self._get_global_config()
            if (
                not self._stop_requested
                and cfg.multi_account_mode == "sequential"
                and self._queue
                and not self._active_slots
                and elapsed >= 3.0
                and outcome != "cancelled"
            ):
                min_s = max(0, int(cfg.multi_account_gap_min_minutes)) * 60
                max_s = max(min_s, int(cfg.multi_account_gap_max_minutes)) * 60
                if max_s > 0:
                    gap_sec = random.randint(min_s, max_s)
                    self._sequential_gap_until = time.monotonic() + gap_sec
                    nxt_rt = self.get_runtime(self._queue[0][0])
                    nxt_name = nxt_rt.profile.name if nxt_rt is not None else self._queue[0][0]
                    self.logger.info(
                        "顺序轮流：账户「%s」已结束，随机等待 %d 分 %02d 秒后启动「%s」。",
                        acc_name,
                        gap_sec // 60,
                        gap_sec % 60,
                        nxt_name,
                    )

            # Check if entire batch/queue has drained
            if not self._active_slots and not self._queue:
                self._paused_all = False
                if self._batch_attention:
                    lines = [f"- {n}: {r[:80]}" for n, r in self._batch_attention]
                    batch_summary_msg = "以下账户需要人工处理（已跳过未阻塞其他账户）：\n" + "\n".join(lines)
                    self._batch_attention.clear()

                was_batch_session = self._batch_session_active
                self._batch_session_active = False
                if was_batch_session and not self._stop_requested:
                    should_notify_all_done = self._all_enabled_done_for_today_locked(today)

            self._queue_cond.notify_all()

        if batch_summary_msg:
            self.logger.warning(batch_summary_msg)
            if self._on_notify is not None:
                self._on_notify("多账户任务汇总提醒", batch_summary_msg)

        self._emit_accounts_changed()

        if should_notify_all_done and self._on_all_enabled_done is not None:
            try:
                self._on_all_enabled_done()
            except Exception:
                pass

    def _all_enabled_done_for_today_locked(self, today: str) -> bool:
        enabled = [rt for rt in self.list_runtimes() if rt.profile.enabled]
        if not enabled:
            return False
        for rt in enabled:
            daily = rt.state_store.get_daily_state(today)
            if daily.completed:
                continue
            if rt.profile.id in self._terminal_outcomes:
                continue
            return False
        return True

    def all_enabled_done_for_today(self) -> bool:
        today = date.today().isoformat()
        with self._queue_cond:
            if self._active_slots or self._queue or self._stop_requested:
                return False
            return self._all_enabled_done_for_today_locked(today)

    # ---------- Per-Account Helpers (Login / OAuth / Refresh / Claim / History) ----------

    def open_manual_login(self, account_id: str) -> None:
        rt = self.get_runtime(account_id)
        if rt is not None:
            rt.orchestrator.open_manual_login_browser_async("https://cn.bing.com/")

    def open_claim_page(self, account_id: str) -> None:
        rt = self.get_runtime(account_id)
        if rt is not None:
            rt.orchestrator.open_manual_login_browser_async(REWARDS_INSTANT_WIN_URL)

    def run_oauth_authorization(
        self,
        account_id: str,
        on_done: Callable[[bool, str], None] | None = None,
    ) -> None:
        rt = self.get_runtime(account_id)
        if rt is not None:
            rt.orchestrator.run_oauth_authorization_async(on_done=on_done)

    def refresh_account_status(self, account_id: str, quiet_if_no_token: bool = False) -> None:
        rt = self.get_runtime(account_id)
        if rt is not None and not rt.orchestrator.is_running():
            rt.orchestrator.refresh_mobile_status_async(quiet_if_no_token=quiet_if_no_token)

    def refresh_all_accounts_status(self, quiet_if_no_token: bool = True) -> None:
        for rt in self.list_runtimes():
            if not rt.orchestrator.is_running():
                rt.orchestrator.refresh_mobile_status_async(quiet_if_no_token=quiet_if_no_token)

    def list_daily_records(
        self,
        account_id: str | None = None,
        limit_per_account: int = 30,
    ) -> list[tuple[str, str, DailyState]]:
        """Return (account_id, account_name, DailyState) sorted by day DESC, account_name ASC."""
        rows: list[tuple[str, str, DailyState]] = []
        runtimes = (
            [rt for rt in self.list_runtimes() if rt.profile.id == account_id]
            if account_id
            else self.list_runtimes()
        )
        for rt in runtimes:
            for rec in rt.state_store.list_daily_states(limit=limit_per_account):
                rows.append((rt.profile.id, rt.profile.name, rec))
        rows.sort(key=lambda item: (item[2].day, item[1]), reverse=True)
        return rows

    def shutdown(self, timeout: float = 5.0) -> None:
        with self._queue_cond:
            self._shutdown_flag = True
            self._stop_requested = True
            self._queue.clear()
            self._queue_cond.notify_all()
        if self._dispatcher_thread.is_alive():
            self._dispatcher_thread.join(timeout=2.0)
        for rt in self.list_runtimes():
            try:
                rt.orchestrator.shutdown(timeout=timeout)
            except Exception:
                pass
