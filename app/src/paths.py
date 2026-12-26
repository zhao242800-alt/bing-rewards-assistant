"""Centralized project paths and Edge executable discovery."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent
PROJECT_ROOT = APP_DIR.parent
DATA_DIR = PROJECT_ROOT / "data"
EDGE_PROFILE_DIR = DATA_DIR / "edge_profile"
ACCOUNTS_DIR = DATA_DIR / "accounts"
ACCOUNTS_CONFIG_PATH = DATA_DIR / "accounts.json"
UPDATES_DIR = DATA_DIR / "updates"
LOG_DIR = PROJECT_ROOT / "logs"

CONFIG_PATH = DATA_DIR / "config.json"
STATE_DB_PATH = DATA_DIR / "state.db"
TOKEN_PATH = DATA_DIR / "oauth_token.bin"
LOG_FILE_PATH = LOG_DIR / "bing_rewards.log"
LAUNCHER_PATH = PROJECT_ROOT / "启动助手.vbs"
VBS_LAUNCHER_PATH = LAUNCHER_PATH
APPLY_UPDATE_SCRIPT = APP_DIR / "apply_update.py"


def ensure_directories() -> None:
    """Ensure runtime directories exist."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    ACCOUNTS_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)


def detect_edge_executable() -> str | None:
    """Locate locally installed Microsoft Edge executable on Windows."""
    candidates = [
        Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
        Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
    ]
    for path in candidates:
        if path.is_file():
            return str(path)

    found = shutil.which("msedge") or shutil.which("msedge.exe")
    if found:
        return found

    try:
        import winreg

        for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            try:
                with winreg.OpenKey(
                    root,
                    r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\msedge.exe",
                ) as key:
                    val, _ = winreg.QueryValueEx(key, "")
                    if val and Path(val).is_file():
                        return str(val)
            except OSError:
                continue
    except ImportError:
        pass

    return None
