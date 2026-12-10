"""Windows current-user autostart management via Registry Run key."""

from __future__ import annotations

import os
from pathlib import Path

from .paths import VBS_LAUNCHER_PATH

RUN_KEY_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
APP_VALUE_NAME = "BingRewardsAssistant"


def build_autostart_command(vbs_path: Path = VBS_LAUNCHER_PATH) -> str:
    """Return command registered in HKCU Run to launch silently into system tray."""
    return f'wscript.exe "{vbs_path}" --minimized'


def is_autostart_enabled() -> bool:
    """Check whether BingRewardsAssistant is registered for Windows startup."""
    if os.name != "nt":
        return False
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, APP_VALUE_NAME)
            return bool(val)
    except OSError:
        return False


def set_autostart(enabled: bool, vbs_path: Path = VBS_LAUNCHER_PATH) -> None:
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
                build_autostart_command(vbs_path),
            )
        else:
            try:
                winreg.DeleteValue(key, APP_VALUE_NAME)
            except FileNotFoundError:
                pass
