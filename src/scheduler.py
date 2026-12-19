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
