"""Pure Python stdlib atomic hot-update applicator with SHA-256 verification and auto-rollback.

Executed detached via the already-trusted pythonw.exe (no unsigned .exe needed, zero AV false positives,
and immune to Low Integrity folder ACLs that break taskbar tray icons).
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
from datetime import datetime
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import zipfile

APP_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = APP_DIR.parent
APP_PY_PATH = APP_DIR / "app.py"
LOGS_DIR = PROJECT_ROOT / "logs"
UPDATE_LOG_PATH = LOGS_DIR / "updater.log"
BOOT_MARKER_PATH = LOGS_DIR / ".boot_ok"
UPDATES_DIR = PROJECT_ROOT / "data" / "updates"
PENDING_FILE_PATH = UPDATES_DIR / "pending.txt"
BACKUP_DIR = UPDATES_DIR / "backup"
MAX_LOG_BYTES = 512 * 1024

_ALLOWED_EXACT_FILES = frozenset(
    {
        "app/app.py",
        "app/apply_update.py",
        "app/make_release_bundle.py",
        "app/requirements.txt",
        "app/LICENSE",
        "README.md",
        "启动助手.vbs",
    }
)
_ALLOWED_PREFIXES = ("app/src/", "app/tests/")
_ALLOWED_DIRS = frozenset({"app/"})


def _write_log(msg: str) -> None:
    try:
        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        if UPDATE_LOG_PATH.is_file() and UPDATE_LOG_PATH.stat().st_size > MAX_LOG_BYTES:
            UPDATE_LOG_PATH.unlink(missing_ok=True)
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with UPDATE_LOG_PATH.open("a", encoding="utf-8", errors="replace") as fh:
            fh.write(f"{ts} {msg}\n")
    except Exception:
        pass


def _show_box(text: str, icon: int = 0x30) -> None:
    if os.environ.get("BING_LAUNCHER_NO_UI") == "1" or sys.platform != "win32":
        _write_log(f"Dialog suppressed: {text.replace(chr(10), ' ')}")
        return
    try:
        ctypes.windll.user32.MessageBoxW(None, text, "Bing Rewards 助手", icon)
    except Exception:
        pass


def _wait_for_pid_exit(pid: int, timeout_sec: float = 15.0) -> None:
    if pid <= 0:
        return
    if sys.platform == "win32":
        SYNCHRONIZE = 0x00100000
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        handle = kernel32.OpenProcess(SYNCHRONIZE, False, pid)
        if not handle:
            _write_log(f"Old process PID={pid} already exited.")
            return
        try:
            _write_log(f"Waiting up to {timeout_sec:.0f}s for PID={pid} to exit...")
            kernel32.WaitForSingleObject(handle, int(timeout_sec * 1000))
        finally:
            kernel32.CloseHandle(handle)
    else:
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
                time.sleep(0.2)
            except OSError:
                break


def _read_pending(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip().lower()] = v.strip()
    return out


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest().lower()


def _is_safe_member(raw_name: str) -> tuple[bool, str]:
    if not raw_name or not raw_name.strip():
        return False, ""
    norm = raw_name.replace("\\", "/").lstrip()
    if norm.startswith("/") or ":" in norm:
        return False, ""
    parts = [p for p in norm.split("/") if p]
    if any(p in (".", "..") for p in parts):
        return False, ""
    if norm.endswith("/"):
        if norm in _ALLOWED_DIRS or norm.startswith(_ALLOWED_PREFIXES):
            return True, norm
        return False, ""
    if norm in _ALLOWED_EXACT_FILES or norm.startswith(_ALLOWED_PREFIXES):
        return True, norm
    return False, ""


def _clear_pycaches(root: Path) -> None:
    if not root.is_dir():
        return
    for p in list(root.rglob("__pycache__")):
        if p.is_dir():
            shutil.rmtree(p, ignore_errors=True)


def _backup_current_code() -> None:
    if BACKUP_DIR.exists():
        shutil.rmtree(BACKUP_DIR, ignore_errors=True)
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    if APP_PY_PATH.is_file():
        shutil.copy2(APP_PY_PATH, BACKUP_DIR / "app.py")
    src_dir = APP_DIR / "src"
    if src_dir.is_dir():
        shutil.copytree(
            src_dir,
            BACKUP_DIR / "src",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
        )
    _write_log(f"Backed up current app.py and src/ to {BACKUP_DIR}")


def _restore_backup_code() -> None:
    bak_app = BACKUP_DIR / "app.py"
    bak_src = BACKUP_DIR / "src"
    if bak_app.is_file():
        shutil.copy2(bak_app, APP_PY_PATH)
    if bak_src.is_dir():
        target_src = APP_DIR / "src"
        if target_src.exists():
            shutil.rmtree(target_src, ignore_errors=True)
        shutil.copytree(bak_src, target_src)
    _clear_pycaches(APP_DIR)
    _write_log(f"Restored backup code from {BACKUP_DIR}")


def _launch_app(relaunch_args: list[str], boot_timeout_sec: float = 6.0, kill_on_fail: bool = True) -> bool:
    BOOT_MARKER_PATH.unlink(missing_ok=True)
    cmd = [sys.executable, "-s", str(APP_PY_PATH), *relaunch_args]
    flags = 0
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    _write_log(f"Launching: {cmd}")
    proc = subprocess.Popen(cmd, cwd=str(PROJECT_ROOT), creationflags=flags)

    deadline = time.monotonic() + boot_timeout_sec
    while time.monotonic() < deadline:
        time.sleep(0.2)
        if BOOT_MARKER_PATH.is_file():
            _write_log("Verified: app.py booted cleanly (.boot_ok detected).")
            return True
        if proc.poll() is not None:
            _write_log(f"ERROR: app.py exited early with rc={proc.returncode}")
            return False

    _write_log(f"ERROR: app.py did not write .boot_ok within {boot_timeout_sec:.1f}s.")
    if kill_on_fail and proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=2.0)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
    return False


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else list(argv)
    old_pid = 0
    if args:
        try:
            old_pid = int(args[0])
        except ValueError:
            old_pid = 0

    _write_log(f"=== Pure-Python Hot-Update Start (old_pid={old_pid}, exe={sys.executable}) ===")
    _wait_for_pid_exit(old_pid, timeout_sec=15.0)
    time.sleep(0.3)

    if not PENDING_FILE_PATH.is_file():
        _write_log("pending.txt not found, launching app normally.")
        return 0 if _launch_app([], boot_timeout_sec=5.0, kill_on_fail=False) else 1

    try:
        manifest = _read_pending(PENDING_FILE_PATH)
    except Exception as exc:
        _write_log(f"ERROR reading pending.txt: {exc}")
        PENDING_FILE_PATH.unlink(missing_ok=True)
        return 0 if _launch_app([], boot_timeout_sec=5.0, kill_on_fail=False) else 1

    zip_path = Path(manifest.get("zip", ""))
    expected_sha = manifest.get("sha256", "").lower()
    target_version = manifest.get("version", "")
    relaunch_args = [a for a in manifest.get("args", "").split() if a]

    if not zip_path.is_file() or not expected_sha:
        _write_log("ERROR: staged zip or sha256 missing.")
        PENDING_FILE_PATH.unlink(missing_ok=True)
        _show_box("更新包缺失或校验信息不完整，已取消本次更新并启动原版本。", 0x30)
        return 0 if _launch_app(relaunch_args, boot_timeout_sec=5.0, kill_on_fail=False) else 1

    actual_sha = _sha256_file(zip_path)
    if actual_sha != expected_sha:
        _write_log(f"ERROR: SHA-256 mismatch expected={expected_sha} actual={actual_sha}")
        PENDING_FILE_PATH.unlink(missing_ok=True)
        zip_path.unlink(missing_ok=True)
        _show_box("更新包 SHA-256 校验失败，文件可能已损坏，已取消更新并启动原版本。", 0x10)
        return 0 if _launch_app(relaunch_args, boot_timeout_sec=5.0, kill_on_fail=False) else 1

    # Pre-validate zip entries before touching disk
    try:
        has_app_py = False
        with zipfile.ZipFile(zip_path, "r") as zf:
            if zf.testzip() is not None:
                raise ValueError("ZIP CRC check failed")
            for info in zf.infolist():
                ok, norm = _is_safe_member(info.filename)
                if not ok:
                    raise ValueError(f"Disallowed zip entry: {info.filename}")
                if norm == "app/app.py":
                    has_app_py = True
        if not has_app_py:
            raise ValueError("Missing app/app.py in update bundle")
    except Exception as exc:
        _write_log(f"ERROR: zip validation failed: {exc}")
        PENDING_FILE_PATH.unlink(missing_ok=True)
        zip_path.unlink(missing_ok=True)
        _show_box(f"更新包安全校验未通过：{exc}\n\n已取消更新并启动原版本。", 0x10)
        return 0 if _launch_app(relaunch_args, boot_timeout_sec=5.0, kill_on_fail=False) else 1

    # Backup and extract atomically
    try:
        _backup_current_code()
        root_resolved = PROJECT_ROOT.resolve()
        with zipfile.ZipFile(zip_path, "r") as zf:
            for info in zf.infolist():
                ok, norm = _is_safe_member(info.filename)
                if not ok or norm.endswith("/"):
                    continue
                dest = (root_resolved / norm).resolve()
                if root_resolved not in dest.parents:
                    raise ValueError(f"Path escape blocked: {info.filename}")
                dest.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as src_fh, dest.open("wb") as dst_fh:
                    shutil.copyfileobj(src_fh, dst_fh)
        _clear_pycaches(APP_DIR)
        _write_log(f"Extracted version {target_version} cleanly.")
    except Exception as exc:
        _write_log(f"ERROR during extraction, rolling back: {exc}")
        try:
            _restore_backup_code()
        except Exception as rb_exc:
            _write_log(f"Rollback error: {rb_exc}")
        PENDING_FILE_PATH.unlink(missing_ok=True)
        _show_box(f"应用更新时出错，已自动回滚到旧版本：\n{exc}", 0x10)
        return 0 if _launch_app(relaunch_args, boot_timeout_sec=5.0, kill_on_fail=False) else 1

    # Boot updated app and verify handshake; auto-rollback on failure
    if _launch_app(relaunch_args, boot_timeout_sec=6.0, kill_on_fail=True):
        PENDING_FILE_PATH.unlink(missing_ok=True)
        zip_path.unlink(missing_ok=True)
        try:
            UPDATES_DIR.mkdir(parents=True, exist_ok=True)
            (UPDATES_DIR / "last_updated.txt").write_text(target_version, encoding="utf-8")
        except Exception:
            pass
        _write_log(f"Hot-update to {target_version} succeeded!")
        return 0

    _write_log(f"ERROR: new version {target_version} failed to boot, triggering automatic rollback!")
    try:
        _restore_backup_code()
    except Exception as rb_exc:
        _write_log(f"Rollback error: {rb_exc}")
    PENDING_FILE_PATH.unlink(missing_ok=True)
    zip_path.unlink(missing_ok=True)
    _show_box(
        f"新版本 ({target_version}) 启动校验未通过，已自动回滚到更新前的稳定版本。\n\n详细日志：{UPDATE_LOG_PATH}",
        0x30,
    )
    return 0 if _launch_app(relaunch_args, boot_timeout_sec=5.0, kill_on_fail=False) else 1


if __name__ == "__main__":
    raise SystemExit(main())
