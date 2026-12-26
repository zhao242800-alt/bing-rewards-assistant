"""Rotating file logger and thread-safe GUI log bridge."""

from __future__ import annotations

from collections import deque
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import re
import sys
import time
from typing import Callable

from .paths import LOG_DIR, LOG_FILE_PATH, ensure_directories

LogCallback = Callable[[str, str], None]
_LOG_LEVEL_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\s+\[(DEBUG|INFO|WARNING|ERROR|CRITICAL)\]")
FIRST_RUN_DIAG_NAME = "first_run_diag.log"
DIAGNOSTIC_LOG_NAMES = (
    FIRST_RUN_DIAG_NAME,
    "session_latest.log",
    "session_prev.log",
    "startup_trace.log",
    "startup_error.log",
    "updater.log",
    "launcher_vbs.log",
    "launcher_vbs_diag.log",
)


class CallbackHandler(logging.Handler):
    """Forward formatted log lines to a UI listener callback."""

    def __init__(self, callback: LogCallback) -> None:
        super().__init__()
        self._callback = callback

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
            self._callback(record.levelname, msg)
        except Exception:
            self.handleError(record)


class StartupWindowHandler(logging.Handler):
    """Capture verbose DEBUG+ logs for the first N minutes on initial setup into first_run_diag.log."""

    def __init__(
        self,
        session_path: Path,
        *,
        window_seconds: float = 900.0,
        max_bytes: int = 2 * 1024 * 1024,
    ) -> None:
        super().__init__(level=logging.DEBUG)
        self.session_path = session_path
        self.window_seconds = max(0.0, float(window_seconds))
        self.max_bytes = max(65536, int(max_bytes))
        self._start_mono = time.monotonic()
        self._bytes_written = 0
        self._closed = False
        self._window_expired_logged = False

        self.session_path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = self.session_path.open("w", encoding="utf-8", errors="replace")

    def emit(self, record: logging.LogRecord) -> None:
        if self._closed:
            return
        elapsed = time.monotonic() - self._start_mono
        within_window = elapsed <= self.window_seconds
        if not within_window and record.levelno < logging.WARNING:
            return
        if self._bytes_written >= self.max_bytes:
            return
        try:
            with self.lock:
                if self._closed:
                    return
                if not within_window and not self._window_expired_logged:
                    self._window_expired_logged = True
                    note = (
                        f"{time.strftime('%Y-%m-%d %H:%M:%S')} [INFO] "
                        f"已超过启动后 {int(self.window_seconds // 60)} 分钟详细诊断窗口，后续仅记录 WARNING/ERROR。\n"
                    )
                    self._fh.write(note)
                    self._bytes_written += len(note.encode("utf-8", errors="replace"))
                msg = self.format(record) + "\n"
                self._fh.write(msg)
                self._fh.flush()
                self._bytes_written += len(msg.encode("utf-8", errors="replace"))
        except Exception:
            self.handleError(record)

    def close(self) -> None:
        with self.lock:
            self._closed = True
            try:
                self._fh.close()
            except Exception:
                pass
        super().close()


def compute_log_rotation_params(max_total_mb: int) -> tuple[int, int]:
    """Compute (max_bytes_per_file, backup_count) so total rotated logs stay within max_total_mb."""
    total_mb = max(1, min(500, int(max_total_mb)))
    if total_mb == 1:
        return 512 * 1024, 1
    if total_mb == 2:
        return 1024 * 1024, 1
    if total_mb <= 5:
        return 1024 * 1024, total_mb - 1
    backup_count = 4
    max_bytes = (total_mb * 1024 * 1024) // (backup_count + 1)
    return max(256 * 1024, max_bytes), backup_count


def prune_excess_log_files(
    log_dir: Path = LOG_DIR,
    *,
    max_total_mb: int = 10,
    max_backup_count: int = 4,
    active_name: str = LOG_FILE_PATH.name,
) -> int:
    """Remove excess rotated/oldest backup log files when total log size exceeds max_total_mb."""
    if not log_dir.is_dir():
        return 0
    freed = 0
    budget_bytes = max(1, int(max_total_mb)) * 1024 * 1024

    # 1. Remove rotated bing_rewards.log.<N> beyond max_backup_count
    rotated: list[tuple[int, Path]] = []
    for p in log_dir.iterdir():
        if not p.is_file():
            continue
        if p.name.startswith(active_name + "."):
            suffix = p.name.removeprefix(active_name + ".")
            if suffix.isdigit():
                idx = int(suffix)
                if idx > max_backup_count:
                    try:
                        freed += p.stat().st_size
                        p.unlink(missing_ok=True)
                    except OSError:
                        pass
                else:
                    rotated.append((idx, p))

    # 2. If total size across logs/ still exceeds budget, prune oldest rotated/diagnostic files (never active log)
    def _total_log_bytes() -> int:
        total = 0
        for item in log_dir.iterdir():
            if item.is_file() and (item.name.startswith(active_name) or item.name in DIAGNOSTIC_LOG_NAMES):
                try:
                    total += item.stat().st_size
                except OSError:
                    pass
        return total

    if _total_log_bytes() > budget_bytes:
        # Delete highest-numbered (oldest) rotated backups first
        for _idx, p in sorted(rotated, key=lambda pair: pair[0], reverse=True):
            if _total_log_bytes() <= budget_bytes:
                break
            try:
                sz = p.stat().st_size
                p.unlink(missing_ok=True)
                freed += sz
            except OSError:
                pass

    return freed


def apply_log_size_limit(
    logger: logging.Logger,
    max_total_mb: int,
    log_dir: Path = LOG_DIR,
) -> int:
    """Update live RotatingFileHandler rotation limits and prune excess backup files."""
    max_bytes, backup_count = compute_log_rotation_params(max_total_mb)
    for handler in list(logger.handlers):
        if isinstance(handler, RotatingFileHandler):
            handler.maxBytes = max_bytes
            handler.backupCount = backup_count
    return prune_excess_log_files(
        log_dir=log_dir,
        max_total_mb=max_total_mb,
        max_backup_count=backup_count,
    )


def setup_logging(
    log_path: Path = LOG_FILE_PATH,
    ui_callback: LogCallback | None = None,
    max_bytes: int = 3 * 1024 * 1024,
    backup_count: int = 5,
    max_total_mb: int | None = None,
    session_window_seconds: float = 900.0,
    force_session_diag: bool = False,
) -> logging.Logger:
    """Configure application logger with INFO logs and one-time first-run DEBUG diagnostic log."""
    ensure_directories()
    if max_total_mb is not None:
        max_bytes, backup_count = compute_log_rotation_params(max_total_mb)
        prune_excess_log_files(
            log_dir=log_path.parent,
            max_total_mb=max_total_mb,
            max_backup_count=backup_count,
            active_name=log_path.name,
        )
    diag_path = log_path.parent / FIRST_RUN_DIAG_NAME
    enable_diag = force_session_diag or (not diag_path.exists())

    logger = logging.getLogger("bing_rewards")
    logger.setLevel(logging.DEBUG if enable_diag else logging.INFO)
    logger.propagate = False

    # Clear existing handlers to avoid duplicate entries on re-init
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass

    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")

    file_handler = RotatingFileHandler(
        log_path,
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
    )
    file_handler.setLevel(logging.INFO)
    file_handler.setFormatter(fmt)
    logger.addHandler(file_handler)

    if enable_diag:
        diag_cap = 2 * 1024 * 1024
        if max_total_mb is not None:
            diag_cap = min(diag_cap, max(256 * 1024, (max(1, int(max_total_mb)) * 1024 * 1024) // 4))
        session_handler = StartupWindowHandler(
            diag_path,
            window_seconds=session_window_seconds,
            max_bytes=diag_cap,
        )
        session_handler.setFormatter(fmt)
        logger.addHandler(session_handler)

    if sys.stderr is not None:
        stream_handler = logging.StreamHandler(sys.stderr)
        stream_handler.setLevel(logging.INFO)
        stream_handler.setFormatter(fmt)
        logger.addHandler(stream_handler)

    if ui_callback is not None:
        cb_handler = CallbackHandler(ui_callback)
        cb_handler.setLevel(logging.INFO)
        cb_handler.setFormatter(fmt)
        logger.addHandler(cb_handler)

    return logger


def list_log_files(log_dir: Path = LOG_DIR) -> list[Path]:
    """Return active/rotated bing_rewards.log* and startup/session diagnostic logs."""
    if not log_dir.is_dir():
        return []
    diag_order = {name: idx for idx, name in enumerate(DIAGNOSTIC_LOG_NAMES)}
    files = [
        p
        for p in log_dir.iterdir()
        if p.is_file() and (p.name.startswith("bing_rewards.log") or p.name in diag_order)
    ]

    def _sort_key(p: Path) -> tuple[int, int, str]:
        if p.name == "bing_rewards.log":
            return (0, 0, p.name)
        if p.name.startswith("bing_rewards.log."):
            suffix = p.name.removeprefix("bing_rewards.log.")
            return (0, int(suffix) if suffix.isdigit() else 999, p.name)
        return (1, diag_order.get(p.name, 999), p.name)

    files.sort(key=_sort_key)
    return files


def parse_log_level(line: str, fallback: str = "INFO") -> str:
    """Extract log level token from a formatted log line."""
    m = _LOG_LEVEL_RE.match(line)
    if m:
        return m.group(1)
    return fallback


def read_and_filter_log(
    log_path: Path,
    *,
    level: str = "ALL",
    keyword: str = "",
    account_filter: str = "",
    max_lines: int = 1500,
) -> list[tuple[str, str]]:
    """Read tail of a log file and filter by level, account prefix, and keyword (preserving traceback lines)."""
    if not log_path.is_file():
        return []

    target_level = level.upper().strip() or "ALL"
    kw_lower = keyword.strip().lower()
    acc_tag = f"[{account_filter.strip()}]" if str(account_filter or "").strip() else ""
    acc_tag_lower = acc_tag.lower()
    cap = max(1, int(max_lines))

    raw_bytes = log_path.read_bytes()
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        text = raw_bytes.decode("gbk", errors="replace")

    # Filter complete multi-line records BEFORE bounding by max_lines so older matching records are not lost
    result: deque[tuple[str, str]] = deque(maxlen=cap)
    current_level = "INFO"
    current_lines: list[str] = []

    def _flush_record() -> None:
        if not current_lines:
            return
        if target_level != "ALL" and current_level != target_level:
            return
        if acc_tag_lower:
            if acc_tag_lower not in current_lines[0].lower():
                return
        if kw_lower:
            joined = "\n".join(current_lines).lower()
            if kw_lower not in joined:
                return
        for ln in current_lines:
            result.append((current_level, ln))

    for raw in text.splitlines():
        line = raw.rstrip("\r\n")
        m = _LOG_LEVEL_RE.match(line)
        if m:
            _flush_record()
            current_level = m.group(1)
            current_lines = [line]
        else:
            if not current_lines:
                current_lines = [line]
            else:
                current_lines.append(line)
    _flush_record()

    return list(result)


def export_log_lines(lines: list[tuple[str, str]], dest: Path) -> None:
    """Write filtered log lines to a UTF-8 file."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    content = "\n".join(line for _, line in lines)
    if content:
        content += "\n"
    dest.write_text(content, encoding="utf-8")
