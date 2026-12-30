"""Lightweight GitHub Releases hot-updater (zero third-party dependencies, SHA-256 verified)."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable
import zipfile

from .paths import APPLY_UPDATE_SCRIPT, UPDATES_DIR
from .version import APP_VERSION, DEFAULT_UPDATE_MIRROR_URL, GITHUB_REPO, SOURCE_BUNDLE_PREFIX

MAX_DOWNLOAD_BYTES = 10 * 1024 * 1024  # 10 MB safety cap (source bundles are ~80 KB)
MAX_EXTRACTED_BYTES = 20 * 1024 * 1024
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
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


class UpdateError(RuntimeError):
    """Raised when checking, downloading, or validating an update fails."""


@dataclass
class UpdateInfo:
    current_version: str
    latest_version: str
    has_update: bool
    release_name: str = ""
    release_notes: str = ""
    release_url: str = ""
    download_url: str = ""
    asset_name: str = ""
    asset_size: int = 0
    expected_sha256: str = ""
    published_at: str = ""


def parse_version(raw: str) -> tuple[int, ...]:
    """Parse version string like 'v1.2.3' or '1.2.3' into an integer tuple."""
    cleaned = str(raw or "").strip().lstrip("vV")
    if not cleaned:
        return (0,)
    # Drop pre-release / build suffixes after '-' or '+'
    core = re.split(r"[-+]", cleaned, maxsplit=1)[0]
    nums: list[int] = []
    for part in core.split("."):
        m = re.match(r"(\d+)", part.strip())
        nums.append(int(m.group(1)) if m else 0)
    return tuple(nums) if nums else (0,)


def is_newer_version(remote: str, current: str = APP_VERSION) -> bool:
    """Return True if remote semver tuple is strictly greater than current."""
    r = parse_version(remote)
    c = parse_version(current)
    max_len = max(len(r), len(c))
    r_pad = r + (0,) * (max_len - len(r))
    c_pad = c + (0,) * (max_len - len(c))
    return r_pad > c_pad


def _classify_mirror_or_proxy(raw: str) -> tuple[str, str]:
    """Return (explicit_proxy_url, mirror_prefix_url) from user setting."""
    val = str(raw or "").strip()
    if not val:
        return "", ""
    if not val.startswith(("http://", "https://")):
        # Bare host:port like 127.0.0.1:7890
        if re.match(r"^(?:127\.0\.0\.1|localhost|\d{1,3}(?:\.\d{1,3}){3}):\d+$", val, re.I):
            return f"http://{val}", ""
        val = "https://" + val
    parsed = urllib.parse.urlparse(val)
    host = (parsed.hostname or "").lower()
    if host in ("127.0.0.1", "localhost", "::1") and parsed.port and parsed.path in ("", "/"):
        return f"{parsed.scheme}://{parsed.netloc}", ""
    return "", val.rstrip("/")


def _build_url_candidates(url: str, mirror_prefix: str) -> list[str]:
    candidates: list[str] = []
    if url.startswith("https://github.com/"):
        if mirror_prefix:
            candidates.append(f"{mirror_prefix}/{url}")
            candidates.append(url)
        else:
            candidates.append(url)
            default_prefix = DEFAULT_UPDATE_MIRROR_URL.rstrip("/")
            if default_prefix:
                candidates.append(f"{default_prefix}/{url}")
    else:
        candidates.append(url)
    return candidates


def _http_open_with_fallback(
    url: str,
    *,
    headers: dict[str, str],
    mirror_or_proxy: str = "",
    timeout: float = 15.0,
):
    """Open URL using explicit proxy -> system proxy -> direct fallback (isolated from Bing bypass_proxy)."""
    explicit_proxy, mirror_prefix = _classify_mirror_or_proxy(mirror_or_proxy)
    urls = _build_url_candidates(url, mirror_prefix)

    proxy_configs: list[dict[str, str] | None] = []
    if explicit_proxy:
        proxy_configs.append({"http": explicit_proxy, "https": explicit_proxy})
    proxy_configs.append(None)  # System proxy via urllib.request.ProxyHandler()
    proxy_configs.append({})    # Direct connection fallback

    last_exc: Exception | None = None
    for idx, target_url in enumerate(urls):
        is_last_url = idx == len(urls) - 1
        for pcfg in proxy_configs:
            handler = urllib.request.ProxyHandler() if pcfg is None else urllib.request.ProxyHandler(pcfg)
            opener = urllib.request.build_opener(handler)
            req = urllib.request.Request(target_url, headers=headers, method="GET")
            try:
                return opener.open(req, timeout=timeout)
            except urllib.error.HTTPError as exc:
                last_exc = exc
                if is_last_url:
                    raise
                break
            except Exception as exc:
                last_exc = exc
                continue
    if last_exc is not None:
        raise last_exc
    raise UpdateError("无法连接到更新服务器")


def _parse_sha256sums(text: str, asset_name: str) -> str:
    """Extract 64-hex SHA-256 for asset_name from sha256sums.txt content."""
    target = asset_name.strip().lower()
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) >= 2 and _SHA256_RE.match(parts[0]):
            fname = parts[-1].lstrip("*").strip().lower()
            if fname == target or fname.endswith("/" + target):
                return parts[0].lower()
    return ""


def check_for_updates(
    *,
    current_version: str = APP_VERSION,
    repo: str = GITHUB_REPO,
    mirror_or_proxy: str = "",
    timeout: float = 15.0,
) -> UpdateInfo:
    """Query GitHub Releases latest endpoint and return UpdateInfo."""
    api_url = f"https://api.github.com/repos/{repo}/releases/latest"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"BingRewardsAssistant/{current_version}",
    }
    try:
        with _http_open_with_fallback(
            api_url,
            headers=headers,
            mirror_or_proxy=mirror_or_proxy,
            timeout=timeout,
        ) as resp:
            payload = json.loads(resp.read(2 * 1024 * 1024).decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return UpdateInfo(
                current_version=current_version,
                latest_version=current_version,
                has_update=False,
                release_notes="GitHub 仓库尚未发布任何 Release 版本。",
            )
        raise UpdateError(f"GitHub Releases API 返回 HTTP {exc.code}") from exc
    except Exception as exc:
        raise UpdateError(f"检查更新失败（网络不可达，可在设置中填写更新镜像或本地代理）：{exc}") from exc

    tag = str(payload.get("tag_name") or "").strip()
    latest_ver = tag.lstrip("vV") or current_version
    release_name = str(payload.get("name") or tag or latest_ver).strip()
    release_notes = str(payload.get("body") or "").strip()
    release_url = str(payload.get("html_url") or f"https://github.com/{repo}/releases").strip()
    published_at = str(payload.get("published_at") or "").strip()

    assets = payload.get("assets") or []
    bundle_asset: dict | None = None
    sums_asset: dict | None = None
    for item in assets:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "")
        low = name.lower()
        if low.startswith(SOURCE_BUNDLE_PREFIX) and low.endswith(".zip"):
            bundle_asset = item
        elif low in ("sha256sums.txt", "checksums.txt"):
            sums_asset = item

    download_url = ""
    asset_name = ""
    asset_size = 0
    expected_sha = ""

    if bundle_asset is not None:
        asset_name = str(bundle_asset.get("name") or "")
        download_url = str(bundle_asset.get("browser_download_url") or "")
        asset_size = int(bundle_asset.get("size") or 0)
        digest = str(bundle_asset.get("digest") or "").strip()
        if digest.lower().startswith("sha256:"):
            cand = digest.split(":", 1)[1].strip().lower()
            if _SHA256_RE.match(cand):
                expected_sha = cand

        if not expected_sha and sums_asset is not None:
            sums_url = str(sums_asset.get("browser_download_url") or "")
            if sums_url:
                try:
                    with _http_open_with_fallback(
                        sums_url,
                        headers={"User-Agent": headers["User-Agent"]},
                        mirror_or_proxy=mirror_or_proxy,
                        timeout=timeout,
                    ) as sresp:
                        sums_txt = sresp.read(256 * 1024).decode("utf-8", errors="replace")
                    expected_sha = _parse_sha256sums(sums_txt, asset_name)
                except Exception:
                    expected_sha = ""

    has_update = is_newer_version(latest_ver, current_version)
    return UpdateInfo(
        current_version=current_version,
        latest_version=latest_ver,
        has_update=has_update,
        release_name=release_name,
        release_notes=release_notes,
        release_url=release_url,
        download_url=download_url,
        asset_name=asset_name,
        asset_size=asset_size,
        expected_sha256=expected_sha,
        published_at=published_at,
    )


def is_allowed_bundle_member(raw_name: str) -> tuple[bool, str]:
    """Validate zip member path against strict allowlist (matches Launcher.cs)."""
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


def validate_source_bundle_zip(zip_path: Path) -> list[str]:
    """Validate downloaded source hot-update zip for path safety, size cap, and required files."""
    if not zip_path.is_file():
        raise UpdateError("更新包文件不存在")

    members: list[str] = []
    total_uncompressed = 0
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            bad = zf.testzip()
            if bad is not None:
                raise UpdateError(f"更新包 ZIP 内部 CRC 损坏：{bad}")
            for info in zf.infolist():
                ok, norm = is_allowed_bundle_member(info.filename)
                if not ok:
                    raise UpdateError(f"更新包包含不允许的路径：{info.filename}")
                total_uncompressed += max(0, int(info.file_size))
                if total_uncompressed > MAX_EXTRACTED_BYTES:
                    raise UpdateError("更新包解压体积超出安全限制")
                if not norm.endswith("/"):
                    members.append(norm)
    except zipfile.BadZipFile as exc:
        raise UpdateError("下载的文件不是有效的 ZIP 压缩包") from exc

    if "app/app.py" not in members or "app/src/version.py" not in members:
        raise UpdateError("更新包缺少核心入口文件 (app/app.py 或 app/src/version.py)")
    return members


def download_and_stage_update(
    info: UpdateInfo,
    *,
    updates_dir: Path = UPDATES_DIR,
    mirror_or_proxy: str = "",
    relaunch_args: str = "",
    timeout: float = 30.0,
    on_progress: Callable[[int, int], None] | None = None,
) -> Path:
    """Download, SHA-256 verify, zip-validate, and stage update for 启动助手.exe --apply-update."""
    if not info.download_url:
        raise UpdateError("该 Release 未附带源码热更新包 (bing-rewards-src-*.zip)")
    if not _SHA256_RE.match(info.expected_sha256 or ""):
        raise UpdateError("该 Release 缺少有效的 SHA-256 校验值，出于安全原因拒绝自动更新")

    updates_dir.mkdir(parents=True, exist_ok=True)
    tmp_zip = updates_dir / "staged.zip.tmp"
    staged_zip = updates_dir / "staged.zip"
    pending_file = updates_dir / "pending.txt"

    headers = {"User-Agent": f"BingRewardsAssistant/{info.current_version}"}
    sha = hashlib.sha256()
    downloaded = 0
    total = max(0, int(info.asset_size))

    try:
        with _http_open_with_fallback(
            info.download_url,
            headers=headers,
            mirror_or_proxy=mirror_or_proxy,
            timeout=timeout,
        ) as resp, tmp_zip.open("wb") as fh:
            if total <= 0:
                cl = resp.headers.get("Content-Length")
                if cl and cl.isdigit():
                    total = int(cl)
            while True:
                chunk = resp.read(32768)
                if not chunk:
                    break
                downloaded += len(chunk)
                if downloaded > MAX_DOWNLOAD_BYTES:
                    raise UpdateError("更新包下载体积超出安全上限 (10 MB)")
                sha.update(chunk)
                fh.write(chunk)
                if on_progress is not None:
                    try:
                        on_progress(downloaded, total)
                    except Exception:
                        pass
    except UpdateError:
        tmp_zip.unlink(missing_ok=True)
        raise
    except Exception as exc:
        tmp_zip.unlink(missing_ok=True)
        raise UpdateError(f"下载更新包失败：{exc}") from exc

    actual_sha = sha.hexdigest().lower()
    if actual_sha != info.expected_sha256.lower():
        tmp_zip.unlink(missing_ok=True)
        raise UpdateError(
            f"SHA-256 校验不匹配（期望 {info.expected_sha256[:12]}...，实际 {actual_sha[:12]}...）"
        )

    try:
        validate_source_bundle_zip(tmp_zip)
    except Exception:
        tmp_zip.unlink(missing_ok=True)
        raise

    tmp_zip.replace(staged_zip)
    manifest_lines = [
        f"zip={staged_zip.resolve()}",
        f"sha256={actual_sha}",
        f"version={info.latest_version}",
        f"args={relaunch_args.strip()}",
    ]
    pending_file.write_text("\n".join(manifest_lines) + "\n", encoding="utf-8")
    return pending_file


def trigger_launcher_apply_update(
    apply_script: Path = APPLY_UPDATE_SCRIPT,
    current_pid: int | None = None,
) -> None:
    """Spawn pure-Python app/apply_update.py detached via trusted pythonw.exe (zero unsigned .exe)."""
    if not apply_script.is_file():
        raise UpdateError(f"未找到热更新执行脚本：{apply_script}")
    pid = os.getpid() if current_pid is None else int(current_pid)
    flags = 0
    if os.name == "nt":
        flags = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
    subprocess.Popen(
        [sys.executable, "-s", str(apply_script), str(pid)],
        cwd=str(apply_script.parent.parent),
        creationflags=flags,
        close_fds=True,
    )


def consume_last_updated_marker(updates_dir: Path = UPDATES_DIR) -> str | None:
    """If a hot update just succeeded, consume and return the newly installed version."""
    marker = updates_dir / "last_updated.txt"
    if not marker.is_file():
        return None
    try:
        ver = marker.read_text(encoding="utf-8", errors="replace").strip()
        marker.unlink(missing_ok=True)
        return ver or APP_VERSION
    except OSError:
        return None
