"""Application configuration dataclass with JSON persistence."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .paths import CONFIG_PATH, detect_edge_executable, ensure_directories


@dataclass
class AppConfig:
    """Persistent user configuration for Bing Rewards Assistant."""

    edge_path: str = ""
    enable_pc_search: bool = True
    enable_daily_set: bool = True
    enable_more_activities: bool = True
    enable_desktop_rewards: bool = True
    enable_mobile_checkin: bool = True
    enable_mobile_read: bool = True

    # Target & slack
    pc_target_points_override: int = 0  # 0 = follow daily cap read from Rewards API (fallback 60)
    pc_fallback_max_points: int = 60
    pc_points_per_search: int = 3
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

    # Network & UI
    bypass_proxy: bool = True
    edge_window_mode: str = "minimized"  # "minimized" | "small_corner" | "normal"
    topmost: bool = False
    minimize_to_tray_on_close: bool = True
    custom_keywords: list[str] = field(default_factory=list)

    def resolved_edge_path(self) -> str:
        """Return configured Edge path or auto-detected system Edge."""
        if self.edge_path and Path(self.edge_path).is_file():
            return self.edge_path
        detected = detect_edge_executable()
        return detected or ""

    def validate(self) -> None:
        """Clamp numeric fields into safe ranges."""
        self.pc_target_points_override = max(0, int(self.pc_target_points_override))
        self.pc_fallback_max_points = max(3, int(self.pc_fallback_max_points))
        self.pc_points_per_search = max(1, int(self.pc_points_per_search))
        self.mobile_read_target_count = max(1, min(30, int(self.mobile_read_target_count)))
        self.random_slack_probability = max(0.0, min(1.0, float(self.random_slack_probability)))
        self.random_slack_max_searches = max(1, min(5, int(self.random_slack_max_searches)))

        if self.cooldown_mode not in ("adaptive", "fixed_batch"):
            self.cooldown_mode = "adaptive"

        if self.edge_window_mode not in ("minimized", "small_corner", "normal"):
            self.edge_window_mode = "minimized"

        self.cooldown_min_minutes = max(1, int(self.cooldown_min_minutes))
        self.cooldown_max_minutes = max(self.cooldown_min_minutes, int(self.cooldown_max_minutes))
        self.stagnant_threshold = max(1, min(5, int(self.stagnant_threshold)))
        self.max_cooldown_cycles = max(1, min(24, int(self.max_cooldown_cycles)))
        self.fixed_batch_size = max(1, min(20, int(self.fixed_batch_size)))

        self.search_delay_min_sec = max(3, int(self.search_delay_min_sec))
        self.search_delay_max_sec = max(self.search_delay_min_sec, int(self.search_delay_max_sec))
        self.read_delay_min_sec = max(5, int(self.read_delay_min_sec))
        self.read_delay_max_sec = max(self.read_delay_min_sec, int(self.read_delay_max_sec))
        self.click_result_probability = max(0.0, min(1.0, float(self.click_result_probability)))
        self.schedule_catchup_delay_min = max(1, min(60, int(self.schedule_catchup_delay_min)))
        self.schedule_window_start = self._normalize_hhmm(self.schedule_window_start, "09:00")
        self.schedule_window_end = self._normalize_hhmm(self.schedule_window_end, "11:30")

        cleaned_kw = []
        for kw in self.custom_keywords:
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
        raw: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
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
