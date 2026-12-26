"""Daily randomized time-window scheduler with late-boot catch-up."""

from __future__ import annotations

import logging
import random
import threading
import time
from datetime import datetime, timedelta
from typing import Callable

from .config import AppConfig
from .state_store import StateStore


def parse_hhmm(value: str, default_hour: int, default_minute: int) -> tuple[int, int]:
    """Parse HH:MM string safely with fallback."""
    try:
        parts = value.strip().split(":")
        hour = int(parts[0])
        minute = int(parts[1])
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return hour, minute
    except Exception:
        pass
    return default_hour, default_minute


def pick_random_time_in_window(start_hhmm: str, end_hhmm: str) -> str:
    """Choose a random HH:MM time uniformly inside [start_hhmm, end_hhmm]."""
    sh, sm = parse_hhmm(start_hhmm, 9, 0)
    eh, em = parse_hhmm(end_hhmm, 11, 30)
    start_min = sh * 60 + sm
    end_min = eh * 60 + em
    if end_min < start_min:
        end_min = start_min
    chosen = random.randint(start_min, end_min)
    return f"{chosen // 60:02d}:{chosen % 60:02d}"


def time_in_window(hhmm: str, start_hhmm: str, end_hhmm: str) -> bool:
    """Check whether HH:MM lies inside [start_hhmm, end_hhmm]."""
    if not hhmm:
        return False
    th, tm = parse_hhmm(hhmm, -1, -1)
    if th < 0:
        return False
    sh, sm = parse_hhmm(start_hhmm, 9, 0)
    eh, em = parse_hhmm(end_hhmm, 11, 30)
    val = th * 60 + tm
    return (sh * 60 + sm) <= val <= max(sh * 60 + sm, eh * 60 + em)


class DailyScheduler:
    """Triggers daily automation at a random time in window or after late boot."""

    def __init__(
        self,
        get_config: Callable[[], AppConfig],
        state_store: StateStore,
        is_busy: Callable[[], bool],
        trigger_run: Callable[[], None],
        on_schedule_update: Callable[[str], None],
        logger: logging.Logger,
    ) -> None:
        self._get_config = get_config
        self._state_store = state_store
        self._is_busy = is_busy
        self._trigger_run = trigger_run
        self._on_schedule_update = on_schedule_update
        self._logger = logger

        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._catchup_at: datetime | None = None
        self._catchup_day: str = ""

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name="DailyScheduler", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()

    def recompute_plan(self, now: datetime | None = None) -> str:
        """Ensure today's scheduled trigger time exists and return human-readable status."""
        cfg = self._get_config()
        if not cfg.schedule_enabled:
            self._catchup_at = None
            text = "定时未开启"
            self._on_schedule_update(text)
            return text

        now_dt = now or datetime.now()
        today = now_dt.date().isoformat()
        state = self._state_store.get_daily_state(today)
        if state.completed:
            text = "今日任务已完成"
            self._on_schedule_update(text)
            return text

        eh, em = parse_hhmm(cfg.schedule_window_end, 11, 30)
        window_end_dt = now_dt.replace(hour=eh, minute=em, second=0, microsecond=0)
        sh, sm = parse_hhmm(cfg.schedule_window_start, 9, 0)
        window_start_dt = now_dt.replace(hour=sh, minute=sm, second=0, microsecond=0)

        # Roll or validate today's random time inside configured window
        if not state.scheduled_time or not time_in_window(
            state.scheduled_time, cfg.schedule_window_start, cfg.schedule_window_end
        ):
            # When booting mid-window, pick from remaining window (+2m buffer) instead of firing instantly
            effective_start = cfg.schedule_window_start
            if window_start_dt <= now_dt <= window_end_dt:
                buffered = min(window_end_dt, now_dt + timedelta(minutes=2))
                effective_start = buffered.strftime("%H:%M")
            new_time = pick_random_time_in_window(effective_start, cfg.schedule_window_end)
            state = self._state_store.update_daily_fields(
                today,
                scheduled_time=new_time,
                schedule_triggered=False,
            )

        if state.schedule_triggered:
            text = f"今日已于 {state.scheduled_time} 触发"
        elif now_dt > window_end_dt:
            if cfg.schedule_catchup_enabled:
                if self._catchup_day != today or self._catchup_at is None:
                    self._catchup_day = today
                    self._catchup_at = now_dt + timedelta(minutes=cfg.schedule_catchup_delay_min)
                text = f"错过窗口，将于 {self._catchup_at.strftime('%H:%M')} 自动补跑"
            else:
                self._catchup_at = None
                text = f"已过今日窗口 ({cfg.schedule_window_end})"
        else:
            self._catchup_at = None
            text = f"今日计划于 {state.scheduled_time} 自动启动"

        self._on_schedule_update(text)
        return text

    def check_once(self, now: datetime | None = None) -> bool:
        """Evaluate whether a scheduled or catch-up run should fire now."""
        cfg = self._get_config()
        if not cfg.schedule_enabled:
            return False

        now_dt = now or datetime.now()
        today = now_dt.date().isoformat()
        state = self._state_store.get_daily_state(today)
        if state.completed:
            self._on_schedule_update("今日任务已完成")
            return False
        if state.schedule_triggered or self._is_busy():
            return False

        self.recompute_plan(now_dt)
        state = self._state_store.get_daily_state(today)

        # Case 1: Late-boot catch-up
        if self._catchup_day == today and self._catchup_at is not None:
            if now_dt >= self._catchup_at:
                self._state_store.update_daily_fields(today, schedule_triggered=True)
                self._catchup_at = None
                self._logger.info("触发晚开机自动补跑任务...")
                self._on_schedule_update("已触发自动补跑")
                self._trigger_run()
                return True
            return False

        # Respect schedule_catchup_enabled=False when already past today's window end
        eh, em = parse_hhmm(cfg.schedule_window_end, 11, 30)
        window_end_dt = now_dt.replace(hour=eh, minute=em, second=0, microsecond=0)
        if now_dt > window_end_dt:
            return False

        # Case 2: Normal randomized time inside window
        sh, sm = parse_hhmm(state.scheduled_time, 9, 0)
        target_dt = now_dt.replace(hour=sh, minute=sm, second=0, microsecond=0)
        if now_dt >= target_dt:
            self._state_store.update_daily_fields(today, schedule_triggered=True)
            self._logger.info("到达今日随机计划时间 %s，自动启动任务...", state.scheduled_time)
            self._on_schedule_update(f"已于 {state.scheduled_time} 自动触发")
            self._trigger_run()
            return True
        return False

    def _loop(self) -> None:
        self.recompute_plan()
        while not self._stop_event.wait(20.0):
            try:
                self.check_once()
            except Exception as exc:
                self._logger.warning("定时调度器检查异常: %s", exc)


class MultiAccountScheduler:
    """Staggered daily scheduler: each enabled account rolls its own random trigger time in window."""

    def __init__(
        self,
        get_config: Callable[[], AppConfig],
        list_targets: Callable[[], list[tuple[str, str, bool, StateStore, Callable[[], bool]]]],
        trigger_account: Callable[[str], None],
        on_schedule_update: Callable[[str, dict[str, str]], None],
        logger: logging.Logger,
    ) -> None:
        self._get_config = get_config
        self._list_targets = list_targets
        self._trigger_account = trigger_account
        self._on_schedule_update = on_schedule_update
        self._logger = logger

        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._catchup_map: dict[str, tuple[str, datetime]] = {}

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name="MultiAccountScheduler", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()

    def recompute_plan(self, now: datetime | None = None) -> tuple[str, dict[str, str]]:
        """Ensure every enabled account has today's staggered random trigger time."""
        cfg = self._get_config()
        targets = self._list_targets()
        per_account: dict[str, str] = {}

        if not cfg.schedule_enabled:
            self._catchup_map.clear()
            for acc_id, _name, enabled, _store, _is_busy in targets:
                per_account[acc_id] = "定时未开启" if enabled else "已停用"
            summary = "定时未开启"
            self._on_schedule_update(summary, per_account)
            return summary, per_account

        now_dt = now or datetime.now()
        today = now_dt.date().isoformat()
        eh, em = parse_hhmm(cfg.schedule_window_end, 11, 30)
        window_end_dt = now_dt.replace(hour=eh, minute=em, second=0, microsecond=0)
        sh, sm = parse_hhmm(cfg.schedule_window_start, 9, 0)
        window_start_dt = now_dt.replace(hour=sh, minute=sm, second=0, microsecond=0)

        enabled_total = 0
        completed_total = 0
        next_triggers: list[tuple[str, str]] = []  # (HH:MM, account_name)
        pending_catchups: list[tuple[str, str]] = []

        active_ids = {t[0] for t in targets}
        for stale_id in list(self._catchup_map.keys()):
            if stale_id not in active_ids:
                self._catchup_map.pop(stale_id, None)

        for acc_id, acc_name, enabled, store, _is_busy in targets:
            if not enabled:
                self._catchup_map.pop(acc_id, None)
                per_account[acc_id] = "已停用"
                continue
            enabled_total += 1
            state = store.get_daily_state(today)
            if state.completed:
                completed_total += 1
                self._catchup_map.pop(acc_id, None)
                per_account[acc_id] = "今日已完成"
                continue

            if not state.scheduled_time or not time_in_window(
                state.scheduled_time, cfg.schedule_window_start, cfg.schedule_window_end
            ):
                effective_start = cfg.schedule_window_start
                if window_start_dt <= now_dt <= window_end_dt:
                    buffered = min(window_end_dt, now_dt + timedelta(minutes=2))
                    effective_start = buffered.strftime("%H:%M")
                new_time = pick_random_time_in_window(effective_start, cfg.schedule_window_end)
                state = store.update_daily_fields(
                    today,
                    scheduled_time=new_time,
                    schedule_triggered=False,
                )

            if state.schedule_triggered:
                per_account[acc_id] = f"已于 {state.scheduled_time} 触发"
            elif now_dt > window_end_dt:
                if cfg.schedule_catchup_enabled:
                    existing = self._catchup_map.get(acc_id)
                    if existing is None or existing[0] != today:
                        target_dt = now_dt + timedelta(minutes=cfg.schedule_catchup_delay_min)
                        self._catchup_map[acc_id] = (today, target_dt)
                    else:
                        target_dt = existing[1]
                    hhmm = target_dt.strftime("%H:%M")
                    per_account[acc_id] = f"补跑 {hhmm}"
                    pending_catchups.append((hhmm, acc_name))
                else:
                    self._catchup_map.pop(acc_id, None)
                    per_account[acc_id] = f"已过窗口 ({cfg.schedule_window_end})"
            else:
                self._catchup_map.pop(acc_id, None)
                per_account[acc_id] = f"计划 {state.scheduled_time}"
                next_triggers.append((state.scheduled_time, acc_name))

        if enabled_total == 0:
            summary = "无启用账户"
        elif completed_total >= enabled_total:
            summary = (
                "今日任务已完成"
                if enabled_total == 1
                else f"今日全部 {enabled_total} 个账户已完成"
            )
        elif next_triggers:
            next_triggers.sort(key=lambda x: x[0])
            nxt_time, nxt_name = next_triggers[0]
            if enabled_total == 1:
                summary = f"今日计划于 {nxt_time} 自动启动"
            else:
                summary = f"错峰定时：已完 {completed_total}/{enabled_total} · 下个 {nxt_time} ({nxt_name})"
        elif pending_catchups:
            pending_catchups.sort(key=lambda x: x[0])
            c_time, c_name = pending_catchups[0]
            if enabled_total == 1:
                summary = f"错过窗口，将于 {c_time} 自动补跑"
            else:
                summary = f"错峰补跑：将于 {c_time} 起自动补跑 ({len(pending_catchups)} 个账户)"
        else:
            if enabled_total == 1:
                only_id = next((t[0] for t in targets if t[2]), "")
                summary = per_account.get(only_id, "今日已触发")
            else:
                summary = f"定时队列中：已完 {completed_total}/{enabled_total}"

        self._on_schedule_update(summary, per_account)
        return summary, per_account

    def check_once(self, now: datetime | None = None) -> list[str]:
        """Evaluate all enabled accounts and enqueue any whose staggered trigger or catch-up time arrived."""
        cfg = self._get_config()
        if not cfg.schedule_enabled:
            return []

        now_dt = now or datetime.now()
        today = now_dt.date().isoformat()
        self.recompute_plan(now_dt)

        eh, em = parse_hhmm(cfg.schedule_window_end, 11, 30)
        window_end_dt = now_dt.replace(hour=eh, minute=em, second=0, microsecond=0)
        triggered: list[str] = []

        for acc_id, acc_name, enabled, store, is_busy in self._list_targets():
            if not enabled or is_busy():
                continue
            state = store.get_daily_state(today)
            if state.completed or state.schedule_triggered:
                continue

            # Case 1: Late-boot catch-up
            catchup = self._catchup_map.get(acc_id)
            if catchup is not None and catchup[0] == today:
                if now_dt >= catchup[1]:
                    store.update_daily_fields(today, schedule_triggered=True)
                    self._catchup_map.pop(acc_id, None)
                    self._logger.info("[%s] 触发晚开机自动补跑，已加入执行队列...", acc_name)
                    self._trigger_account(acc_id)
                    triggered.append(acc_id)
                continue

            if now_dt > window_end_dt:
                continue

            # Case 2: Account's own staggered time inside global window
            sh, sm = parse_hhmm(state.scheduled_time, 9, 0)
            target_dt = now_dt.replace(hour=sh, minute=sm, second=0, microsecond=0)
            if now_dt >= target_dt:
                store.update_daily_fields(today, schedule_triggered=True)
                self._logger.info(
                    "[%s] 到达今日错峰随机计划时间 %s，已加入执行队列...",
                    acc_name,
                    state.scheduled_time,
                )
                self._trigger_account(acc_id)
                triggered.append(acc_id)

        if triggered:
            self.recompute_plan(now_dt)
        return triggered

    def _loop(self) -> None:
        self.recompute_plan()
        while not self._stop_event.wait(20.0):
            try:
                self.check_once()
            except Exception as exc:
                self._logger.warning("多账户定时调度器检查异常: %s", exc)
