"""Rotating file logger and thread-safe GUI log bridge."""

from __future__ import annotations

from collections import deque
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import re
import time
from typing import Callable

from .paths import LOG_DIR, LOG_FILE_PATH, ensure_directories

LogCallback = Callable[[str, str], None]
_LOG_LEVEL_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\s+\[(DEBUG|INFO|WARNING|ERROR|CRITICAL)\]")
SESSION_LATEST_NAME = "session_latest.log"
SESSION_PREV_NAME = "session_prev.log"
DIAGNOSTIC_LOG_NAMES = (
    SESSION_LATEST_NAME,
    SESSION_PREV_NAME,
    "startup_trace.log",
    "startup_error.log",
    "launcher_vbs.log",
    "launcher_vbs_diag.log",
    "launcher_bat.log",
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
    """Capture verbose DEBUG+ logs for the first N minutes after launch into session_latest.log."""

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
        prev_path = self.session_path.with_name(SESSION_PREV_NAME)
        if self.session_path.is_file() and self.session_path.stat().st_size > 0:
            try:
                self.session_path.replace(prev_path)
            except OSError:
                pass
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


def setup_logging(
    log_path: Path = LOG_FILE_PATH,
    ui_callback: LogCallback | None = None,
    max_bytes: int = 3 * 1024 * 1024,
    backup_count: int = 5,
    session_window_seconds: float = 900.0,
) -> logging.Logger:
    """Configure application logger with INFO logs + 15-min post-launch DEBUG session log."""
    ensure_directories()
    logger = logging.getLogger("bing_rewards")
    logger.setLevel(logging.DEBUG)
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

    session_handler = StartupWindowHandler(
        log_path.parent / SESSION_LATEST_NAME,
        window_seconds=session_window_seconds,
    )
    session_handler.setFormatter(fmt)
    logger.addHandler(session_handler)

    stream_handler = logging.StreamHandler()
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
    max_lines: int = 1500,
) -> list[tuple[str, str]]:
    """Read tail of a log file and filter by level and keyword (preserving traceback lines)."""
    if not log_path.is_file():
        return []

    target_level = level.upper().strip() or "ALL"
    kw_lower = keyword.strip().lower()

    # Group multi-line entries (e.g. tracebacks) with their leading timestamped record
    records: deque[tuple[str, list[str]]] = deque(maxlen=max(100, int(max_lines)))
    current_level = "INFO"
    current_lines: list[str] = []

    raw_bytes = log_path.read_bytes()
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        text = raw_bytes.decode("gbk", errors="replace")

    for raw in text.splitlines():
        line = raw.rstrip("\r\n")
        m = _LOG_LEVEL_RE.match(line)
        if m:
            if current_lines:
                records.append((current_level, current_lines))
            current_level = m.group(1)
            current_lines = [line]
        else:
            if not current_lines:
                current_lines = [line]
            else:
                current_lines.append(line)
    if current_lines:
        records.append((current_level, current_lines))

    result: list[tuple[str, str]] = []
    for rec_level, rec_lines in records:
        if target_level != "ALL" and rec_level != target_level:
            continue
        if kw_lower:
            joined = "\n".join(rec_lines).lower()
            if kw_lower not in joined:
                continue
        for ln in rec_lines:
            result.append((rec_level, ln))

    if len(result) > max_lines:
        result = result[-max_lines:]
    return result


def export_log_lines(lines: list[tuple[str, str]], dest: Path) -> None:
    """Write filtered log lines to a UTF-8 file."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    content = "\n".join(line for _, line in lines)
    if content:
        content += "\n"
    dest.write_text(content, encoding="utf-8")
