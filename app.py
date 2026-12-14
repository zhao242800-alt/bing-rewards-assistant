"""Application entry point (zero third-party runtime dependencies, single-instance mutex)."""

from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as wintypes
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.config import load_config  # noqa: E402
from src.gui import BingRewardsApp  # noqa: E402
from src.logging_setup import setup_logging  # noqa: E402
from src.orchestrator import RewardsOrchestrator  # noqa: E402
from src.paths import ensure_directories  # noqa: E402
from src.scheduler import DailyScheduler  # noqa: E402
from src.state_store import StateStore  # noqa: E402
from src.token_store import TokenStore  # noqa: E402

ERROR_ALREADY_EXISTS = 183
MUTEX_NAME = "Global\\BingRewardsAssistantV1Mutex"


def _acquire_single_instance_mutex():
    """Ensure only one instance runs at a time on Windows (64-bit safe HANDLE)."""
    if sys.platform != "win32":
        return None
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.GetLastError.restype = wintypes.DWORD

    handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
    if kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
        if handle:
            kernel32.CloseHandle(handle)
        return False
    return handle


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Bing Rewards 自动化助手")
    parser.add_argument(
        "--minimized",
        action="store_true",
        help="启动后直接最小化到系统托盘（用于开机自启）",
    )
    args = parser.parse_args(argv)

    mutex = _acquire_single_instance_mutex()
    if mutex is False:
        if not args.minimized:
            try:
                from src.win_tray import wake_existing_instance

                if wake_existing_instance():
                    return 0
            except Exception:
                pass
            import tkinter as tk
            from tkinter import messagebox

            root = tk.Tk()
            root.withdraw()
            messagebox.showinfo("Bing Rewards 助手", "程序已经在运行中（请查看右下角系统托盘图标）。")
            root.destroy()
        return 0

    try:
        ensure_directories()
        config = load_config()
        state_store = StateStore()
        token_store = TokenStore()

        ui_ref: list[BingRewardsApp] = []

        def ui_log_sink(level: str, msg: str) -> None:
            if ui_ref:
                ui_ref[0].push_log_from_thread(level, msg)

        logger = setup_logging(ui_callback=ui_log_sink)

        app = BingRewardsApp(
            config=config,
            orchestrator_factory=lambda get_cfg, on_snap, on_notify: RewardsOrchestrator(
                get_config=get_cfg,
                state_store=state_store,
                token_store=token_store,
                logger=logger,
                on_snapshot=on_snap,
                on_notify=on_notify,
            ),
            scheduler_factory=lambda get_cfg, is_busy, trigger, on_sched: DailyScheduler(
                get_config=get_cfg,
                state_store=state_store,
                is_busy=is_busy,
                trigger_run=trigger,
                on_schedule_update=on_sched,
                logger=logger,
            ),
            logger=logger,
            start_minimized=args.minimized,
        )
        ui_ref.append(app)
        logger.info("Bing Rewards 自动化助手启动完成。")
        app.run()
        return 0
    finally:
        if mutex and sys.platform == "win32":
            ctypes.windll.kernel32.CloseHandle(mutex)


if __name__ == "__main__":
    raise SystemExit(main())
