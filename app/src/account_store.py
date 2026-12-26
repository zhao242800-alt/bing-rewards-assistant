"""Multi-account registry, per-account storage paths, and legacy single-account migration."""

from __future__ import annotations

import json
import logging
import re
import shutil
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

from .config import AppConfig
from .paths import DATA_DIR

DEFAULT_ACCOUNT_ID = "default"
DEFAULT_ACCOUNT_NAME = "默认账户"

TASK_OVERRIDE_FIELDS: tuple[str, ...] = (
    "enable_pc_search",
    "enable_daily_set",
    "enable_more_activities",
    "enable_desktop_rewards",
    "enable_edge_browse_30min",
    "enable_instant_win",
    "enable_mobile_checkin",
    "enable_mobile_read",
)

TASK_OVERRIDE_LABELS: dict[str, str] = {
    "enable_pc_search": "PC 搜索",
    "enable_daily_set": "每日任务集",
    "enable_more_activities": "更多活动",
    "enable_desktop_rewards": "桌面端奖励任务",
    "enable_edge_browse_30min": "Edge 浏览 30 分钟",
    "enable_instant_win": "每日免费抽奖",
    "enable_mobile_checkin": "移动端签到",
    "enable_mobile_read": "移动端阅读",
}


@dataclass(frozen=True)
class AccountPaths:
    """Isolated filesystem locations for a single account."""

    root_dir: Path
    edge_profile_dir: Path
    token_path: Path
    state_db_path: Path

    def ensure(self) -> None:
        self.root_dir.mkdir(parents=True, exist_ok=True)
        self.edge_profile_dir.mkdir(parents=True, exist_ok=True)


@dataclass
class AccountProfile:
    """Configuration metadata for one Bing Rewards account."""

    id: str
    name: str
    enabled: bool = True
    proxy_url: str = ""
    custom_tasks_enabled: bool = False
    task_overrides: dict[str, bool] = field(default_factory=dict)
    created_at: float = 0.0

    def validate(self) -> None:
        raw_id = re.sub(r"[^A-Za-z0-9_-]", "", str(self.id or "").strip())
        self.id = raw_id or f"acc_{uuid.uuid4().hex[:8]}"
        self.name = str(self.name or "").strip() or self.id
        self.enabled = bool(self.enabled)
        self.proxy_url = str(self.proxy_url or "").strip()
        self.custom_tasks_enabled = bool(self.custom_tasks_enabled)
        raw_ov = self.task_overrides if isinstance(self.task_overrides, dict) else {}
        cleaned: dict[str, bool] = {}
        for key in TASK_OVERRIDE_FIELDS:
            if key in raw_ov:
                cleaned[key] = bool(raw_ov[key])
        self.task_overrides = cleaned
        try:
            self.created_at = float(self.created_at or 0.0)
        except (TypeError, ValueError):
            self.created_at = 0.0
        if self.created_at <= 0.0:
            self.created_at = time.time()

    def resolve_config(self, base_config: AppConfig) -> AppConfig:
        """Return effective AppConfig for this account (global config + optional task overrides)."""
        cfg = replace(base_config)
        if self.custom_tasks_enabled:
            for key in TASK_OVERRIDE_FIELDS:
                if key in self.task_overrides:
                    setattr(cfg, key, bool(self.task_overrides[key]))
        cfg.validate()
        return cfg

    def effective_task_flags(self, base_config: AppConfig) -> dict[str, bool]:
        eff = self.resolve_config(base_config)
        return {key: bool(getattr(eff, key)) for key in TASK_OVERRIDE_FIELDS}

    def task_summary_label(self) -> str:
        if not self.custom_tasks_enabled:
            return "跟随全局"
        enabled_cnt = sum(1 for k in TASK_OVERRIDE_FIELDS if self.task_overrides.get(k, False))
        return f"独立({enabled_cnt}/{len(TASK_OVERRIDE_FIELDS)}项)"


class AccountStore:
    """Thread-safe persistence for multi-account profiles and isolated storage directories."""

    def __init__(
        self,
        data_dir: Path = DATA_DIR,
        logger: logging.Logger | None = None,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.accounts_dir = self.data_dir / "accounts"
        self.config_path = self.data_dir / "accounts.json"
        self._logger = logger or logging.getLogger("bing_rewards")
        self._lock = threading.Lock()
        self.migrated_from_legacy: bool = False
        self._accounts: list[AccountProfile] = []
        self._load_or_init()

    def get_paths(self, account_id: str) -> AccountPaths:
        safe_id = re.sub(r"[^A-Za-z0-9_-]", "", str(account_id or "").strip()) or DEFAULT_ACCOUNT_ID
        root = self.accounts_dir / safe_id
        return AccountPaths(
            root_dir=root,
            edge_profile_dir=root / "edge_profile",
            token_path=root / "oauth_token.bin",
            state_db_path=root / "state.db",
        )

    def _load_or_init(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.accounts_dir.mkdir(parents=True, exist_ok=True)
        if not self.config_path.exists():
            self._migrate_legacy_if_needed()
            default_acc = AccountProfile(
                id=DEFAULT_ACCOUNT_ID,
                name=DEFAULT_ACCOUNT_NAME,
                enabled=True,
                created_at=time.time(),
            )
            default_acc.validate()
            self.get_paths(default_acc.id).ensure()
            self._accounts = [default_acc]
            self._save_locked()
            return

        try:
            raw = json.loads(self.config_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raw = {}

        items = raw.get("accounts") if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
        loaded: list[AccountProfile] = []
        seen_ids: set[str] = set()
        if isinstance(items, list):
            for entry in items:
                if not isinstance(entry, dict):
                    continue
                valid_keys = AccountProfile.__dataclass_fields__.keys()
                filtered = {k: v for k, v in entry.items() if k in valid_keys}
                if "id" not in filtered or "name" not in filtered:
                    continue
                acc = AccountProfile(**filtered)
                acc.validate()
                if acc.id in seen_ids:
                    continue
                seen_ids.add(acc.id)
                self.get_paths(acc.id).ensure()
                loaded.append(acc)

        if not loaded:
            default_acc = AccountProfile(
                id=DEFAULT_ACCOUNT_ID,
                name=DEFAULT_ACCOUNT_NAME,
                enabled=True,
                created_at=time.time(),
            )
            default_acc.validate()
            self.get_paths(default_acc.id).ensure()
            loaded = [default_acc]
            self._accounts = loaded
            self._save_locked()
        else:
            self._accounts = loaded

    def _migrate_legacy_if_needed(self) -> None:
        """Seamlessly migrate legacy single-account files under data/ into data/accounts/default/."""
        legacy_profile = self.data_dir / "edge_profile"
        legacy_token = self.data_dir / "oauth_token.bin"
        legacy_db = self.data_dir / "state.db"
        legacy_db_wal = self.data_dir / "state.db-wal"
        legacy_db_shm = self.data_dir / "state.db-shm"

        has_legacy_profile = legacy_profile.is_dir() and any(legacy_profile.iterdir())
        has_legacy = has_legacy_profile or legacy_token.is_file() or legacy_db.is_file()
        if not has_legacy:
            return

        target = self.get_paths(DEFAULT_ACCOUNT_ID)
        target.root_dir.mkdir(parents=True, exist_ok=True)
        moved_items: list[str] = []

        # Move Edge profile directory
        if has_legacy_profile and not (target.edge_profile_dir.is_dir() and any(target.edge_profile_dir.iterdir())):
            if target.edge_profile_dir.exists():
                shutil.rmtree(target.edge_profile_dir, ignore_errors=True)
            try:
                shutil.move(str(legacy_profile), str(target.edge_profile_dir))
                moved_items.append("edge_profile")
            except OSError as exc:
                self._logger.warning("迁移旧版 edge_profile 移动失败，改用复制保留登录态: %s", exc)
                try:
                    shutil.copytree(legacy_profile, target.edge_profile_dir, dirs_exist_ok=True)
                    moved_items.append("edge_profile(已复制)")
                except OSError as copy_exc:
                    self._logger.error("复制旧版 edge_profile 失败: %s", copy_exc)

        # Move OAuth token
        if legacy_token.is_file() and not target.token_path.is_file():
            try:
                shutil.move(str(legacy_token), str(target.token_path))
                moved_items.append("oauth_token.bin")
            except OSError:
                try:
                    shutil.copy2(legacy_token, target.token_path)
                    moved_items.append("oauth_token.bin(已复制)")
                except OSError:
                    pass

        # Move SQLite state DB + WAL sidecars
        for src, dst in (
            (legacy_db, target.state_db_path),
            (legacy_db_wal, target.root_dir / "state.db-wal"),
            (legacy_db_shm, target.root_dir / "state.db-shm"),
        ):
            if src.is_file() and not dst.is_file():
                try:
                    shutil.move(str(src), str(dst))
                    if src == legacy_db:
                        moved_items.append("state.db")
                except OSError:
                    try:
                        shutil.copy2(src, dst)
                        if src == legacy_db:
                            moved_items.append("state.db(已复制)")
                    except OSError:
                        pass

        # Clean up empty legacy edge_profile directory if leftover
        if legacy_profile.is_dir():
            try:
                if not any(legacy_profile.iterdir()):
                    legacy_profile.rmdir()
            except OSError:
                pass

        if moved_items:
            self.migrated_from_legacy = True
            self._logger.info(
                "已自动将旧版单账户数据无感迁移至「%s」(%s)。",
                DEFAULT_ACCOUNT_NAME,
                ", ".join(moved_items),
            )

    def _save_locked(self) -> None:
        payload = {
            "version": 1,
            "accounts": [asdict(acc) for acc in self._accounts],
        }
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.config_path.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp_path.replace(self.config_path)

    def list_accounts(self) -> list[AccountProfile]:
        with self._lock:
            return [
                AccountProfile(
                    id=a.id,
                    name=a.name,
                    enabled=a.enabled,
                    proxy_url=a.proxy_url,
                    custom_tasks_enabled=a.custom_tasks_enabled,
                    task_overrides=dict(a.task_overrides),
                    created_at=a.created_at,
                )
                for a in self._accounts
            ]

    def get_account(self, account_id: str) -> AccountProfile | None:
        with self._lock:
            for a in self._accounts:
                if a.id == account_id:
                    return AccountProfile(
                        id=a.id,
                        name=a.name,
                        enabled=a.enabled,
                        proxy_url=a.proxy_url,
                        custom_tasks_enabled=a.custom_tasks_enabled,
                        task_overrides=dict(a.task_overrides),
                        created_at=a.created_at,
                    )
        return None

    def add_account(
        self,
        name: str,
        *,
        enabled: bool = True,
        proxy_url: str = "",
        custom_tasks_enabled: bool = False,
        task_overrides: dict[str, bool] | None = None,
    ) -> AccountProfile:
        clean_name = str(name or "").strip()
        if not clean_name:
            raise ValueError("账户名称不能为空。")
        with self._lock:
            if any(a.name == clean_name for a in self._accounts):
                raise ValueError(f"已存在同名账户「{clean_name}」，请使用不同名称。")
            new_id = f"acc_{uuid.uuid4().hex[:8]}"
            while any(a.id == new_id for a in self._accounts):
                new_id = f"acc_{uuid.uuid4().hex[:8]}"
            acc = AccountProfile(
                id=new_id,
                name=clean_name,
                enabled=bool(enabled),
                proxy_url=str(proxy_url or "").strip(),
                custom_tasks_enabled=bool(custom_tasks_enabled),
                task_overrides=dict(task_overrides or {}),
                created_at=time.time(),
            )
            acc.validate()
            self.get_paths(acc.id).ensure()
            self._accounts.append(acc)
            self._save_locked()
            return AccountProfile(
                id=acc.id,
                name=acc.name,
                enabled=acc.enabled,
                proxy_url=acc.proxy_url,
                custom_tasks_enabled=acc.custom_tasks_enabled,
                task_overrides=dict(acc.task_overrides),
                created_at=acc.created_at,
            )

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
        with self._lock:
            target = next((a for a in self._accounts if a.id == account_id), None)
            if target is None:
                raise KeyError(f"账户不存在: {account_id}")
            if name is not None:
                clean_name = str(name).strip()
                if not clean_name:
                    raise ValueError("账户名称不能为空。")
                if any(a.id != account_id and a.name == clean_name for a in self._accounts):
                    raise ValueError(f"已存在同名账户「{clean_name}」，请使用不同名称。")
                target.name = clean_name
            if enabled is not None:
                target.enabled = bool(enabled)
            if proxy_url is not None:
                target.proxy_url = str(proxy_url).strip()
            if custom_tasks_enabled is not None:
                target.custom_tasks_enabled = bool(custom_tasks_enabled)
            if task_overrides is not None:
                target.task_overrides = dict(task_overrides)
            target.validate()
            self._save_locked()
            return AccountProfile(
                id=target.id,
                name=target.name,
                enabled=target.enabled,
                proxy_url=target.proxy_url,
                custom_tasks_enabled=target.custom_tasks_enabled,
                task_overrides=dict(target.task_overrides),
                created_at=target.created_at,
            )

    def delete_account(self, account_id: str, purge_files: bool = True) -> AccountProfile:
        with self._lock:
            if len(self._accounts) <= 1:
                raise ValueError("至少需要保留一个账户，无法删除最后一个账户。")
            idx = next((i for i, a in enumerate(self._accounts) if a.id == account_id), -1)
            if idx < 0:
                raise KeyError(f"账户不存在: {account_id}")
            removed = self._accounts.pop(idx)
            self._save_locked()

        if purge_files:
            acc_root = self.get_paths(account_id).root_dir
            if acc_root.exists():
                for attempt in range(3):
                    try:
                        shutil.rmtree(acc_root)
                        break
                    except OSError:
                        time.sleep(0.25 * (attempt + 1))
                else:
                    shutil.rmtree(acc_root, ignore_errors=True)
        return removed
