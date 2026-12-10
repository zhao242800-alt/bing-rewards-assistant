"""Rotating file logger and thread-safe GUI log bridge."""

from __future__ import annotations

from collections import deque
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import re
from typing import Callable

from .paths import LOG_DIR, LOG_FILE_PATH, ensure_directories

LogCallback = Callable[[str, str], None]
_LOG_LEVEL_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\s+\[(DEBUG|INFO|WARNING|ERROR|CRITICAL)\]")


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


def setup_logging(
    log_path: Path = LOG_FILE_PATH,
    ui_callback: LogCallback | None = None,
    max_bytes: int = 3 * 1024 * 1024,
    backup_count: int = 5,
) -> logging.Logger:
    """Configure root application logger with rotation and optional UI sink."""
    ensure_directories()
    logger = logging.getLogger("bing_rewards")
    logger.setLevel(logging.INFO)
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
    file_handler.setFormatter(fmt)
    logger.addHandler(file_handler)

    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(fmt)
    logger.addHandler(stream_handler)

    if ui_callback is not None:
        cb_handler = CallbackHandler(ui_callback)
        cb_handler.setFormatter(fmt)
        logger.addHandler(cb_handler)

    return logger


def list_log_files(log_dir: Path = LOG_DIR) -> list[Path]:
    """Return active and rotated bing_rewards.log* files ordered newest-first."""
    if not log_dir.is_dir():
        return []
    files = [p for p in log_dir.iterdir() if p.is_file() and p.name.startswith("bing_rewards.log")]

    def _sort_key(p: Path) -> tuple[int, str]:
        if p.name == "bing_rewards.log":
            return (0, p.name)
        suffix = p.name.removeprefix("bing_rewards.log.")
        if suffix.isdigit():
            return (int(suffix), p.name)
        return (999, p.name)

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

    with log_path.open("r", encoding="utf-8", errors="replace") as fh:
        for raw in fh:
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
