"""Windows current-user autostart management via Registry Run key."""

from __future__ import annotations

import os
from pathlib import Path

from .paths import LAUNCHER_PATH

RUN_KEY_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
STARTUP_APPROVED_KEY_PATH = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"
APP_VALUE_NAME = "BingRewardsAssistant"
LEGACY_LAUNCHER_NAMES = ("启动助手(无黑框).vbs", "启动助手.exe")
_APPROVED_ENABLED_BYTES = bytes([0x02, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0])


def build_autostart_command(launcher_path: Path = LAUNCHER_PATH) -> str:
    """Return command registered in HKCU Run to launch silently into system tray."""
    if launcher_path.suffix.lower() == ".vbs":
        return f'wscript.exe "{launcher_path}" --minimized'
    return f'"{launcher_path}" --minimized'


def migrate_legacy_autostart(launcher_path: Path = LAUNCHER_PATH) -> bool:
    """Migrate HKCU Run entry from legacy VBS launcher filename in the same folder to current launcher_path."""
    if os.name != "nt":
        return False
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            RUN_KEY_PATH,
            0,
            winreg.KEY_READ | winreg.KEY_SET_VALUE,
        ) as key:
            val, _ = winreg.QueryValueEx(key, APP_VALUE_NAME)
            if not val:
                return False
            val_norm = os.path.normcase(os.path.normpath(str(val)))
            for legacy_name in LEGACY_LAUNCHER_NAMES:
                legacy_path = launcher_path.parent / legacy_name
                legacy_norm = os.path.normcase(os.path.normpath(str(legacy_path)))
                if legacy_norm in val_norm and launcher_path.is_file():
                    winreg.SetValueEx(
                        key,
                        APP_VALUE_NAME,
                        0,
                        winreg.REG_SZ,
                        build_autostart_command(launcher_path),
                    )
                    return True
    except OSError:
        return False
    return False


def is_autostart_enabled(launcher_path: Path | None = LAUNCHER_PATH) -> bool:
    """Check whether BingRewardsAssistant is registered for current path and not disabled in StartupApproved."""
    if os.name != "nt":
        return False
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, APP_VALUE_NAME)
            if not val:
                return False
            if launcher_path is not None:
                expected_norm = os.path.normcase(os.path.normpath(str(launcher_path)))
                if expected_norm not in os.path.normcase(os.path.normpath(str(val))):
                    return False
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, STARTUP_APPROVED_KEY_PATH, 0, winreg.KEY_READ) as sa_key:
                sa_val, _ = winreg.QueryValueEx(sa_key, APP_VALUE_NAME)
                if isinstance(sa_val, (bytes, bytearray)) and len(sa_val) > 0 and (sa_val[0] & 0x01):
                    # Odd status byte (e.g. 0x03) means disabled by user in Task Manager
                    return False
        except OSError:
            pass
        return True
    except OSError:
        return False


def set_autostart(enabled: bool, launcher_path: Path = LAUNCHER_PATH) -> None:
    """Enable or disable Windows login autostart for current user."""
    if os.name != "nt":
        return
    import winreg

    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, winreg.KEY_SET_VALUE) as key:
        if enabled:
            winreg.SetValueEx(
                key,
                APP_VALUE_NAME,
                0,
                winreg.REG_SZ,
                build_autostart_command(launcher_path),
            )
        else:
            try:
                winreg.DeleteValue(key, APP_VALUE_NAME)
            except FileNotFoundError:
                pass

    if enabled:
        try:
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, STARTUP_APPROVED_KEY_PATH) as sa_key:
                winreg.SetValueEx(sa_key, APP_VALUE_NAME, 0, winreg.REG_BINARY, _APPROVED_ENABLED_BYTES)
        except OSError:
            pass
    else:
        try:
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER, STARTUP_APPROVED_KEY_PATH, 0, winreg.KEY_SET_VALUE
            ) as sa_key:
                winreg.DeleteValue(sa_key, APP_VALUE_NAME)
        except OSError:
            pass
