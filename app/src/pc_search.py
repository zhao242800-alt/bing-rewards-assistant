"""Zero-dependency native CDP + local Microsoft Edge automation for CN Bing PC search & Daily Set."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import json
import logging
import os
import random
import re
import shutil
import socket
import subprocess
import threading
import time
import urllib.parse
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable

from .cdp_client import CDPError, CDPPageClient
from .config import AppConfig
from .exceptions import (
    HumanVerificationRequiredError,
    LoginRequiredError,
    TaskCancelledError,
)
from .http_client import http_request
from .mobile_rewards import (
    DailySetCard,
    build_mobile_oauth_authorize_url,
    extract_oauth_code_from_url,
    extract_oauth_error_from_url,
)
from .paths import EDGE_PROFILE_DIR, ensure_directories
from .proxy_utils import LocalProxyRelay, ensure_proxy_ready, mask_proxy_url

BING_CN_URL = "https://cn.bing.com/"
REWARDS_USERINFO_URL = "https://rewards.bing.com/api/getuserinfo?type=1"
REWARDS_DASHBOARD_URL = "https://rewards.bing.com/"
REWARDS_EARN_URL = "https://rewards.bing.com/earn"
REWARDS_FLYOUT_URL = "https://cn.bing.com/rewards/panelflyout?channel=bingflyout&partnerId=BingRewards"
REWARDS_INSTANT_WIN_URL = "https://aka.ms/win-HVA?form=ML2YG7&OCID=ML2YG7&PUBL=RewardsDO&CREA=ML2YG7"
EDGE_BROWSE_URLS = (
    "https://cn.bing.com/",
    "https://ntp.msn.com/edge/ntp",
    "https://rewards.bing.com/",
)
DESKTOP_APP_UA_SUFFIX = "MSRewards/Desktop/1.25.0"
DESKTOP_APP_SOURCE_HEADER = "msrewards-desktop"


def mask_oauth_url(url: str) -> str:
    """Redact sensitive OAuth query/fragment values before writing URLs into logs."""
    if not url:
        return ""
    return re.sub(r"([?&#](?:code|access_token|refresh_token|id_token)=)[^&#]+", r"\1***", url, flags=re.IGNORECASE)


def is_bing_search_url(url: str) -> bool:
    """Return True only for cn.bing.com / www.bing.com homepage or /search pages (excludes rewards/panelflyout)."""
    if not url:
        return False
    parsed = urllib.parse.urlparse(url.lower())
    if parsed.netloc not in ("cn.bing.com", "www.bing.com", "bing.com"):
        return False
    path = parsed.path or "/"
    return path in ("", "/") or path.startswith("/search")

_LOGIN_HOST_PATTERNS = (
    "login.live.com",
    "login.microsoftonline.com",
    "account.live.com",
)
_ACCOUNT_BANNER_KEYWORDS = (
    "unusual search activity",
    "account has been suspended",
    "异常搜索活动",
    "账号已被暂停",
    "帐户已被暂停",
)
_INTERSTITIAL_CHALLENGE_KEYWORDS = (
    "verify you are human",
    "人机验证",
    "请完成安全验证",
    "验证您是真人",
    "captcha",
    "hcaptcha",
    "turnstile",
)

# Disposable Edge cache & telemetry paths safe to remove on close (preserves Cookies & login!)
_DISPOSABLE_PROFILE_PATHS = (
    "BrowserMetrics",
    "BrowserMetrics-spare.pma",
    "GPUPersistentCache",
    "ShaderCache",
    "GrShaderCache",
    "GraphiteDawnCache",
    "Crashpad",
    "component_crx_cache",
    "ProvenanceData",
    "ProvenanceDataTensors",
    "Subresource Filter",
    "Edge Wallet",
    "Edge Entity Extraction",
    "Edge Shopping",
    "EdgeLanguageDetectionModel",
    "Speech Recognition",
    "Safe Browsing",
    "hyphen-data",
    "Typosquatting",
    "ZxcvbnData",
    "Edge Sidebar",
    "Edge Signal Triggers",
    "SmartScreen",
    "Trust Protection Lists",
    "Default/Cache",
    "Default/Code Cache",
    "Default/GPUCache",
    "Default/DawnWebGPUCache",
    "Default/DawnGraphiteCache",
    "Default/Service Worker",
    "Default/Extensions",
    "Default/ExtensionActivityEdge",
    "Default/EdgeCoupons",
)

_MINIMIZED_SAME_TAB_GUARD_JS = """
(() => {
    window.__brAllowPopups = false;
    const isBlockedUrl = (raw) => {
        if (!raw || typeof raw !== 'string') return false;
        const s = raw.trim();
        const low = s.toLowerCase();
        if (!s || s === '#' || low.startsWith('javascript:') || low.startsWith('about:')) return false;
        if (/^[a-z][a-z0-9+.-]*:/.test(low) && !low.startsWith('http://') && !low.startsWith('https://')) {
            return true;
        }
        return /\\.(?:pdf|zip|rar|7z|exe|msi|apk|dmg)(?:$|[?#])/i.test(low);
    };
    try {
        if (!window.__brOpenHooked) {
            window.__brOpenHooked = true;
            const origOpen = window.open ? window.open.bind(window) : null;
            window.open = function(url, target, features) {
                if (window.__brAllowPopups && origOpen) {
                    return origOpen(url, target, features);
                }
                if (url && typeof url === 'string') {
                    const low = url.trim().toLowerCase();
                    if (!low || low === '#' || low.startsWith('about:') || low.startsWith('javascript:')) {
                        return window;
                    }
                    if (!isBlockedUrl(url)) {
                        window.location.href = url;
                    }
                }
                return window;
            };
            const origFocus = window.focus ? window.focus.bind(window) : null;
            window.focus = function() {
                if (window.__brAllowPopups && origFocus) return origFocus();
            };
            const origAlert = window.alert ? window.alert.bind(window) : null;
            window.alert = function(msg) {
                if (window.__brAllowPopups && origAlert) return origAlert(msg);
            };
            const origConfirm = window.confirm ? window.confirm.bind(window) : null;
            window.confirm = function(msg) {
                if (window.__brAllowPopups && origConfirm) return origConfirm(msg);
                return false;
            };
            const origPrompt = window.prompt ? window.prompt.bind(window) : null;
            window.prompt = function(msg, d) {
                if (window.__brAllowPopups && origPrompt) return origPrompt(msg, d);
                return null;
            };
            if (window.Notification && typeof window.Notification.requestPermission === 'function') {
                const origReq = window.Notification.requestPermission.bind(window.Notification);
                window.Notification.requestPermission = function() {
                    if (window.__brAllowPopups) return origReq();
                    return Promise.resolve('denied');
                };
            }
        }
    } catch (e) {}

    const stripTargets = () => {
        if (window.__brAllowPopups) return;
        document.querySelectorAll('base[target], form[target]').forEach(el => el.setAttribute('target', '_self'));
        document.querySelectorAll('a[target], area[target], [role="link"][target]').forEach(el => {
            el.setAttribute('target', '_self');
            el.removeAttribute('rel');
        });
    };
    stripTargets();

    if (!window.__brForceSameTab) {
        window.__brForceSameTab = true;
        const findAnchor = (ev) => {
            const path = ev.composedPath ? ev.composedPath() : [ev.target];
            for (const node of path) {
                if (!node) continue;
                if (node.tagName === 'A' || node.tagName === 'AREA') return node;
                if (node.getAttribute && node.getAttribute('role') === 'link' && node.getAttribute('href')) {
                    return node;
                }
            }
            return ev.target && ev.target.closest ? ev.target.closest('a, area, [role="link"][href]') : null;
        };
        const forceSelf = (ev) => {
            if (window.__brAllowPopups) return;
            const a = findAnchor(ev);
            if (a) {
                a.setAttribute('target', '_self');
                a.removeAttribute('rel');
                a.removeAttribute('download');
                const href = a.getAttribute('href') || a.href || '';
                if (isBlockedUrl(href)) {
                    ev.preventDefault();
                    ev.stopPropagation();
                }
            }
            const form = ev.target && ev.target.closest ? ev.target.closest('form') : null;
            if (form) form.setAttribute('target', '_self');
        };
        const blockAux = (ev) => {
            if (window.__brAllowPopups) return;
            forceSelf(ev);
            if (ev.type === 'auxclick' || ev.ctrlKey || ev.metaKey || ev.shiftKey) {
                const a = findAnchor(ev);
                if (a && a.href && !isBlockedUrl(a.href)) {
                    ev.preventDefault();
                    ev.stopPropagation();
                    window.location.href = a.href;
                }
            }
        };
        for (const evt of ['pointerdown', 'mousedown', 'mouseup', 'click']) {
            document.addEventListener(evt, forceSelf, { capture: true });
            document.addEventListener(evt, forceSelf, { capture: false });
        }
        document.addEventListener('auxclick', blockAux, { capture: true });
        window.addEventListener('beforeunload', (ev) => {
            if (!window.__brAllowPopups && ev) {
                try { delete ev.returnValue; } catch (e) {}
            }
        }, { capture: true });
        document.addEventListener('DOMContentLoaded', stripTargets, { once: true });
    }
})()
"""


def _prepare_profile_preferences(profile_dir: Path) -> None:
    """Keep Edge exit clean and block intrusive permission/popup dialogs in profile Preferences."""
    default_dir = profile_dir / "Default"
    default_dir.mkdir(parents=True, exist_ok=True)
    pref_path = default_dir / "Preferences"
    data: dict[str, Any] = {}
    if pref_path.is_file():
        try:
            loaded = json.loads(pref_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except Exception:
            data = {}

    profile = data.setdefault("profile", {})
    if not isinstance(profile, dict):
        profile = {}
        data["profile"] = profile
    profile["exit_type"] = "Normal"
    profile["exited_cleanly"] = True

    cs = profile.setdefault("default_content_setting_values", {})
    if not isinstance(cs, dict):
        cs = {}
        profile["default_content_setting_values"] = cs
    for key in (
        "notifications",
        "popups",
        "geolocation",
        "media_stream_mic",
        "media_stream_camera",
        "midi_sysex",
        "sensors",
        "local_network_access",
        "local_network",
        "loopback_network",
        "automatic_downloads",
    ):
        cs[key] = 2

    browser_sec = data.setdefault("browser", {})
    if isinstance(browser_sec, dict):
        browser_sec["has_seen_welcome_page"] = True
        browser_sec["check_default_browser"] = False

    try:
        pref_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


@dataclass
class PcPointsProgress:
    """Real-time PC search progress from Microsoft Rewards dashboard API."""

    current_points: int = 0
    max_points: int = 60
    available_points: int = 0
    verified_from_api: bool = False


def parse_pc_points_from_userinfo(data: dict[str, Any], fallback_max: int = 60) -> PcPointsProgress:
    """Parse PC search progress from /api/getuserinfo or dashboard JSON."""
    dashboard = data.get("dashboard", data) if isinstance(data, dict) else {}
    user_status = dashboard.get("userStatus", {}) if isinstance(dashboard, dict) else {}
    counters = user_status.get("counters", {}) if isinstance(user_status, dict) else {}
    if not counters and isinstance(dashboard, dict):
        counters = dashboard.get("userCounters", {}) or {}

    available = int(user_status.get("availablePoints", 0) or 0)
    pc_items = counters.get("pcSearch", []) if isinstance(counters, dict) else []

    total_current = 0
    total_max = 0
    if isinstance(pc_items, list):
        for item in pc_items:
            if not isinstance(item, dict):
                continue
            total_current += int(item.get("pointProgress", 0) or 0)
            total_max += int(item.get("pointMax", 0) or 0)

    if total_max <= 0:
        total_max = fallback_max

    return PcPointsProgress(
        current_points=total_current,
        max_points=total_max,
        available_points=available,
        verified_from_api=bool(pc_items),
    )


def _get_work_area() -> tuple[int, int, int, int]:
    """Return Windows desktop work area (left, top, right, bottom) excluding taskbar."""
    if os.name == "nt":
        rect = wintypes.RECT()
        if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0):
            return int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)
    return 0, 0, 1280, 720


_INSTANT_WIN_BOILERPLATE = (
    "你会成为即时赢家吗?",
    "你会成为即时赢家吗？",
    "查看您是否中奖",
    "查看你是否中奖",
    "查看你是否是即时获奖者",
    "查看您是否是即时获奖者",
    "想要赢取即时奖品",
    "即时中奖官方规则",
    "今天参与即时抽奖，搜索即可赢取丰厚奖品，看看你是否中奖。",
    "will you be an instant winner?",
    "see if you won",
    "check if you won",
    "instant win official rules",
)
_INSTANT_WIN_LOSE_KEYWORDS = (
    "未中奖",
    "没有中奖",
    "未能中奖",
    "并未中奖",
    "尚未中奖",
    "很遗憾",
    "遗憾",
    "不好意思",
    "下次好运",
    "明天再来",
    "明天再试",
    "明天继续",
    "再接再厉",
    "今天没有赢",
    "没有赢",
    "未获得",
    "没有获得",
    "不是今天",
    "not a winner",
    "didn't win",
    "did not win",
    "better luck",
    "try again tomorrow",
    "come back tomorrow",
    "sorry",
    "no luck",
    "not today",
    "unfortunately",
    "no prize",
)
_INSTANT_WIN_WIN_KEYWORDS = (
    "恭喜",
    "你赢了",
    "您赢了",
    "你中奖了",
    "您中奖了",
    "已中奖",
    "中奖啦",
    "中奖了",
    "赢得了",
    "赢得奖品",
    "领奖",
    "领取奖品",
    "领取您的奖品",
    "领取你的奖品",
    "兑奖",
    "congratulations",
    "congrats",
    "you won",
    "you're a winner",
    "you are a winner",
    "claim your prize",
    "claim prize",
    "winner!",
)


def detect_instant_win_prize(summary: str, *, has_claim_cta: bool = False) -> tuple[bool, str]:
    """Determine whether an Instant Win result indicates an actual prize win (avoiding boilerplate false positives)."""
    raw = re.sub(r"\s+", " ", str(summary or "")).strip()
    if not raw and not has_claim_cta:
        return False, ""

    cleaned = raw
    for phrase in _INSTANT_WIN_BOILERPLATE:
        cleaned = re.sub(re.escape(phrase), " ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    low = cleaned.lower()

    if any(kw in low for kw in _INSTANT_WIN_LOSE_KEYWORDS):
        return False, ""

    if has_claim_cta or any(kw in low for kw in _INSTANT_WIN_WIN_KEYWORDS):
        detail = cleaned[:140] or raw[:140] or "检测到每日即时抽奖中奖提示，请立即前往领奖页面查看！"
        return True, detail
    return False, ""


def read_edge_browsing_streak_status(
    profile_dir: Path = EDGE_PROFILE_DIR,
    today_iso: str | None = None,
) -> dict[str, Any]:
    """Read Microsoft Edge native 'Browsing Streak on Edge' (DailyCheckIn_Edge) state from Preferences."""
    result: dict[str, Any] = {
        "enrolled": False,
        "found": False,
        "progress": 0,
        "daily_usage_minutes": 0,
        "daily_minutes_max": 30,
        "report_per_minutes": 5,
        "complete": False,
        "completed_today": False,
    }
    # Read Edge's native usage minute counter from Local State -> edge_rewards_usage_reporter
    local_state_path = profile_dir / "Local State"
    if local_state_path.is_file():
        try:
            ls_data = json.loads(local_state_path.read_text(encoding="utf-8"))
            if isinstance(ls_data, dict):
                reporter = ls_data.get("edge_rewards_usage_reporter")
                if isinstance(reporter, dict):
                    result["daily_usage_minutes"] = max(0, int(reporter.get("daily_usage_minutes", 0) or 0))
        except Exception:
            pass

    pref_path = profile_dir / "Default" / "Preferences"
    if not pref_path.is_file():
        return result
    try:
        data = json.loads(pref_path.read_text(encoding="utf-8"))
    except Exception:
        return result
    if not isinstance(data, dict):
        return result

    streak_cfg = data.get("edge_rewards_browsing_streak")
    if isinstance(streak_cfg, dict):
        result["enrolled"] = bool(streak_cfg.get("enrolled", False))

    edge_rewards = data.get("edge_rewards")
    if not isinstance(edge_rewards, dict):
        return result

    candidates: list[dict[str, Any]] = []
    for key in ("promotions", "hva_promotions"):
        items = edge_rewards.get(key)
        if isinstance(items, list):
            candidates.extend(p for p in items if isinstance(p, dict))

    target_iso = today_iso or date.today().isoformat()
    for promo in candidates:
        name = str(promo.get("name", "") or "").lower()
        attrs = promo.get("attributes") if isinstance(promo.get("attributes"), dict) else {}
        offer_id = str(attrs.get("offerid", "") or "").lower()
        if name != "edge_browsing_streak_flight" and offer_id != "dailycheckin_edge":
            continue
        result["found"] = True
        try:
            result["progress"] = int(attrs.get("progress", 0) or 0)
        except (TypeError, ValueError):
            result["progress"] = 0
        try:
            dmax = int(attrs.get("daily_minutes_max", 30) or 30)
            result["daily_minutes_max"] = dmax if dmax > 0 else 30
        except (TypeError, ValueError):
            result["daily_minutes_max"] = 30
        try:
            rpm = int(attrs.get("report_per_minutes", 5) or 5)
            result["report_per_minutes"] = rpm if rpm > 0 else 5
        except (TypeError, ValueError):
            result["report_per_minutes"] = 5

        is_complete = str(attrs.get("complete", "")).lower() == "true"
        result["complete"] = is_complete
        last_comp = str(attrs.get("lastcompletedate", "") or "").strip()
        if last_comp and not last_comp.startswith(("9999-", "0001-", "1970-")):
            try:
                dt = datetime.fromisoformat(last_comp.replace("Z", "+00:00"))
                comp_day = dt.astimezone().date().isoformat() if dt.tzinfo is not None else dt.date().isoformat()
                if comp_day == target_iso:
                    result["completed_today"] = True
            except ValueError:
                if last_comp.startswith(target_iso):
                    result["completed_today"] = True
        break

    return result


def build_edge_launch_args(
    bypass_proxy: bool = True,
    window_mode: str = "minimized",
    allow_edge_metrics: bool = False,
    proxy_server: str = "",
    window_slot: int = 0,
) -> list[str]:
    """Build Chromium/Edge flags for lock-screen stability, low disk cache, and non-intrusive window."""
    if window_mode == "small_corner":
        w, h = 480, 360
        _l, _t, right, bottom = _get_work_area()
        slot = max(0, int(window_slot)) % 5
        pos_x = max(0, right - w - 16 - slot * 46)
        pos_y = max(0, bottom - h - 16 - slot * 36)
        size_args = [f"--window-size={w},{h}", f"--window-position={pos_x},{pos_y}"]
    elif window_mode == "minimized":
        size_args = [
            "--window-size=1280,820",
            "--window-position=-32000,-32000",
            "--start-minimized",
            "--disable-notifications",
            "--disable-session-crashed-bubble",
            "--hide-crash-restore-bubble",
            "--noerrdialogs",
        ]
    else:
        size_args = ["--window-size=1280,820"]

    args = [
        # Prevent Chromium from freezing/throttling tabs when minimized or locked (Win+L)
        "--disable-background-timer-throttling",
        "--disable-backgrounding-occluded-windows",
        "--disable-renderer-backgrounding",
        "--disable-features=CalculateNativeWinOcclusion",
        # Keep dedicated profile compact (~3-5 MB)
        "--disk-cache-size=1048576",
        "--media-cache-size=1048576",
    ]
    if not allow_edge_metrics:
        args.extend([
            "--disable-metrics",
            "--disable-metrics-reporting",
            "--disable-extensions",
        ])
    args.extend([
        "--disable-component-update",
        "--no-first-run",
        "--no-default-browser-check",
        *size_args,
        "--lang=zh-CN",
    ])
    if window_mode == "minimized":
        args.append("--mute-audio")
    clean_proxy = str(proxy_server or "").strip()
    if clean_proxy:
        args.append(f"--proxy-server={clean_proxy}")
        args.append("--proxy-bypass-list=127.0.0.1;localhost")
    elif bypass_proxy:
        args.append("--no-proxy-server")
    return args


_EDGE_METRICS_KEEP_PATHS = {
    "BrowserMetrics",
    "BrowserMetrics-spare.pma",
    "Edge Signal Triggers",
    "Edge Sidebar",
    "Default/Extensions",
    "Default/ExtensionActivityEdge",
}


def prune_edge_profile_cache(profile_dir: Path, keep_metrics: bool = False) -> int:
    """Remove disposable Edge HTTP/GPU/metrics caches while preserving Cookies and login data."""
    if not profile_dir.is_dir():
        return 0
    removed_bytes = 0
    for rel in _DISPOSABLE_PROFILE_PATHS:
        if keep_metrics and rel in _EDGE_METRICS_KEEP_PATHS:
            continue
        target = profile_dir / rel
        if not target.exists():
            continue
        try:
            if target.is_file():
                removed_bytes += target.stat().st_size
                target.unlink(missing_ok=True)
            elif target.is_dir():
                for f in target.rglob("*"):
                    if f.is_file():
                        try:
                            removed_bytes += f.stat().st_size
                        except OSError:
                            pass
                shutil.rmtree(target, ignore_errors=True)
        except OSError:
            continue
    # Also prune third-party news/ad IndexedDB folders while keeping Microsoft/Bing login origins intact
    idb_dir = profile_dir / "Default" / "IndexedDB"
    if idb_dir.is_dir():
        _KEEP_IDB_TOKENS = ("bing.com", "microsoft.com", "live.com", "msn.com", "microsoftonline.com")
        for child in idb_dir.iterdir():
            name_low = child.name.lower()
            if any(tok in name_low for tok in _KEEP_IDB_TOKENS):
                continue
            try:
                if child.is_file():
                    removed_bytes += child.stat().st_size
                    child.unlink(missing_ok=True)
                elif child.is_dir():
                    for f in child.rglob("*"):
                        if f.is_file():
                            try:
                                removed_bytes += f.stat().st_size
                            except OSError:
                                pass
                    shutil.rmtree(child, ignore_errors=True)
            except OSError:
                continue
    return removed_bytes


def _find_free_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class EdgeBrowserSession:
    """Manages a visible, persistent local Edge browser via native CDP (zero external deps)."""

    def __init__(
        self,
        config: AppConfig,
        logger: logging.Logger,
        profile_dir: Path = EDGE_PROFILE_DIR,
        proxy_url: str = "",
        window_slot: int = 0,
    ) -> None:
        self.config = config
        self.logger = logger
        self.profile_dir = profile_dir
        self.proxy_url = str(proxy_url or "").strip()
        self.window_slot = max(0, int(window_slot))
        self._proc: subprocess.Popen[bytes] | None = None
        self._debug_port: int = 0
        self._proxy_relay: LocalProxyRelay | None = None
        self._page: CDPPageClient | None = None
        self._minimized_enforced: bool = False
        self._watchdog_stop = threading.Event()
        self._watchdog_thread: threading.Thread | None = None
        self.last_desktop_rewards_ok: bool = True
        self.last_instant_win_ok: bool = True
        self.last_instant_win_won: bool = False
        self.last_instant_win_prize_detail: str = ""
        self._logged_edge_30m_upgrade: bool = False

    def effective_window_mode(self, force_visible: bool = False) -> str:
        """Resolve effective Edge window mode (upgrades minimized -> small_corner when 30-min Edge streak is active)."""
        if force_visible:
            return "normal"
        if self.config.enable_edge_browse_30min and self.config.edge_window_mode == "minimized":
            return "small_corner"
        return self.config.edge_window_mode

    def _cdp_http_url(self, path: str) -> str:
        return f"http://127.0.0.1:{self._debug_port}{path}"

    def _list_page_targets(self) -> list[dict[str, Any]]:
        if not self._debug_port:
            return []
        try:
            resp = http_request("GET", self._cdp_http_url("/json/list"), timeout=3.0, bypass_proxy=True)
            if resp.status_code != 200:
                return []
            items = resp.json()
            if not isinstance(items, list):
                return []
            return [t for t in items if isinstance(t, dict) and t.get("type") == "page"]
        except Exception:
            return []

    def _open_new_tab(self, url: str = "about:blank", *, background: bool | None = None) -> CDPPageClient:
        use_bg = (self.effective_window_mode() == "minimized") if background is None else background
        if use_bg and self._page is not None and not self._page.is_closed:
            try:
                res = self._page.send(
                    "Target.createTarget",
                    {"url": url, "background": True},
                    timeout=8.0,
                )
                target_id = str(res.get("targetId", "") or "")
                if target_id:
                    ws_url = ""
                    for t in self._list_page_targets():
                        if t.get("id") == target_id:
                            ws_url = str(t.get("webSocketDebuggerUrl", ""))
                            break
                    if not ws_url and self._debug_port:
                        ws_url = f"ws://127.0.0.1:{self._debug_port}/devtools/page/{target_id}"
                    if ws_url:
                        tab = CDPPageClient(ws_url, target_id=target_id)
                        tab.enable_domains()
                        if self.effective_window_mode() == "minimized" and use_bg:
                            self._install_same_tab_guard(tab, register_on_new_doc=True)
                        return tab
            except Exception as exc:
                self.logger.debug("后台新建标签页失败，回退常规创建: %s", exc)

        encoded = urllib.parse.quote(url, safe=":/?&=%+-_.~")
        # Edge/Chromium >= 111 accepts PUT /json/new?url
        resp = http_request("PUT", self._cdp_http_url(f"/json/new?{encoded}"), timeout=8.0, bypass_proxy=True)
        if resp.status_code != 200:
            resp = http_request("GET", self._cdp_http_url(f"/json/new?{encoded}"), timeout=8.0, bypass_proxy=True)
        if resp.status_code != 200:
            raise CDPError(f"无法新建 Edge 标签页 (HTTP {resp.status_code})")
        info = resp.json()
        ws_url = str(info.get("webSocketDebuggerUrl", ""))
        target_id = str(info.get("id", ""))
        if not ws_url:
            raise CDPError("新建标签页未返回 webSocketDebuggerUrl")
        tab = CDPPageClient(ws_url, target_id=target_id)
        tab.enable_domains()
        if use_bg:
            self.apply_window_mode("minimized")
        return tab

    def _close_tab(self, tab: CDPPageClient) -> None:
        tid = tab.target_id
        tab.close()
        if not tid:
            return
        if self._page is not None and not self._page.is_closed:
            try:
                self._page.send("Target.closeTarget", {"targetId": tid}, timeout=3.0)
                return
            except Exception:
                pass
        if self._debug_port:
            try:
                http_request("GET", self._cdp_http_url(f"/json/close/{tid}"), timeout=3.0, bypass_proxy=True)
            except Exception:
                pass

    def is_page_open(self) -> bool:
        """Return True while the Edge process and at least one page target remain open."""
        if self._proc is None or self._proc.poll() is not None:
            return False
        return bool(self._list_page_targets())

    def start(self, force_visible: bool = False) -> CDPPageClient:
        """Launch local Microsoft Edge with dedicated profile and attach CDP."""
        ensure_directories()
        if self._page is not None and not self._page.is_closed and self.is_page_open():
            if force_visible:
                self.restore_window()
            return self._page

        edge_path = self.config.resolved_edge_path()
        if not edge_path:
            raise RuntimeError("未检测到本地 Microsoft Edge，请在配置页手动指定 msedge.exe 路径。")

        mode = self.effective_window_mode(force_visible=force_visible)
        allow_metrics = bool(self.config.enable_edge_browse_30min)
        if (
            allow_metrics
            and not force_visible
            and self.config.edge_window_mode == "minimized"
            and not self._logged_edge_30m_upgrade
        ):
            self._logged_edge_30m_upgrade = True
            self.logger.info(
                "已启用「每日 Edge 浏览 %d 分钟」，本次自动以右下角小窗 (small_corner) 并开启 Edge 统计运行，以确保微软正常累计时长。",
                self.config.edge_browse_target_minutes,
            )
        edge_proxy_server = ""
        if self.proxy_url:
            parsed_proxy = ensure_proxy_ready(self.proxy_url)
            if parsed_proxy is not None:
                if parsed_proxy.needs_local_relay:
                    if self._proxy_relay is not None:
                        self._proxy_relay.stop()
                    self._proxy_relay = LocalProxyRelay(parsed_proxy, self.logger)
                    edge_proxy_server = self._proxy_relay.start()
                else:
                    edge_proxy_server = parsed_proxy.edge_direct_arg

        _prepare_profile_preferences(self.profile_dir)
        self._debug_port = _find_free_local_port()
        cmd = [
            edge_path,
            f"--remote-debugging-port={self._debug_port}",
            f"--user-data-dir={self.profile_dir}",
            *build_edge_launch_args(
                bypass_proxy=self.config.bypass_proxy,
                window_mode=mode,
                allow_edge_metrics=allow_metrics,
                proxy_server=edge_proxy_server,
                window_slot=self.window_slot,
            ),
            "about:blank",
        ]
        proxy_desc = mask_proxy_url(self.proxy_url) if self.proxy_url else ("直连" if self.config.bypass_proxy else "系统代理")
        self.logger.info(
            "启动独立 Edge 窗口 (原生CDP 端口=%d, 模式=%s, Edge统计=%s, 网络=%s): %s",
            self._debug_port,
            mode,
            "开启" if allow_metrics else "关闭",
            proxy_desc,
            edge_path,
        )

        self._minimized_enforced = mode == "minimized"
        if self._minimized_enforced:
            self._start_minimized_watchdog()
        else:
            self._stop_minimized_watchdog()

        startupinfo = None
        if os.name == "nt":
            startupinfo = subprocess.STARTUPINFO()
            if mode == "minimized":
                # SW_SHOWMINNOACTIVE (7): start minimized without stealing focus
                startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                startupinfo.wShowWindow = 7
            elif mode == "small_corner":
                # SW_SHOWNOACTIVATE (4): show small corner window without stealing focus
                startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                startupinfo.wShowWindow = 4

        self._proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            startupinfo=startupinfo,
        )

        # Wait for Edge CDP endpoint to become ready
        deadline = time.monotonic() + 20.0
        target: dict[str, Any] | None = None
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                self._stop_minimized_watchdog()
                self._proc = None
                self._debug_port = 0
                if self._proxy_relay is not None:
                    try:
                        self._proxy_relay.stop()
                    except Exception:
                        pass
                    self._proxy_relay = None
                raise RuntimeError(
                    "专属 Edge 进程启动后立即退出（可能同一专属 Profile 已被另一个窗口占用）。"
                )
            pages = self._list_page_targets()
            if pages:
                target = pages[0]
                break
            time.sleep(0.25)

        if not target or not target.get("webSocketDebuggerUrl"):
            self.close()
            raise RuntimeError("连接专属 Edge CDP 调试端口超时。")

        self._page = CDPPageClient(
            ws_url=str(target["webSocketDebuggerUrl"]),
            target_id=str(target.get("id", "")),
        )
        self._page.enable_domains()
        if mode == "minimized":
            self._install_same_tab_guard(self._page, register_on_new_doc=True)
        self.apply_window_mode(mode)
        return self._page

    def _start_minimized_watchdog(self) -> None:
        if os.name != "nt":
            return
        if self._watchdog_thread is not None and self._watchdog_thread.is_alive():
            return
        self._watchdog_stop.clear()

        def _watch() -> None:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            enum_proc_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
            user32.EnumWindows.argtypes = [enum_proc_type, wintypes.LPARAM]
            user32.EnumWindows.restype = wintypes.BOOL
            user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
            user32.GetWindowThreadProcessId.restype = wintypes.DWORD
            user32.IsWindowVisible.argtypes = [wintypes.HWND]
            user32.IsWindowVisible.restype = wintypes.BOOL
            user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
            user32.GetWindowLongW.restype = wintypes.LONG
            user32.IsIconic.argtypes = [wintypes.HWND]
            user32.IsIconic.restype = wintypes.BOOL
            user32.ShowWindowAsync.argtypes = [wintypes.HWND, ctypes.c_int]
            user32.ShowWindowAsync.restype = wintypes.BOOL
            ws_caption = 0x00C00000

            @enum_proc_type
            def _enum_cb(hwnd: int, _lparam: int) -> bool:
                if not self._minimized_enforced or self._proc is None:
                    return True
                pid = wintypes.DWORD()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if pid.value != self._proc.pid:
                    return True
                if not user32.IsWindowVisible(hwnd):
                    return True
                style = user32.GetWindowLongW(hwnd, -16)  # GWL_STYLE
                if (style & ws_caption) != ws_caption:
                    return True
                if not user32.IsIconic(hwnd):
                    user32.ShowWindowAsync(hwnd, 7)  # SW_SHOWMINNOACTIVE
                return True

            while not self._watchdog_stop.is_set():
                if self._minimized_enforced and self._proc is not None and self._proc.poll() is None:
                    try:
                        user32.EnumWindows(_enum_cb, 0)
                    except Exception:
                        pass
                self._watchdog_stop.wait(0.20)

        self._watchdog_thread = threading.Thread(
            target=_watch, name="EdgeMinWatchdog", daemon=True
        )
        self._watchdog_thread.start()

    def _stop_minimized_watchdog(self) -> None:
        self._minimized_enforced = False
        self._watchdog_stop.set()
        if self._watchdog_thread is not None and self._watchdog_thread.is_alive():
            self._watchdog_thread.join(timeout=0.5)
        self._watchdog_thread = None

    def apply_window_mode(self, mode: str) -> None:
        """Apply minimized / small_corner / normal window bounds via CDP Browser domain."""
        if mode == "minimized":
            self._minimized_enforced = True
            self._start_minimized_watchdog()
        else:
            self._stop_minimized_watchdog()

        if self._page is None or self._page.is_closed:
            return
        try:
            if mode == "minimized":
                self._install_same_tab_guard(self._page, register_on_new_doc=False)
            else:
                try:
                    self._page.evaluate("window.__brAllowPopups = true;", timeout=2.0)
                except Exception:
                    pass
            win_info = self._page.send(
                "Browser.getWindowForTarget",
                {"targetId": self._page.target_id},
                timeout=5.0,
            )
            win_id = win_info.get("windowId")
            if win_id is None:
                return
            if mode == "minimized":
                self._page.send(
                    "Browser.setWindowBounds",
                    {"windowId": win_id, "bounds": {"windowState": "minimized"}},
                    timeout=5.0,
                )
            elif mode == "small_corner":
                w, h = 480, 360
                _l, _t, right, bottom = _get_work_area()
                slot = self.window_slot % 5
                self._page.send(
                    "Browser.setWindowBounds",
                    {
                        "windowId": win_id,
                        "bounds": {
                            "windowState": "normal",
                            "left": max(0, right - w - 16 - slot * 46),
                            "top": max(0, bottom - h - 16 - slot * 36),
                            "width": w,
                            "height": h,
                        },
                    },
                    timeout=5.0,
                )
            elif mode == "normal":
                left, top, right, bottom = _get_work_area()
                w = min(1280, max(640, right - left - 32))
                h = min(820, max(480, bottom - top - 32))
                target_left = left + max(0, (right - left - w) // 2)
                target_top = top + max(0, (bottom - top - h) // 2)
                # Two-step bounds restore: Chromium ignores left/top while transitioning from minimized
                self._page.send(
                    "Browser.setWindowBounds",
                    {"windowId": win_id, "bounds": {"windowState": "normal"}},
                    timeout=5.0,
                )
                time.sleep(0.05)
                self._page.send(
                    "Browser.setWindowBounds",
                    {
                        "windowId": win_id,
                        "bounds": {
                            "windowState": "normal",
                            "left": target_left,
                            "top": target_top,
                            "width": w,
                            "height": h,
                        },
                    },
                    timeout=5.0,
                )
        except Exception as exc:
            self.logger.debug("设置 Edge 窗口模式 (%s) 忽略非致命异常: %s", mode, exc)

    def restore_window(self) -> None:
        """Restore Edge to a normal visible window when user manual intervention is needed."""
        self.apply_window_mode("normal")

    def _ensure_minimized_if_needed(self) -> None:
        """Keep Edge minimized when configured, self-healing if Chromium ever restored it."""
        if self.effective_window_mode() != "minimized":
            return
        if self._page is None or self._page.is_closed:
            return
        try:
            win_info = self._page.send(
                "Browser.getWindowForTarget",
                {"targetId": self._page.target_id},
                timeout=3.0,
            )
            win_id = win_info.get("windowId")
            if win_id is None:
                return
            bounds = self._page.send("Browser.getWindowBounds", {"windowId": win_id}, timeout=3.0)
            state = str(bounds.get("bounds", {}).get("windowState", ""))
            if state != "minimized":
                self._page.send(
                    "Browser.setWindowBounds",
                    {"windowId": win_id, "bounds": {"windowState": "minimized"}},
                    timeout=3.0,
                )
        except Exception:
            pass

    @staticmethod
    def _install_same_tab_guard(
        page: CDPPageClient,
        *,
        register_on_new_doc: bool = False,
    ) -> None:
        """Prevent links, base/form tags, popups, dialogs, and custom schemes from leaving same-tab."""
        if register_on_new_doc:
            try:
                page.send(
                    "Page.addScriptToEvaluateOnNewDocument",
                    {"source": _MINIMIZED_SAME_TAB_GUARD_JS},
                    timeout=4.0,
                )
            except Exception:
                pass
        try:
            page.evaluate(_MINIMIZED_SAME_TAB_GUARD_JS, timeout=4.0)
        except Exception:
            pass

    @property
    def page(self) -> CDPPageClient:
        if self._page is None or self._page.is_closed:
            return self.start()
        return self._page

    def close(self) -> None:
        """Close Edge cleanly and prune disposable caches (keeping login cookies intact)."""
        self._stop_minimized_watchdog()
        if self._page is not None:
            try:
                self._page.send("Browser.close", timeout=3.0)
            except Exception:
                pass
            try:
                self._page.close()
            except Exception:
                pass
            self._page = None

        if self._proc is not None:
            try:
                self._proc.wait(timeout=4.0)
            except subprocess.TimeoutExpired:
                try:
                    self._proc.terminate()
                    self._proc.wait(timeout=3.0)
                except Exception:
                    try:
                        self._proc.kill()
                    except Exception:
                        pass
            self._proc = None

        self._debug_port = 0
        if self._proxy_relay is not None:
            try:
                self._proxy_relay.stop()
            except Exception:
                pass
            self._proxy_relay = None
        # Give OS a brief moment to release file handles, then prune pure cache/metrics folders
        time.sleep(0.3)
        freed = prune_edge_profile_cache(
            self.profile_dir,
            keep_metrics=bool(self.config.enable_edge_browse_30min),
        )
        if freed > 1024 * 1024:
            self.logger.info("已自动清理专属 Edge 临时缓存 %.1f MB（登录态已保留）。", freed / (1024 * 1024))

    def _sleep_checked(self, seconds: float, check_cancel: Callable[[], None] | None) -> None:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if check_cancel:
                check_cancel()
            time.sleep(min(0.25, max(0.05, end - time.monotonic())))

    def check_page_health(self, page: CDPPageClient) -> None:
        """Detect login redirects, account warning banners, or genuine CAPTCHA interstitials."""
        url_lower = page.get_url().lower()
        for host in _LOGIN_HOST_PATTERNS:
            if host in url_lower:
                raise LoginRequiredError()

        try:
            health = page.evaluate(
                """
                (() => {
                    const hasNormalBing = Boolean(
                        document.querySelector('#b_results')
                        || document.querySelector('#sb_form_q')
                        || document.querySelector('.promo_cont')
                        || (location.hostname.endsWith('rewards.bing.com') && document.querySelector('main, a[href*="/earn"]'))
                    );
                    const hasCaptchaWidget = Boolean(
                        document.querySelector('#b_captcha, iframe[src*="captcha"], iframe[src*="turnstile"], iframe[src*="hcaptcha"]')
                    );
                    const title = (document.title || '').toLowerCase();
                    const text = ((document.body && document.body.innerText) || '').slice(0, 2000).toLowerCase();
                    return { hasNormalBing, hasCaptchaWidget, title, text };
                })()
                """,
                timeout=5.0,
            )
        except Exception:
            health = None

        if not isinstance(health, dict):
            return

        if health.get("hasCaptchaWidget"):
            raise HumanVerificationRequiredError(
                "检测到页面嵌入人机验证组件，请在 Edge 窗口中手动处理后点击继续。"
            )

        combined = f"{health.get('title', '')}\n{health.get('text', '')}"
        for kw in _ACCOUNT_BANNER_KEYWORDS:
            if kw in combined:
                raise HumanVerificationRequiredError(
                    f"检测到微软账号/搜索限制提示（关键词: {kw}），已暂停保护账号，请在 Edge 中查看。"
                )

        # Only inspect generic CAPTCHA keywords when Bing did NOT render normal search UI
        # (prevents false positives when searching tech news mentioning 'captcha' or '人机验证')
        if not health.get("hasNormalBing"):
            for kw in _INTERSTITIAL_CHALLENGE_KEYWORDS:
                if kw in combined:
                    raise HumanVerificationRequiredError(
                        f"页面出现安全/人机验证提示（关键词: {kw}），请在 Edge 窗口中手动处理后点击继续。"
                    )

    def read_serp_balance(self) -> int | None:
        """Read live Rewards total points balance directly from cn.bing.com DOM (zero extra requests)."""
        if self._page is None or self._page.is_closed:
            return None
        try:
            raw = str(
                self._page.evaluate(
                    """
                    (() => {
                        for (const sel of ['.points-container', '#id_rc', '[aria-label*="Rewards"]']) {
                            const el = document.querySelector(sel);
                            if (el) {
                                const txt = (el.innerText || el.textContent || '').replace(/[,\\s]/g, '');
                                if (/^\\d{1,9}$/.test(txt)) return txt;
                            }
                        }
                        return '';
                    })()
                    """,
                    timeout=3.0,
                )
                or ""
            )
            if raw.isdigit():
                return int(raw)
        except Exception:
            pass
        return None

    def ensure_bing_logged_in(self) -> None:
        """Open cn.bing.com and verify Microsoft account login cookies/state."""
        page = self.page
        page.navigate(BING_CN_URL, wait_ready_timeout=25.0)
        time.sleep(1.5)
        self.check_page_health(page)

        cookies = page.get_cookies(["https://cn.bing.com", "https://www.bing.com"])
        has_u_cookie = any(c.get("name") == "_U" and c.get("value") for c in cookies)
        if not has_u_cookie:
            id_name = str(
                page.evaluate(
                    "(document.querySelector('#id_n') && document.querySelector('#id_n').innerText || '').trim()",
                    timeout=4.0,
                )
                or ""
            )
            if not id_name or id_name.lower() in ("登录", "sign in", "sign up", "注册"):
                raise LoginRequiredError(
                    "检测到专属 Edge 中尚未登录微软账号。请在已打开的 Edge 窗口右上角登录必应后，点击“继续执行”。"
                )

    def fetch_pc_points_progress(self) -> PcPointsProgress:
        """Fallback PC search progress reader via rewards.bing.com in Edge (used if OAuth not linked)."""
        tab = self._open_new_tab(REWARDS_DASHBOARD_URL)
        try:
            tab.wait_dom_ready(timeout=25.0)
            time.sleep(2.0)
            self.check_page_health(tab)

            # Fetch /api/getuserinfo from inside the authenticated page origin
            js_fetch = """
            (async () => {
                try {
                    const r = await fetch('/api/getuserinfo?type=1', {
                        headers: {'X-Requested-With': 'XMLHttpRequest'},
                        credentials: 'include'
                    });
                    if (!r.ok) return '';
                    return await r.text();
                } catch (e) { return ''; }
            })()
            """
            raw = str(tab.evaluate(js_fetch, await_promise=True, timeout=15.0) or "")
            if raw.lstrip().startswith("{"):
                progress = parse_pc_points_from_userinfo(
                    json.loads(raw), fallback_max=self.config.pc_fallback_max_points
                )
                if progress.verified_from_api:
                    return progress

            # Fallback: parse inline var dashboard = {...};
            html = str(tab.evaluate("document.documentElement.outerHTML", timeout=10.0) or "")
            match = re.search(r"var\s+dashboard\s*=\s*(\{.*?\});\s*\n", html, re.DOTALL)
            if match:
                return parse_pc_points_from_userinfo(
                    {"dashboard": json.loads(match.group(1))},
                    fallback_max=self.config.pc_fallback_max_points,
                )
        except (LoginRequiredError, HumanVerificationRequiredError):
            raise
        except Exception as exc:
            self.logger.debug("浏览器回退读取 PC 积分失败: %s", exc)
        finally:
            self._close_tab(tab)

        return PcPointsProgress(
            current_points=0,
            max_points=self.config.pc_fallback_max_points,
            verified_from_api=False,
        )

    def perform_human_search(
        self,
        query: str,
        click_result_probability: float = 0.35,
        check_cancel: Callable[[], None] | None = None,
    ) -> None:
        """Execute one humanized PC search on cn.bing.com purely via CDP DOM/Input events."""
        page = self.page
        if check_cancel:
            check_cancel()
        self._ensure_minimized_if_needed()

        if not is_bing_search_url(page.get_url()):
            page.navigate(BING_CN_URL, wait_ready_timeout=25.0)
            self._sleep_checked(random.uniform(1.0, 2.0), check_cancel)

        self.check_page_health(page)

        # Scroll back to top so #sb_form_q is always visible inside viewport (never y < 0!)
        try:
            page.evaluate("window.scrollTo({top: 0, behavior: 'instant'})", timeout=4.0)
            self._sleep_checked(0.15, check_cancel)
        except Exception:
            pass

        # Locate #sb_form_q bounding box; recover once via BING_CN_URL if missing
        box = self._wait_for_element_center(page, "#sb_form_q", timeout=12.0, check_cancel=check_cancel)
        if not box:
            self.logger.info("当前页面未检测到搜索框，重新导航至必应首页...")
            page.navigate(BING_CN_URL, wait_ready_timeout=25.0)
            self._sleep_checked(random.uniform(1.5, 2.5), check_cancel)
            self.check_page_health(page)
            box = self._wait_for_element_center(page, "#sb_form_q", timeout=15.0, check_cancel=check_cancel)
        if not box:
            raise RuntimeError(f"未在必应页面找到搜索框 #sb_form_q (当前URL: {page.get_url()})")

        page.mouse_click(box[0], box[1])
        page.evaluate(
            "(() => { const el = document.querySelector('#sb_form_q'); if (el) { el.focus(); el.select(); } })()",
            timeout=5.0,
        )
        self._sleep_checked(random.uniform(0.15, 0.35), check_cancel)
        page.press_key("Backspace", "Backspace", 8)
        # Guarantee input is truly empty (CDP Ctrl+A can be ignored on some IME/dropdown states)
        page.evaluate(
            """
            (() => {
                const el = document.querySelector('#sb_form_q');
                if (el && el.value) {
                    el.value = '';
                    el.dispatchEvent(new Event('input', {bubbles: true}));
                }
                if (el) el.focus();
            })()
            """,
            timeout=4.0,
        )
        self._sleep_checked(random.uniform(0.15, 0.35), check_cancel)

        # Simulate realistic Chinese Pinyin IME typing (1-2 chars per commit with natural pauses)
        idx = 0
        while idx < len(query):
            if check_cancel:
                check_cancel()
            step = 2 if (idx + 1 < len(query) and random.random() < 0.45) else 1
            chunk = query[idx : idx + step]
            idx += step
            page.insert_text(chunk)
            self._sleep_checked(random.uniform(0.08, 0.24), check_cancel)
            if random.random() < 0.15:
                self._sleep_checked(random.uniform(0.18, 0.45), check_cancel)

        self._sleep_checked(random.uniform(0.35, 0.85), check_cancel)
        prev_url = page.get_url()
        page.press_key("Enter", "Enter", 13)

        # Wait until navigation actually leaves prev_url (avoids matching stale #b_results!)
        navigated = self._wait_for_url_change(page, prev_url, timeout=6.0, check_cancel=check_cancel)
        if not navigated:
            # Fallback 1: click native Bing search submit button (#sb_form_go / label[for=sb_form_go])
            self.logger.debug("回车提交未触发页面跳转，尝试点击必应搜索按钮提交...")
            go_box = self._wait_for_element_center(
                page, "#sb_form_go, label[for='sb_form_go'], #search_icon", timeout=2.0, check_cancel=check_cancel
            )
            if go_box:
                page.mouse_click(go_box[0], go_box[1])
                navigated = self._wait_for_url_change(page, prev_url, timeout=6.0, check_cancel=check_cancel)
        if not navigated:
            # Fallback 2: native HTMLFormElement.requestSubmit() on #sb_form
            try:
                page.evaluate(
                    "(() => { const f = document.querySelector('#sb_form'); if (f) { f.requestSubmit ? f.requestSubmit() : f.submit(); } })()",
                    timeout=4.0,
                )
            except Exception:
                pass
            navigated = self._wait_for_url_change(page, prev_url, timeout=6.0, check_cancel=check_cancel)
        if not navigated:
            raise RuntimeError(f"提交搜索后页面未发生跳转 (关键词: {query})")

        page.wait_dom_ready(timeout=15.0)
        self._wait_for_element_center(page, "#b_results", timeout=15.0, check_cancel=check_cancel)
        self._sleep_checked(random.uniform(2.0, 4.0), check_cancel)
        self.check_page_health(page)

        # Smooth randomized scrolling with varying viewport mouse positions
        scroll_steps = random.randint(2, 5)
        for _ in range(scroll_steps):
            if check_cancel:
                check_cancel()
            rx = random.randint(240, 1020)
            ry = random.randint(180, 660)
            delta_y = random.randint(220, 520) * random.choice([1, 1, 1, -1])
            try:
                page.mouse_move(rx, ry, steps=random.randint(3, 6))
                page.mouse_wheel(rx, ry, delta_y)
            except Exception:
                page.evaluate(f"window.scrollBy(0, {delta_y})")
            self._sleep_checked(random.uniform(0.8, 2.2), check_cancel)

        # Occasionally click an organic SERP result natively (preserves Referer & Bing click telemetry)
        if click_result_probability > 0 and random.random() < click_result_probability:
            self._maybe_click_search_result(page, check_cancel)

    def _wait_for_url_change(
        self,
        page: CDPPageClient,
        prev_url: str,
        timeout: float,
        check_cancel: Callable[[], None] | None,
    ) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if check_cancel:
                check_cancel()
            cur_url = page.get_url()
            if cur_url and cur_url != prev_url:
                return True
            time.sleep(0.2)
        return False

    def _wait_for_element_center(
        self,
        page: CDPPageClient,
        selector: str,
        timeout: float,
        check_cancel: Callable[[], None] | None,
    ) -> tuple[float, float] | None:
        js = f"""
        (() => {{
            const nodes = Array.from(document.querySelectorAll({json.dumps(selector)}));
            for (const el of nodes) {{
                let r = el.getBoundingClientRect();
                if (r.width <= 0 || r.height <= 0) continue;
                if (r.top < 0 || r.bottom > window.innerHeight) {{
                    el.scrollIntoView({{block: 'center', behavior: 'instant'}});
                    r = el.getBoundingClientRect();
                }}
                if (r.width > 0 && r.height > 0) {{
                    return [r.left + r.width / 2, r.top + r.height / 2];
                }}
            }}
            return null;
        }})()
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if check_cancel:
                check_cancel()
            try:
                pos = page.evaluate(js, timeout=4.0)
                if isinstance(pos, list) and len(pos) == 2:
                    return float(pos[0]), float(pos[1])
            except Exception:
                pass
            time.sleep(0.25)
        return None

    def _dwell_after_click_and_guard(
        self,
        page: CDPPageClient,
        before_ids: set[Any],
        before_url: str,
        dwell_seconds: float,
        stay_same_tab: bool,
        check_cancel: Callable[[], None] | None,
        *,
        go_back: bool,
    ) -> None:
        """Monitor new targets/window state immediately after a click, then dwell naturally."""
        end = time.monotonic() + max(0.0, dwell_seconds)
        new_targets: list[dict[str, Any]] = []
        while time.monotonic() < end:
            if check_cancel:
                check_cancel()
            if stay_same_tab:
                self._ensure_minimized_if_needed()
                cur_targets = self._list_page_targets()
                stray = [t for t in cur_targets if t.get("id") not in before_ids]
                if stray:
                    self._dwell_and_close_tabs(stray, check_cancel)
                    before_ids.update(t.get("id") for t in stray)
            time.sleep(min(0.6, max(0.05, end - time.monotonic())))

        after_targets = self._list_page_targets()
        new_targets = [t for t in after_targets if t.get("id") not in before_ids]
        if new_targets:
            if stay_same_tab:
                self._ensure_minimized_if_needed()
            self._dwell_and_close_tabs(new_targets, check_cancel)
            return

        cur_url = page.get_url()
        if (cur_url and cur_url != before_url) or (stay_same_tab and not go_back):
            try:
                page.wait_dom_ready(timeout=10.0)
                page.mouse_wheel(
                    random.randint(260, 880),
                    random.randint(200, 560),
                    random.randint(200, 440),
                )
                self._sleep_checked(random.uniform(1.0, 2.2), check_cancel)
            except Exception:
                pass
            if go_back and cur_url != before_url:
                page.evaluate("window.history.back()", timeout=5.0)
                page.wait_dom_ready(timeout=12.0)
        if stay_same_tab:
            stray_end = [t for t in self._list_page_targets() if t.get("id") not in before_ids]
            if stray_end:
                self._ensure_minimized_if_needed()
                self._dwell_and_close_tabs(stray_end, check_cancel)

    def _maybe_click_search_result(
        self,
        page: CDPPageClient,
        check_cancel: Callable[[], None] | None,
    ) -> None:
        try:
            pick_idx = random.randint(0, 4)
            stay_same_tab = self.effective_window_mode() == "minimized"
            js_locate = f"""
            (() => {{
                const videoPatterns = [
                    'bilibili.com', 'douyin.com', 'v.qq.com', 'youku.com', 'iqiyi.com',
                    'ixigua.com', 'kuaishou.com', 'youtube.com', 'youtu.be', 'tv.cctv.com',
                    'mgtv.com', 'acfun.cn', 'haokan.baidu.com', '/videos', '/video/', 'video.',
                    '.pdf', '.zip', '.rar', '.7z', '.exe', '.msi', '.apk', '.dmg'
                ];
                const isSkippedUrl = (href) => {{
                    const low = (href || '').toLowerCase();
                    return videoPatterns.some(p => low.includes(p));
                }};
                const allLinks = Array.from(document.querySelectorAll('#b_results li.b_algo h2 a'))
                    .filter(a => a.href && a.href.startsWith('http'));
                const safeLinks = allLinks.filter(a => !isSkippedUrl(a.href));
                const links = safeLinks.length ? safeLinks : ({'[]' if stay_same_tab else 'allLinks'});
                if (!links.length) return null;
                const idx = Math.min({pick_idx}, links.length - 1);
                const el = links[idx];
                if ({'true' if stay_same_tab else 'false'}) {{
                    el.setAttribute('target', '_self');
                    el.removeAttribute('download');
                }}
                el.scrollIntoView({{block: 'center', behavior: 'instant'}});
                return idx + 1;
            }})()
            """
            js_verify_center = f"""
            (() => {{
                const videoPatterns = [
                    'bilibili.com', 'douyin.com', 'v.qq.com', 'youku.com', 'iqiyi.com',
                    'ixigua.com', 'kuaishou.com', 'youtube.com', 'youtu.be', 'tv.cctv.com',
                    'mgtv.com', 'acfun.cn', 'haokan.baidu.com', '/videos', '/video/', 'video.',
                    '.pdf', '.zip', '.rar', '.7z', '.exe', '.msi', '.apk', '.dmg'
                ];
                const isSkippedUrl = (href) => {{
                    const low = (href || '').toLowerCase();
                    return videoPatterns.some(p => low.includes(p));
                }};
                const allLinks = Array.from(document.querySelectorAll('#b_results li.b_algo h2 a'))
                    .filter(a => a.href && a.href.startsWith('http'));
                const safeLinks = allLinks.filter(a => !isSkippedUrl(a.href));
                const links = safeLinks.length ? safeLinks : ({'[]' if stay_same_tab else 'allLinks'});
                if (!links.length) return null;
                const idx = Math.min({pick_idx}, links.length - 1);
                const el = links[idx];
                const r = el.getBoundingClientRect();
                if (r.width <= 0 || r.height <= 0) return null;
                const cx = r.left + r.width / 2;
                const cy = r.top + r.height / 2;
                const hit = document.elementFromPoint(cx, cy);
                if (hit && el !== hit && !el.contains(hit)) {{
                    const hitAnchor = hit.closest ? hit.closest('a') : null;
                    if (!hitAnchor || hitAnchor.href !== el.href) return null;
                }}
                return [idx + 1, cx, cy];
            }})()
            """
            if stay_same_tab:
                self._install_same_tab_guard(page)
            if page.evaluate(js_locate, timeout=5.0) is None:
                return
            self._sleep_checked(0.2, check_cancel)
            found = page.evaluate(js_verify_center, timeout=5.0)
            if not (isinstance(found, list) and len(found) == 3):
                return
            shown_idx, cx, cy = int(found[0]), float(found[1]), float(found[2])
            before_ids = {t.get("id") for t in self._list_page_targets()}
            before_url = page.get_url()

            self.logger.info("拟人浏览：自然点击第 %d 条搜索结果", shown_idx)
            page.mouse_click(cx, cy)
            self._dwell_after_click_and_guard(
                page,
                before_ids,
                before_url,
                random.uniform(3.5, 6.5),
                stay_same_tab,
                check_cancel,
                go_back=True,
            )
        except TaskCancelledError:
            raise
        except Exception as exc:
            self.logger.debug("点击搜索结果时忽略非致命异常: %s", exc)

    def _dwell_and_close_tabs(
        self,
        targets: list[dict[str, Any]],
        check_cancel: Callable[[], None] | None,
    ) -> None:
        for nt in targets:
            ws = nt.get("webSocketDebuggerUrl")
            tid = str(nt.get("id", ""))
            nt_url = str(nt.get("url", "")).lower()
            if nt_url.startswith(("edge://", "chrome://", "about:blank")):
                if tid:
                    if self._page is not None and not self._page.is_closed:
                        try:
                            self._page.send("Target.closeTarget", {"targetId": tid}, timeout=3.0)
                            continue
                        except Exception:
                            pass
                    try:
                        http_request("GET", self._cdp_http_url(f"/json/close/{tid}"), timeout=3.0, bypass_proxy=True)
                    except Exception:
                        pass
                continue
            nt_tab: CDPPageClient | None = None
            try:
                if ws:
                    nt_tab = CDPPageClient(str(ws), target_id=tid)
                    nt_tab.wait_dom_ready(timeout=10.0)
                    rx = random.randint(260, 880)
                    ry = random.randint(200, 560)
                    nt_tab.mouse_wheel(rx, ry, random.randint(200, 440))
                    self._sleep_checked(random.uniform(1.2, 2.4), check_cancel)
            except TaskCancelledError:
                raise
            except Exception:
                pass
            finally:
                if nt_tab is not None:
                    self._close_tab(nt_tab)
                elif tid:
                    try:
                        http_request("GET", self._cdp_http_url(f"/json/close/{tid}"), timeout=3.0, bypass_proxy=True)
                    except Exception:
                        pass

    def complete_daily_set_cards(
        self,
        cards: list[DailySetCard],
        check_cancel: Callable[[], None] | None = None,
        more_activity_cards: list[DailySetCard] | None = None,
    ) -> int:
        """Complete uncompleted Daily Set and More Activities cards via cn.bing.com Rewards flyout."""
        tasks: list[tuple[str, DailySetCard]] = [
            ("daily_set", c) for c in cards if not c.complete
        ]
        if more_activity_cards:
            tasks.extend(("more_activities", c) for c in more_activity_cards if not c.complete)
        if not tasks:
            return 0

        page = self.page
        if check_cancel:
            check_cancel()
        self._ensure_minimized_if_needed()

        ds_n = sum(1 for sec, _ in tasks if sec == "daily_set")
        ma_n = sum(1 for sec, _ in tasks if sec == "more_activities")
        self.logger.info(
            "打开必应积分面板执行卡片任务（每日任务 %d 项，更多活动 %d 项）...",
            ds_n,
            ma_n,
        )
        attempted = 0
        try:
            page.navigate(REWARDS_FLYOUT_URL, wait_ready_timeout=25.0)
            self._sleep_checked(random.uniform(2.5, 4.0), check_cancel)
            self.check_page_health(page)

            for idx, (section, card) in enumerate(tasks, start=1):
                if check_cancel:
                    check_cancel()
                label_cn = "每日任务卡片" if section == "daily_set" else "更多活动卡片"
                self.logger.info(
                    "执行%s %d/%d：%s (%s)",
                    label_cn,
                    idx,
                    len(tasks),
                    card.title,
                    card.offer_id,
                )
                before_ids = {t.get("id") for t in self._list_page_targets()}
                clicked = self._click_flyout_card(
                    page, card, section=section, before_target_ids=before_ids, check_cancel=check_cancel
                )

                if not clicked and card.destination:
                    self.logger.info("积分面板未定位到该卡片，改为直接访问任务目标页...")
                    tab = self._open_new_tab(card.destination)
                    try:
                        tab.wait_dom_ready(timeout=20.0)
                        self._sleep_checked(random.uniform(4.0, 6.5), check_cancel)
                        try:
                            tab.mouse_wheel(
                                random.randint(260, 880),
                                random.randint(200, 560),
                                random.randint(220, 480),
                            )
                            self._sleep_checked(random.uniform(1.2, 2.5), check_cancel)
                        except Exception:
                            pass
                        clicked = True
                    except TaskCancelledError:
                        raise
                    except Exception as exc:
                        self.logger.warning("访问任务卡片目标页失败: %s", exc)
                    finally:
                        self._close_tab(tab)

                if clicked:
                    attempted += 1
                self._sleep_checked(random.uniform(2.0, 4.0), check_cancel)
                # Refresh flyout lightly between cards if more remain so completion badges update
                if idx < len(tasks):
                    try:
                        page.navigate(REWARDS_FLYOUT_URL, wait_ready_timeout=20.0)
                        self._sleep_checked(random.uniform(1.5, 2.5), check_cancel)
                    except Exception:
                        pass
        finally:
            # Always return main tab to cn.bing.com so subsequent PC Search starts cleanly
            try:
                if not page.is_closed:
                    page.navigate(BING_CN_URL, wait_ready_timeout=20.0)
            except Exception:
                pass

        return attempted

    def _click_flyout_card(
        self,
        page: CDPPageClient,
        card: DailySetCard,
        section: str,
        before_target_ids: set[Any],
        check_cancel: Callable[[], None] | None,
    ) -> bool:
        dest_prefix = (card.destination or "").split("&")[0][:90]
        js_locator_body = f"""
            const offerId = {json.dumps(card.offer_id)};
            const title = {json.dumps(card.title)};
            const destPrefix = {json.dumps(dest_prefix)};
            const section = {json.dumps(section)};

            const isUncompleted = (div) => {{
                const aria = (div.getAttribute('aria-label') || '').toLowerCase();
                if (aria.includes('is completed')) return false;
                const pc = div.querySelector('.pc');
                if (pc && pc.classList.contains('complete')) return false;
                if (aria.includes('not completed')) return true;
                return Boolean(pc && !pc.classList.contains('complete'));
            }};

            const hasPositivePoints = (div) => {{
                const pt = div.querySelector('.point_cont');
                if (!pt) return false;
                const digits = (pt.innerText || pt.textContent || '').replace(/[^\\d]/g, '');
                return Boolean(digits && Number(digits) > 0);
            }};

            let promos = [];
            if (section === 'daily_set') {{
                const container = document.querySelector('.flyout_control_threeOffers');
                promos = Array.from((container || document).querySelectorAll('.promo_cont'));
            }} else {{
                promos = Array.from(document.querySelectorAll('.promo_cont')).filter(
                    d => !d.closest('.flyout_control_threeOffers') && hasPositivePoints(d)
                );
            }}

            const uncompPromos = promos.filter(isUncompleted);
            const pool = uncompPromos.length ? uncompPromos : promos;

            // Priority 1: match offerId in link href
            let targetLink = pool
                .map(d => d.querySelector('a[href]'))
                .find(a => a && offerId && (a.href || '').includes(offerId));

            // Priority 2: match title in card text (localized Chinese title matches directly for More Activities!)
            if (!targetLink && title) {{
                const matchedDiv = pool.find(d => (d.innerText || '').includes(title));
                if (matchedDiv) targetLink = matchedDiv.querySelector('a[href]');
            }}

            // Priority 3: match destination URL prefix
            if (!targetLink && destPrefix) {{
                const matchedDiv = pool.find(d => {{
                    const a = d.querySelector('a[href]');
                    return a && (a.href || '').startsWith(destPrefix);
                }});
                if (matchedDiv) targetLink = matchedDiv.querySelector('a[href]');
            }}

            // Priority 4: first uncompleted card in the target section
            if (!targetLink && uncompPromos.length) {{
                targetLink = uncompPromos[0].querySelector('a[href]');
            }}

            // Legacy rewards.bing.com fallback (avoid CSS selector injection on special chars)
            if (!targetLink && offerId) {{
                for (const a of document.querySelectorAll('a[href], a[data-bi-id]')) {{
                    const bi = a.getAttribute('data-bi-id') || '';
                    const href = a.href || '';
                    if (bi.includes(offerId) || href.includes(offerId)) {{
                        targetLink = a;
                        break;
                    }}
                }}
                if (!targetLink) {{
                    for (const el of document.querySelectorAll('[data-bi-id]')) {{
                        if ((el.getAttribute('data-bi-id') || '').includes(offerId)) {{
                            const innerA = el.querySelector('a[href]');
                            if (innerA) {{
                                targetLink = innerA;
                                break;
                            }}
                        }}
                    }}
                }}
            }}
        """
        stay_same_tab = self.effective_window_mode() == "minimized"
        js_find_and_scroll = f"""
        (() => {{
            {js_locator_body}
            if (!targetLink) return null;
            if ({'true' if stay_same_tab else 'false'}) {{
                targetLink.setAttribute('target', '_self');
            }}
            targetLink.scrollIntoView({{block: 'center', behavior: 'instant'}});
            return (targetLink.innerText || '').trim().slice(0, 60);
        }})()
        """
        js_get_center = f"""
        (() => {{
            {js_locator_body}
            if (!targetLink) return null;
            const r = targetLink.getBoundingClientRect();
            if (r.width <= 0 || r.height <= 0) return null;
            return [r.left + r.width / 2, r.top + r.height / 2];
        }})()
        """
        before_url = page.get_url()
        try:
            if stay_same_tab:
                self._install_same_tab_guard(page)
            label = page.evaluate(js_find_and_scroll, timeout=5.0)
            if label is None:
                return False
            self._sleep_checked(0.3, check_cancel)
            pos = page.evaluate(js_get_center, timeout=5.0)
            if not (isinstance(pos, list) and len(pos) == 2):
                return False
            page.mouse_click(float(pos[0]), float(pos[1]))
        except TaskCancelledError:
            raise
        except Exception as exc:
            self.logger.debug("点击积分面板卡片失败 (%s): %s", card.offer_id, exc)
            return False

        self._dwell_after_click_and_guard(
            page,
            before_target_ids,
            before_url,
            random.uniform(4.0, 6.5),
            stay_same_tab,
            check_cancel,
            go_back=False,
        )
        return True

    def _apply_desktop_app_headers(self, target_page: CDPPageClient, orig_ua: str) -> None:
        if orig_ua and DESKTOP_APP_UA_SUFFIX not in orig_ua:
            try:
                target_page.send(
                    "Emulation.setUserAgentOverride",
                    {"userAgent": f"{orig_ua} {DESKTOP_APP_UA_SUFFIX}"},
                    timeout=5.0,
                )
            except Exception as exc:
                self.logger.debug("设置桌面端 Rewards User-Agent 失败: %s", exc)
        try:
            target_page.send(
                "Network.setExtraHTTPHeaders",
                {"headers": {"X-Rewards-Source": DESKTOP_APP_SOURCE_HEADER}},
                timeout=5.0,
            )
        except Exception as exc:
            self.logger.debug("设置 X-Rewards-Source 请求头失败: %s", exc)

    def _wait_for_desktop_earn_ready(
        self,
        page: CDPPageClient,
        timeout: float = 10.0,
        check_cancel: Callable[[], None] | None = None,
    ) -> bool:
        """Poll until /earn React SPA renders offer cards or main content."""
        js_ready = """
        (() => {
            const hasCards = Boolean(
                document.querySelector('a[href*="/earn/quest/"], [role="link"][href], main a[href]')
            );
            const bodyLen = ((document.body && document.body.innerText) || '').trim().length;
            return hasCards || bodyLen > 120;
        })()
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if check_cancel:
                check_cancel()
            try:
                if page.evaluate(js_ready, timeout=4.0):
                    return True
            except Exception:
                pass
            time.sleep(0.35)
        return False

    def complete_desktop_rewards_tasks(
        self,
        check_cancel: Callable[[], None] | None = None,
    ) -> int:
        """Complete Microsoft Rewards Desktop App weekly quests and /earn daily cards."""
        page = self.page
        if check_cancel:
            check_cancel()
        self._ensure_minimized_if_needed()
        self.last_desktop_rewards_ok = False

        orig_ua = ""
        try:
            orig_ua = str(page.evaluate("navigator.userAgent", timeout=5.0) or "")
        except Exception:
            orig_ua = ""

        attempted = 0
        try:
            self._apply_desktop_app_headers(page, orig_ua)

            page.navigate(REWARDS_EARN_URL, wait_ready_timeout=25.0)
            hydrated = self._wait_for_desktop_earn_ready(page, timeout=10.0, check_cancel=check_cancel)
            self._sleep_checked(random.uniform(1.2, 2.2), check_cancel)
            self.check_page_health(page)

            if not hydrated:
                self.logger.warning("电脑端 Rewards /earn 页面未在预期时间内完成渲染，暂不标记已完成。")
                return 0

            quests, earn_cards, discover_ok = self._discover_desktop_earn_items(page)
            if not discover_ok:
                self.logger.warning("扫描电脑端 Rewards 任务列表异常，暂不标记已完成。")
                return 0

            if quests:
                self.logger.info("检测到 %d 个未完成的电脑端 Rewards 系列任务，开始逐项检查...", len(quests))
            for q in quests:
                if check_cancel:
                    check_cancel()
                attempted += self._complete_desktop_quest_page(page, q, check_cancel, orig_ua=orig_ua)

            if quests:
                # Re-discover earn cards after quests so completed items or refreshed tokens stay accurate
                page.navigate(REWARDS_EARN_URL, wait_ready_timeout=25.0)
                self._wait_for_desktop_earn_ready(page, timeout=10.0, check_cancel=check_cancel)
                self._sleep_checked(random.uniform(1.2, 2.0), check_cancel)
                _, fresh_cards, fresh_ok = self._discover_desktop_earn_items(page)
                if fresh_ok:
                    earn_cards = fresh_cards

            if earn_cards:
                self.logger.info("检测到 %d 项桌面端积分赚取页未完成活动卡片，开始执行...", len(earn_cards))
                attempted += self._complete_desktop_earn_cards(page, earn_cards, check_cancel, orig_ua=orig_ua)

            self.last_desktop_rewards_ok = True
        finally:
            try:
                if not page.is_closed:
                    if orig_ua:
                        try:
                            page.send("Emulation.setUserAgentOverride", {"userAgent": orig_ua}, timeout=4.0)
                        except Exception:
                            pass
                    try:
                        page.send("Network.setExtraHTTPHeaders", {"headers": {}}, timeout=4.0)
                    except Exception:
                        pass
                    page.navigate(BING_CN_URL, wait_ready_timeout=20.0)
            except Exception:
                pass
        return attempted

    @staticmethod
    def _discover_desktop_earn_items(
        page: CDPPageClient,
    ) -> tuple[list[dict[str, str]], list[dict[str, str]], bool]:
        js = r"""
        (() => {
            const quests = [];
            const seenQuests = new Set();
            for (const a of document.querySelectorAll('a[href*="/earn/quest/"]')) {
                const href = a.href || '';
                if (!href || seenQuests.has(href)) continue;
                seenQuests.add(href);
                const text = (a.innerText || '').replace(/\s+/g, ' ').trim();
                const m = text.match(/(\d+)\s*\/\s*(\d+)/);
                if (m && Number(m[2]) > 0 && Number(m[1]) >= Number(m[2])) {
                    continue;
                }
                quests.push({href, title: text.slice(0, 80)});
            }

            const earnCards = [];
            const seenCards = new Set();
            const isBadHref = (low) => {
                if (!low) return true;
                return [
                    '/apps/wallpaper', 'rwgbopen=1', 'account/general',
                    '/earn/quest/', 'referandearn', '/redeem', 'microsoftstore',
                    'xbox.com', 'go.microsoft.com'
                ].some(p => low.includes(p));
            };
            const hasPointBadge = (el, text) => {
                // Avoid class-name substring match on "point" because Tailwind "cursor-pointer" false-matches
                if (el.querySelector('[class*="coin" i], [aria-label*="积分"], [aria-label*="分"], [aria-label*="point" i]')) {
                    return true;
                }
                if (/(?:\+\s*\d{1,3}|\d{1,3}\s*分|\d{1,3}\s*pts?)(?:\s|$)/i.test(text)) {
                    return true;
                }
                const lines = (el.innerText || '').split(/\r?\n/).map(s => s.trim()).filter(Boolean);
                return lines.some(ln => /^\+?\d{1,3}(?:\s*分)?$/.test(ln));
            };
            for (const a of document.querySelectorAll('a[href], [role="link"][href]')) {
                const href = a.getAttribute('href') || a.href || '';
                const absHref = a.href || href;
                const low = (absHref || '').toLowerCase();
                if (!low.startsWith('https://www.bing.com/') && !low.startsWith('https://cn.bing.com/')) {
                    continue;
                }
                if (isBadHref(low)) continue;
                if (a.getAttribute('aria-disabled') === 'true' || a.getAttribute('data-disabled') === 'true') {
                    continue;
                }
                const text = (a.innerText || '').replace(/\s+/g, ' ').trim();
                if (!text || text.includes('已完成')) continue;
                if (a.querySelector('[class*="Success"]')) continue;
                if (!hasPointBadge(a, text)) continue;
                const key = text.slice(0, 40) + '|' + absHref.slice(0, 120);
                if (seenCards.has(key)) continue;
                seenCards.add(key);
                earnCards.push({href: absHref, title: text.slice(0, 80)});
            }
            return {quests, earnCards};
        })()
        """
        try:
            res = page.evaluate(js, timeout=8.0)
            if isinstance(res, dict):
                return list(res.get("quests") or []), list(res.get("earnCards") or []), True
        except Exception:
            pass
        return [], [], False

    def _complete_desktop_quest_page(
        self,
        page: CDPPageClient,
        quest: dict[str, str],
        check_cancel: Callable[[], None] | None,
        *,
        orig_ua: str = "",
    ) -> int:
        qurl = quest.get("href", "")
        if not qurl:
            return 0
        self.logger.info("打开电脑端系列任务页：%s", quest.get("title", qurl))
        page.navigate(qurl, wait_ready_timeout=25.0)
        self._wait_for_desktop_earn_ready(page, timeout=8.0, check_cancel=check_cancel)
        self._sleep_checked(random.uniform(1.2, 2.2), check_cancel)

        js_list_actions = r"""
        (() => {
            const out = [];
            const seen = new Set();
            for (const h of document.querySelectorAll('h3')) {
                const title = (h.innerText || '').trim();
                const row = h.closest('div.flex.flex-row') || h.parentElement?.parentElement;
                if (!row) continue;
                if (row.querySelector('[class*="Success"]')) continue;
                const rowText = (row.innerText || '').replace(/\s+/g, ' ').trim();
                if (!rowText || rowText.includes('已完成')) continue;
                if (rowText.includes('奖励应用专属') || rowText.includes('奖励应用专享')) continue;
                const ctrl = row.querySelector('[role="link"][href], a[href], button');
                if (!ctrl) continue;
                if (
                    ctrl.disabled
                    || ctrl.getAttribute('aria-disabled') === 'true'
                    || ctrl.getAttribute('data-disabled') === 'true'
                ) {
                    continue;
                }
                const href = ctrl.getAttribute('href') || ctrl.href || '';
                // Note: Microsoft appends &rnoreward=1 to quest links so clicking them does NOT double-award
                // +3 PC search points on top of the +10 quest reward; do NOT filter out rnoreward=1 here!
                const ctext = (ctrl.innerText || '').trim();
                if (!(/\d+/.test(ctext) || href.includes('bing.com/'))) continue;
                const key = title + '|' + href;
                if (seen.has(key)) continue;
                seen.add(key);
                out.push({title, href, ctext});
            }
            return out;
        })()
        """
        try:
            actions = page.evaluate(js_list_actions, timeout=8.0) or []
        except Exception:
            actions = []
        if not isinstance(actions, list) or not actions:
            return 0

        attempted = 0
        stay_same_tab = self.effective_window_mode() == "minimized"
        for item in actions:
            if check_cancel:
                check_cancel()
            title = str(item.get("title", "") or "")
            href = str(item.get("href", "") or "")
            if not title:
                continue
            self.logger.info("执行电脑端系列任务子项：%s", title)
            js_locate = f"""
            (() => {{
                const targetTitle = {json.dumps(title)};
                for (const h of document.querySelectorAll('h3')) {{
                    if ((h.innerText || '').trim() !== targetTitle) continue;
                    const row = h.closest('div.flex.flex-row') || h.parentElement?.parentElement;
                    const ctrl = row && row.querySelector('[role="link"][href], a[href], button');
                    if (!ctrl) continue;
                    if (ctrl.getAttribute('aria-disabled') === 'true' || ctrl.getAttribute('data-disabled') === 'true') {{
                        return null;
                    }}
                    if ({'true' if stay_same_tab else 'false'}) {{
                        ctrl.setAttribute('target', '_self');
                    }}
                    ctrl.scrollIntoView({{block: 'center', behavior: 'instant'}});
                    return true;
                }}
                return null;
            }})()
            """
            js_center = f"""
            (() => {{
                const targetTitle = {json.dumps(title)};
                for (const h of document.querySelectorAll('h3')) {{
                    if ((h.innerText || '').trim() !== targetTitle) continue;
                    const row = h.closest('div.flex.flex-row') || h.parentElement?.parentElement;
                    const ctrl = row && row.querySelector('[role="link"][href], a[href], button');
                    if (!ctrl) continue;
                    const r = ctrl.getBoundingClientRect();
                    if (r.width <= 0 || r.height <= 0) continue;
                    return [r.left + r.width / 2, r.top + r.height / 2];
                }}
                return null;
            }})()
            """
            if self._click_located_control_and_dwell(
                page,
                js_locate,
                js_center,
                fallback_url=href,
                stay_same_tab=stay_same_tab,
                check_cancel=check_cancel,
                orig_ua=orig_ua,
            ):
                attempted += 1
            if not page.get_url().startswith(qurl):
                try:
                    page.navigate(qurl, wait_ready_timeout=25.0)
                    self._wait_for_desktop_earn_ready(page, timeout=8.0, check_cancel=check_cancel)
                    self._sleep_checked(random.uniform(1.2, 2.0), check_cancel)
                except Exception:
                    break
        return attempted

    def _complete_desktop_earn_cards(
        self,
        page: CDPPageClient,
        cards: list[dict[str, str]],
        check_cancel: Callable[[], None] | None,
        *,
        orig_ua: str = "",
    ) -> int:
        attempted = 0
        stay_same_tab = self.effective_window_mode() == "minimized"
        for idx, card in enumerate(cards, start=1):
            if check_cancel:
                check_cancel()
            title = str(card.get("title", "") or "")
            href = str(card.get("href", "") or "")
            self.logger.info("执行桌面端积分卡片 %d/%d：%s", idx, len(cards), title or href[:60])
            js_locate = f"""
            (() => {{
                const targetHref = {json.dumps(href)};
                for (const a of document.querySelectorAll('a[href], [role="link"][href]')) {{
                    const h = a.href || a.getAttribute('href') || '';
                    if (h !== targetHref) continue;
                    if ({'true' if stay_same_tab else 'false'}) {{
                        a.setAttribute('target', '_self');
                    }}
                    a.scrollIntoView({{block: 'center', behavior: 'instant'}});
                    return true;
                }}
                return null;
            }})()
            """
            js_center = f"""
            (() => {{
                const targetHref = {json.dumps(href)};
                for (const a of document.querySelectorAll('a[href], [role="link"][href]')) {{
                    const h = a.href || a.getAttribute('href') || '';
                    if (h !== targetHref) continue;
                    const r = a.getBoundingClientRect();
                    if (r.width <= 0 || r.height <= 0) continue;
                    return [r.left + r.width / 2, r.top + r.height / 2];
                }}
                return null;
            }})()
            """
            if self._click_located_control_and_dwell(
                page,
                js_locate,
                js_center,
                fallback_url=href,
                stay_same_tab=stay_same_tab,
                check_cancel=check_cancel,
                orig_ua=orig_ua,
            ):
                attempted += 1
            if idx < len(cards):
                try:
                    page.navigate(REWARDS_EARN_URL, wait_ready_timeout=25.0)
                    self._wait_for_desktop_earn_ready(page, timeout=8.0, check_cancel=check_cancel)
                    self._sleep_checked(random.uniform(1.2, 2.0), check_cancel)
                except Exception:
                    break
        return attempted

    def _click_located_control_and_dwell(
        self,
        page: CDPPageClient,
        js_locate: str,
        js_center: str,
        *,
        fallback_url: str,
        stay_same_tab: bool,
        check_cancel: Callable[[], None] | None,
        orig_ua: str = "",
    ) -> bool:
        before_ids = {t.get("id") for t in self._list_page_targets()}
        before_url = page.get_url()
        clicked = False
        try:
            if stay_same_tab:
                self._install_same_tab_guard(page)
            if page.evaluate(js_locate, timeout=5.0) is not None:
                self._sleep_checked(0.25, check_cancel)
                pos = page.evaluate(js_center, timeout=5.0)
                if isinstance(pos, list) and len(pos) == 2:
                    page.mouse_click(float(pos[0]), float(pos[1]))
                    clicked = True
        except TaskCancelledError:
            raise
        except Exception as exc:
            self.logger.debug("点击桌面端 Rewards 卡片异常，尝试备用访问: %s", exc)

        if clicked:
            self._dwell_after_click_and_guard(
                page,
                before_ids,
                before_url,
                random.uniform(4.0, 6.0),
                stay_same_tab,
                check_cancel,
                go_back=False,
            )
            return True

        if fallback_url and "rnoreward=1" not in fallback_url.lower():
            tab = self._open_new_tab("about:blank")
            try:
                self._apply_desktop_app_headers(tab, orig_ua)
                tab.navigate(fallback_url, wait_ready_timeout=20.0)
                self._sleep_checked(random.uniform(4.0, 6.0), check_cancel)
                return True
            except TaskCancelledError:
                raise
            except Exception:
                return False
            finally:
                self._close_tab(tab)
        return False

    def nudge_active_browsing(
        self,
        check_cancel: Callable[[], None] | None = None,
    ) -> bool:
        """Perform gentle mouse move + scroll on active tab so Edge's usage timer stays active."""
        if self._page is None or self._page.is_closed:
            return False
        if check_cancel:
            check_cancel()
        try:
            rx = random.randint(120, 420)
            ry = random.randint(100, 300)
            delta_y = random.randint(120, 320) * random.choice([1, 1, -1])
            self._page.mouse_move(rx, ry, steps=3)
            self._page.mouse_wheel(rx, ry, delta_y)
            return True
        except TaskCancelledError:
            raise
        except Exception:
            return False

    def browse_edge_keepalive_step(
        self,
        page_index: int = 0,
        check_cancel: Callable[[], None] | None = None,
    ) -> None:
        """Visit a lightweight Bing/MSN/Rewards page and scroll gently during Edge 30-min top-up."""
        page = self.page
        if check_cancel:
            check_cancel()
        target_url = EDGE_BROWSE_URLS[page_index % len(EDGE_BROWSE_URLS)]
        try:
            page.navigate(target_url, wait_ready_timeout=25.0)
            self._sleep_checked(random.uniform(2.0, 3.5), check_cancel)
            self.check_page_health(page)
            for _ in range(random.randint(1, 3)):
                if check_cancel:
                    check_cancel()
                self.nudge_active_browsing(check_cancel=check_cancel)
                self._sleep_checked(random.uniform(1.0, 2.2), check_cancel)
        except (TaskCancelledError, LoginRequiredError, HumanVerificationRequiredError):
            raise
        except Exception as exc:
            self.logger.debug("Edge 活跃浏览轮换页面忽略非致命异常 (%s): %s", target_url, exc)

    def _wait_for_instant_win_ready(
        self,
        page: CDPPageClient,
        timeout: float = 15.0,
        check_cancel: Callable[[], None] | None = None,
    ) -> bool:
        """Wait until section#instantwin hydrates on rewards.bing.com/sweeps/*/bonus."""
        js_ready = """
        (() => {
            const sec = document.querySelector('section#instantwin');
            if (!sec) return false;
            if (sec.querySelector('.animate-pulse')) return false;
            const hasInteractive = Boolean(sec.querySelector('button, a[href], [role="button"], [role="link"]'));
            const txt = (sec.innerText || '').trim();
            return hasInteractive || txt.length > 20;
        })()
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if check_cancel:
                check_cancel()
            try:
                if page.evaluate(js_ready, timeout=4.0):
                    return True
            except Exception:
                pass
            time.sleep(0.35)
        return False

    def complete_instant_win(
        self,
        check_cancel: Callable[[], None] | None = None,
        max_plays: int = 5,
    ) -> tuple[bool, int, str]:
        """Play available FREE daily Instant Win chances on rewards.bing.com/sweeps/*/bonus.

        Strictly clicks ONLY free play buttons inside section#instantwin (heroState === 'playAvailable'),
        never clicks any point-redemption or paid sweepstakes entry buttons.
        Returns (page_ok, plays_done, summary_text).
        """
        page = self.page
        if check_cancel:
            check_cancel()
        self._ensure_minimized_if_needed()
        self.last_instant_win_ok = False
        self.last_instant_win_won = False
        self.last_instant_win_prize_detail = ""

        js_find_free_play = r"""
        (() => {
            const sec = document.querySelector('section#instantwin');
            if (!sec) return { foundSection: false, playable: false, summary: '' };
            const secText = (sec.innerText || '').replace(/\s+/g, ' ').trim();
            const panel = sec.querySelector('.react-aria-DisclosurePanel') || sec;
            const forbidden = ['兑换', '积分换', '消耗', '购买', 'redeem', 'points', 'pts', 'enter with'];

            const btns = Array.from(panel.querySelectorAll('button'));
            for (const btn of btns) {
                if (btn.disabled) continue;
                if (btn.getAttribute('aria-disabled') === 'true' || btn.getAttribute('data-disabled') === 'true') {
                    continue;
                }
                if (btn.getAttribute('aria-expanded') !== null) continue;
                const txt = (btn.innerText || btn.getAttribute('aria-label') || '').replace(/\s+/g, ' ').trim();
                const low = txt.toLowerCase();
                if (!txt) continue;
                if (forbidden.some(w => low.includes(w))) continue;
                btn.scrollIntoView({ block: 'center', behavior: 'instant' });
                const r = btn.getBoundingClientRect();
                if (r.width <= 0 || r.height <= 0) continue;
                return {
                    foundSection: true,
                    playable: true,
                    cx: r.left + r.width / 2,
                    cy: r.top + r.height / 2,
                    buttonText: txt.slice(0, 80),
                    summary: secText.slice(0, 140),
                };
            }
            return {
                foundSection: true,
                playable: false,
                summary: secText.slice(0, 140),
            };
        })()
        """

        plays_done = 0
        last_summary = ""
        try:
            self.logger.info("打开微软 Rewards 即时抽奖页检查今日免费抽奖次数...")
            page.navigate(REWARDS_INSTANT_WIN_URL, wait_ready_timeout=25.0)
            hydrated = self._wait_for_instant_win_ready(page, timeout=15.0, check_cancel=check_cancel)
            self._sleep_checked(random.uniform(1.2, 2.0), check_cancel)
            self.check_page_health(page)

            if not hydrated:
                self.logger.warning("即时抽奖页面未在预期时间内完成渲染，本次不标记已完成。")
                return False, 0, "页面未加载完成"

            for _ in range(max(1, int(max_plays))):
                if check_cancel:
                    check_cancel()
                info = page.evaluate(js_find_free_play, timeout=6.0)
                if not isinstance(info, dict) or not info.get("foundSection"):
                    self.logger.warning("未在抽奖页面找到 section#instantwin 区块。")
                    return False, plays_done, last_summary

                last_summary = str(info.get("summary", "") or "")
                if not info.get("playable"):
                    break

                btn_text = str(info.get("buttonText", "") or "立即抽奖")
                cx = float(info.get("cx", 0))
                cy = float(info.get("cy", 0))
                self.logger.info("检测到免费即时抽奖按钮「%s」，点击参与第 %d 次抽奖...", btn_text, plays_done + 1)
                before_text = last_summary
                page.mouse_click(cx, cy)
                plays_done += 1

                # Wait for Next.js Server Action playInstantWinForCampaign + router.refresh() to settle
                settle_deadline = time.monotonic() + 15.0
                self._sleep_checked(2.0, check_cancel)
                while time.monotonic() < settle_deadline:
                    if check_cancel:
                        check_cancel()
                    try:
                        after = page.evaluate(
                            """
                            (() => {
                                const sec = document.querySelector('section#instantwin');
                                if (!sec) return { pending: false, text: '' };
                                const pending = Boolean(
                                    sec.querySelector('[data-pending="true"], [role="progressbar"], .animate-spin, .animate-pulse')
                                );
                                const text = (sec.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 140);
                                const hasBtn = Boolean(
                                    Array.from((sec.querySelector('.react-aria-DisclosurePanel') || sec).querySelectorAll('button'))
                                        .find(b => !b.disabled && b.getAttribute('aria-disabled') !== 'true' && b.getAttribute('aria-expanded') === null)
                                );
                                return { pending, text, hasBtn };
                            })()
                            """,
                            timeout=5.0,
                        )
                        if isinstance(after, dict):
                            cur_txt = str(after.get("text", "") or "")
                            if cur_txt:
                                last_summary = cur_txt
                            if not after.get("pending") and (not after.get("hasBtn") or cur_txt != before_text):
                                break
                    except Exception:
                        pass
                    time.sleep(0.5)

                self._sleep_checked(random.uniform(1.8, 3.0), check_cancel)

            self.last_instant_win_ok = True
            has_claim_cta = False
            try:
                claim_check = page.evaluate(
                    """
                    (() => {
                        const sec = document.querySelector('section#instantwin');
                        if (!sec) return false;
                        const links = Array.from(sec.querySelectorAll('a[href], button'));
                        return links.some(el => {
                            const href = (el.href || el.getAttribute('href') || '').toLowerCase();
                            const txt = (el.innerText || el.getAttribute('aria-label') || '').toLowerCase();
                            return href.includes('claim') || txt.includes('领取奖品') || txt.includes('领奖') || txt.includes('claim your prize') || txt.includes('claim prize');
                        });
                    })()
                    """,
                    timeout=4.0,
                )
                has_claim_cta = bool(claim_check)
            except Exception:
                has_claim_cta = False
            won, prize_detail = detect_instant_win_prize(last_summary, has_claim_cta=has_claim_cta)
            self.last_instant_win_won = bool(won)
            self.last_instant_win_prize_detail = prize_detail
            return True, plays_done, last_summary
        finally:
            try:
                if not page.is_closed:
                    page.navigate(BING_CN_URL, wait_ready_timeout=20.0)
            except Exception:
                pass

    def capture_mobile_oauth_code(
        self,
        timeout_seconds: int = 240,
        check_cancel: Callable[[], None] | None = None,
    ) -> str:
        """Open Microsoft Mobile OAuth page in dedicated Edge and wait for redirect code."""
        auth_url = build_mobile_oauth_authorize_url()
        page = self.start(force_visible=True)
        opened_new_tab = False
        if page.get_url().startswith("about:blank"):
            oauth_tab = page
            oauth_tab.navigate(auth_url, wait_ready_timeout=25.0)
        else:
            oauth_tab = self._open_new_tab(auth_url, background=False)
            opened_new_tab = True

        last_seen_url = ""
        logged_urls: set[str] = set()
        missing_polls = 0
        try:
            self.logger.info("已打开微软移动端 OAuth 授权页面，请在弹出的 Edge 窗口中完成登录确认...")
            deadline = time.monotonic() + timeout_seconds
            while time.monotonic() < deadline:
                if check_cancel:
                    check_cancel()
                targets = self._list_page_targets()
                # Scan all tabs in the dedicated Edge window in case login spawned a popup/tab
                for t in targets:
                    t_url = str(t.get("url", ""))
                    safe_url = mask_oauth_url(t_url)
                    if safe_url and safe_url not in logged_urls:
                        logged_urls.add(safe_url)
                        self.logger.debug("OAuth 窗口页面跟踪: %s", safe_url[:200])
                    if t.get("id") == oauth_tab.target_id and safe_url:
                        last_seen_url = safe_url
                    code = extract_oauth_code_from_url(t_url)
                    if code:
                        return code
                    oauth_err = extract_oauth_error_from_url(t_url)
                    if oauth_err:
                        raise RuntimeError(f"微软 OAuth 返回错误: {oauth_err}")

                if self._proc is not None and self._proc.poll() is not None:
                    raise RuntimeError(
                        f"授权窗口被提前关闭，未获取到授权码（最后页面: {last_seen_url or 'about:blank'}）。"
                    )
                if not targets:
                    missing_polls += 1
                    if missing_polls >= 4:
                        raise RuntimeError(
                            f"授权窗口被提前关闭，未获取到授权码（最后页面: {last_seen_url or 'unknown'}）。"
                        )
                else:
                    missing_polls = 0
                time.sleep(0.35)
            raise TimeoutError("等待移动端 OAuth 授权超时，请重试。")
        finally:
            if opened_new_tab:
                self._close_tab(oauth_tab)
