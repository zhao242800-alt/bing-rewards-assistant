"""Application entry point (zero third-party runtime dependencies, single-instance mutex)."""

from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as wintypes
from datetime import datetime
import sys
import threading
import traceback
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = APP_DIR.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

ERROR_ALREADY_EXISTS = 183
ERROR_ACCESS_DENIED = 5
MUTEX_NAME = "Local\\BingRewardsAssistantV1Mutex"
LOGS_DIR = PROJECT_ROOT / "logs"
STARTUP_TRACE_LOG = LOGS_DIR / "startup_trace.log"
STARTUP_ERROR_LOG = LOGS_DIR / "startup_error.log"
BOOT_OK_MARKER = LOGS_DIR / ".boot_ok"
MAX_AUX_LOG_BYTES = 512 * 1024


def _append_trace(line: str, path: Path = STARTUP_TRACE_LOG) -> None:
    """Append a timestamped UTF-8 line to early startup log without raising (with size cap)."""
    try:
        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        if path.is_file() and path.stat().st_size > MAX_AUX_LOG_BYTES:
            tail = path.read_bytes()[-MAX_AUX_LOG_BYTES // 2 :]
            nl = tail.find(b"\n")
            path.write_bytes(tail[nl + 1 :] if nl >= 0 else tail)
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with path.open("a", encoding="utf-8", errors="replace") as fh:
            fh.write(f"{ts} {line}\n")
    except Exception:
        pass


def _mark_boot_entered() -> None:
    """Signal VBS launcher that Python entered app.py cleanly."""
    try:
        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        BOOT_OK_MARKER.write_text(datetime.now().isoformat(), encoding="utf-8")
    except Exception:
        pass


def _show_fatal_box(title: str, message: str) -> None:
    """Show a native Win32 error box even if Tkinter itself failed to import."""
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.user32.MessageBoxW(None, message, title, 0x10)
    except Exception:
        pass


def _report_fatal_exception(stage: str, exc: BaseException) -> None:
    tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    _append_trace(f"[FATAL:{stage}] {type(exc).__name__}: {exc}", STARTUP_TRACE_LOG)
    _append_trace(f"[FATAL:{stage}]\n{tb}", STARTUP_ERROR_LOG)
    _show_fatal_box(
        "Bing Rewards 助手启动失败",
        f"阶段：{stage}\n错误：{type(exc).__name__}: {exc}\n\n详细报错已写入：\n{STARTUP_ERROR_LOG}",
    )


def _install_global_excepthooks() -> None:
    orig_excepthook = sys.excepthook

    def _sys_hook(exc_type, exc_val, exc_tb) -> None:
        tb = "".join(traceback.format_exception(exc_type, exc_val, exc_tb))
        _append_trace(f"[UNCAUGHT] {exc_type.__name__}: {exc_val}\n{tb}", STARTUP_ERROR_LOG)
        orig_excepthook(exc_type, exc_val, exc_tb)

    def _thread_hook(args) -> None:
        tb = "".join(traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback))
        name = getattr(args.thread, "name", "unknown")
        _append_trace(f"[THREAD:{name}] {args.exc_type.__name__}: {args.exc_value}\n{tb}", STARTUP_ERROR_LOG)

    sys.excepthook = _sys_hook
    threading.excepthook = _thread_hook


def _acquire_single_instance_mutex():
    """Ensure only one instance runs at a time on Windows (64-bit safe HANDLE + use_last_error)."""
    if sys.platform != "win32":
        return None
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    ctypes.set_last_error(0)
    handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
    err = ctypes.get_last_error()
    if err in (ERROR_ALREADY_EXISTS, ERROR_ACCESS_DENIED) or not handle:
        if handle:
            kernel32.CloseHandle(handle)
        return False
    return handle


def main(argv: list[str] | None = None) -> int:
    _mark_boot_entered()
    dpi_mode = "uninitialized"
    if sys.platform == "win32":
        try:
            from src.win_tray import enable_windows_dpi_awareness

            dpi_mode = enable_windows_dpi_awareness()
        except Exception:
            dpi_mode = "error"
    _append_trace(
        f"[ENTER] exe={sys.executable} | py={sys.version.split()[0]} | dpi={dpi_mode} | cwd={Path.cwd()} | argv={sys.argv[1:]}"
    )

    parser = argparse.ArgumentParser(description="Bing Rewards 自动化助手")
    parser.add_argument(
        "--minimized",
        action="store_true",
        help="启动后直接最小化到系统托盘（用于开机自启）",
    )
    parser.add_argument(
        "--diag",
        action="store_true",
        help="强制记录一次启动后 15 分钟详细诊断日志",
    )
    args = parser.parse_args(argv)
    _install_global_excepthooks()

    mutex = _acquire_single_instance_mutex()
    if mutex is False:
        _append_trace(f"[MUTEX] already_running=True minimized={args.minimized}")
        if not args.minimized:
            try:
                from src.win_tray import wake_existing_instance

                if wake_existing_instance():
                    _append_trace("[MUTEX] woke existing tray host window")
                    return 0
            except Exception as exc:
                _append_trace(f"[MUTEX] wake failed: {exc}")
            if sys.platform == "win32":
                try:
                    ctypes.windll.user32.MessageBoxW(
                        None,
                        "程序已经在运行中（请查看右下角系统托盘图标）。",
                        "Bing Rewards 助手",
                        0x40,
                    )
                except Exception:
                    pass
        return 0

    try:
        from src.account_store import AccountStore
        from src.config import load_config
        from src.gui import BingRewardsApp
        from src.logging_setup import setup_logging
        from src.multi_manager import MultiAccountManager
        from src.paths import ensure_directories
        from src.scheduler import MultiAccountScheduler

        ensure_directories()
        config = load_config()

        ui_ref: list[BingRewardsApp] = []

        def ui_log_sink(level: str, msg: str) -> None:
            if ui_ref:
                ui_ref[0].push_log_from_thread(level, msg)

        logger = setup_logging(
            ui_callback=ui_log_sink,
            max_total_mb=config.log_max_total_mb,
            force_session_diag=args.diag,
        )
        account_store = AccountStore(logger=logger)
        import platform

        acc_list = account_store.list_accounts()
        logger.debug(
            "启动诊断快照 | OS=%s | Python=%s (%s) | mode=%s | edge=%s | window_mode=%s | bypass_proxy=%s | autostart=%s | schedule=%s(%s-%s) | accounts=%d (multi_mode=%s, max_conc=%d, migrated=%s)",
            platform.platform(),
            sys.version.split()[0],
            sys.executable,
            "minimized" if args.minimized else "normal",
            config.resolved_edge_path() or "未检测到",
            config.edge_window_mode,
            config.bypass_proxy,
            config.autostart_enabled,
            config.schedule_enabled,
            config.schedule_window_start,
            config.schedule_window_end,
            len(acc_list),
            config.multi_account_mode,
            config.multi_account_max_concurrency,
            account_store.migrated_from_legacy,
        )
        _append_trace("[INIT] modules and logger initialized, launching GUI")

        app = BingRewardsApp(
            config=config,
            multi_manager_factory=lambda get_cfg, on_snap, on_acc_chg, on_notify, on_win, on_all_done: MultiAccountManager(
                account_store=account_store,
                get_global_config=get_cfg,
                logger=logger,
                on_account_snapshot=on_snap,
                on_accounts_changed=on_acc_chg,
                on_notify=on_notify,
                on_instant_win_prize=on_win,
                on_all_enabled_done=on_all_done,
            ),
            multi_scheduler_factory=lambda get_cfg, list_targets, trigger_acc, on_sched: MultiAccountScheduler(
                get_config=get_cfg,
                list_targets=list_targets,
                trigger_account=trigger_acc,
                on_schedule_update=on_sched,
                logger=logger,
            ),
            logger=logger,
            start_minimized=args.minimized,
        )
        ui_ref.append(app)
        logger.info("Bing Rewards 自动化助手启动完成（当前共 %d 个账户）。", len(acc_list))
        _append_trace("[READY] entering mainloop")
        app.run()
        return 0
    except BaseException as exc:
        if isinstance(exc, SystemExit):
            raise
        _report_fatal_exception("初始化/运行", exc)
        return 1
    finally:
        if mutex and sys.platform == "win32":
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL
            kernel32.CloseHandle(mutex)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except BaseException as exc:
        _report_fatal_exception("入口启动", exc)
        raise SystemExit(1)
