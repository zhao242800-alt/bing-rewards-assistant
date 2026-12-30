"""Application configuration dataclass with JSON persistence."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .paths import CONFIG_PATH, detect_edge_executable, ensure_directories
from .version import DEFAULT_UPDATE_MIRROR_URL


@dataclass
class AppConfig:
    """Persistent user configuration for Bing Rewards Assistant."""

    edge_path: str = ""
    enable_pc_search: bool = True
    enable_daily_set: bool = True
    enable_more_activities: bool = True
    enable_desktop_rewards: bool = True
    enable_edge_browse_30min: bool = False
    enable_instant_win: bool = True
    enable_mobile_checkin: bool = True
    enable_mobile_read: bool = True

    # Target & slack
    pc_target_points_override: int = 0  # 0 = follow daily cap read from Rewards API (fallback 60)
    pc_fallback_max_points: int = 60
    pc_points_per_search: int = 3
    edge_browse_target_minutes: int = 30
    mobile_read_target_count: int = 10
    random_slack_enabled: bool = False
    random_slack_probability: float = 0.25
    random_slack_max_searches: int = 2

    # Cooldown & pacing
    cooldown_mode: str = "adaptive"  # "adaptive" | "fixed_batch"
    cooldown_min_minutes: int = 5
    cooldown_max_minutes: int = 8
    stagnant_threshold: int = 2
    max_cooldown_cycles: int = 8
    fixed_batch_size: int = 4

    search_delay_min_sec: int = 12
    search_delay_max_sec: int = 25
    read_delay_min_sec: int = 18
    read_delay_max_sec: int = 35
    click_result_probability: float = 0.35

    # Scheduling & startup
    schedule_enabled: bool = True
    schedule_window_start: str = "09:00"
    schedule_window_end: str = "11:30"
    schedule_catchup_enabled: bool = True
    schedule_catchup_delay_min: int = 3
    autostart_enabled: bool = False

    # Multi-account execution
    multi_account_mode: str = "sequential"  # "sequential" | "concurrent"
    multi_account_max_concurrency: int = 2
    multi_account_gap_min_minutes: int = 1
    multi_account_gap_max_minutes: int = 3

    # Network & UI
    bypass_proxy: bool = True
    edge_window_mode: str = "minimized"  # "minimized" | "small_corner" | "normal"
    topmost: bool = False
    minimize_to_tray_on_close: bool = True
    exit_after_run: bool = False
    auto_check_update: bool = True
    update_mirror_url: str = DEFAULT_UPDATE_MIRROR_URL
    log_max_total_mb: int = 10
    custom_keywords: list[str] = field(default_factory=list)

    def resolved_edge_path(self) -> str:
        """Return configured Edge path or auto-detected system Edge."""
        if self.edge_path and Path(self.edge_path).is_file():
            return self.edge_path
        detected = detect_edge_executable()
        return detected or ""

    @staticmethod
    def _safe_int(value: Any, default: int) -> int:
        try:
            if isinstance(value, bool):
                return default
            return int(value)
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _safe_float(value: Any, default: float) -> float:
        try:
            if isinstance(value, bool):
                return default
            return float(value)
        except (TypeError, ValueError):
            return default

    def validate(self) -> None:
        """Clamp numeric fields into safe ranges (resilient to malformed JSON values)."""
        self.pc_target_points_override = max(0, self._safe_int(self.pc_target_points_override, 0))
        self.pc_fallback_max_points = max(3, self._safe_int(self.pc_fallback_max_points, 60))
        self.pc_points_per_search = max(1, self._safe_int(self.pc_points_per_search, 3))
        self.enable_edge_browse_30min = bool(self.enable_edge_browse_30min)
        self.enable_instant_win = bool(self.enable_instant_win)
        self.edge_browse_target_minutes = max(5, min(120, self._safe_int(self.edge_browse_target_minutes, 30)))
        self.mobile_read_target_count = max(1, min(30, self._safe_int(self.mobile_read_target_count, 10)))
        self.random_slack_probability = max(0.0, min(1.0, self._safe_float(self.random_slack_probability, 0.25)))
        self.random_slack_max_searches = max(1, min(5, self._safe_int(self.random_slack_max_searches, 2)))

        if self.cooldown_mode not in ("adaptive", "fixed_batch"):
            self.cooldown_mode = "adaptive"

        if self.edge_window_mode not in ("minimized", "small_corner", "normal"):
            self.edge_window_mode = "minimized"

        self.cooldown_min_minutes = max(1, self._safe_int(self.cooldown_min_minutes, 5))
        self.cooldown_max_minutes = max(self.cooldown_min_minutes, self._safe_int(self.cooldown_max_minutes, 8))
        self.stagnant_threshold = max(1, min(5, self._safe_int(self.stagnant_threshold, 2)))
        self.max_cooldown_cycles = max(1, min(24, self._safe_int(self.max_cooldown_cycles, 8)))
        self.fixed_batch_size = max(1, min(20, self._safe_int(self.fixed_batch_size, 4)))

        self.search_delay_min_sec = max(3, self._safe_int(self.search_delay_min_sec, 12))
        self.search_delay_max_sec = max(self.search_delay_min_sec, self._safe_int(self.search_delay_max_sec, 25))
        self.read_delay_min_sec = max(5, self._safe_int(self.read_delay_min_sec, 18))
        self.read_delay_max_sec = max(self.read_delay_min_sec, self._safe_int(self.read_delay_max_sec, 35))
        self.click_result_probability = max(0.0, min(1.0, self._safe_float(self.click_result_probability, 0.35)))
        self.schedule_catchup_delay_min = max(1, min(60, self._safe_int(self.schedule_catchup_delay_min, 3)))
        self.schedule_window_start = self._normalize_hhmm(self.schedule_window_start, "09:00")
        self.schedule_window_end = self._normalize_hhmm(self.schedule_window_end, "11:30")
        if self.multi_account_mode not in ("sequential", "concurrent"):
            self.multi_account_mode = "sequential"
        self.multi_account_max_concurrency = max(2, min(5, self._safe_int(self.multi_account_max_concurrency, 2)))
        self.multi_account_gap_min_minutes = max(0, min(30, self._safe_int(self.multi_account_gap_min_minutes, 1)))
        self.multi_account_gap_max_minutes = max(
            self.multi_account_gap_min_minutes,
            min(60, self._safe_int(self.multi_account_gap_max_minutes, 3)),
        )
        self.exit_after_run = bool(self.exit_after_run)
        self.auto_check_update = bool(self.auto_check_update)
        self.update_mirror_url = str(self.update_mirror_url or "").strip()
        self.log_max_total_mb = max(1, min(500, self._safe_int(self.log_max_total_mb, 10)))

        raw_kw = self.custom_keywords if isinstance(self.custom_keywords, list) else []
        cleaned_kw = []
        for kw in raw_kw:
            s = str(kw).strip()
            if s:
                cleaned_kw.append(s)
        self.custom_keywords = cleaned_kw

    @staticmethod
    def _normalize_hhmm(value: str, fallback: str) -> str:
        try:
            parts = str(value).strip().split(":")
            hour = int(parts[0])
            minute = int(parts[1])
            if 0 <= hour <= 23 and 0 <= minute <= 59:
                return f"{hour:02d}:{minute:02d}"
        except Exception:
            pass
        return fallback


def load_config(path: Path = CONFIG_PATH) -> AppConfig:
    """Load AppConfig from JSON file, falling back to defaults."""
    ensure_directories()
    if not path.exists():
        cfg = AppConfig()
        cfg.validate()
        save_config(cfg, path)
        return cfg

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raw = {}
    except (OSError, json.JSONDecodeError):
        cfg = AppConfig()
        cfg.validate()
        return cfg

    valid_fields = AppConfig.__dataclass_fields__.keys()
    filtered = {k: v for k, v in raw.items() if k in valid_fields}
    cfg = AppConfig(**filtered)
    cfg.validate()
    return cfg


def save_config(cfg: AppConfig, path: Path = CONFIG_PATH) -> None:
    """Persist AppConfig to JSON."""
    cfg.validate()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(asdict(cfg), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
