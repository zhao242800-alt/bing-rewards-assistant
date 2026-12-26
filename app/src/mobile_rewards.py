"""Microsoft Mobile Rewards OAuth 2.0 + Daily Check-in + Read-to-Earn client."""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from .exceptions import OAuthRequiredError
from .http_client import HttpResponse, http_request
from .token_store import OAuthTokenData, TokenStore

MOBILE_OAUTH_CLIENT_ID = "0000000040170455"
MOBILE_OAUTH_SCOPE = "service::prod.rewardsplatform.microsoft.com::MBI_SSL"
MOBILE_OAUTH_REDIRECT_URI = "https://login.live.com/oauth20_desktop.srf"
MOBILE_OAUTH_AUTHORIZE_URL = "https://login.live.com/oauth20_authorize.srf"
MOBILE_OAUTH_TOKEN_URL = "https://login.live.com/oauth20_token.srf"

# Unified single-device mobile profile (SAIOS) across /dapi/me, check-in, and read-to-earn
# Avoids switching OS/client fingerprints (iPadOS vs Android) within seconds on the same account.
DEFAULT_MOBILE_CHANNEL = "SAIOS"
DEFAULT_APP_ID = "SAIOS/33.4.440603001"
DEFAULT_MOBILE_UA = (
    "Mozilla/5.0 (iPad; CPU iPad OS 26_5 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/26.5 "
    "Mobile/15E148 Safari/605.1.15 BingSapphire/33.4.440603001"
)
CHECKIN_CHANNEL = DEFAULT_MOBILE_CHANNEL
CHECKIN_APP_ID = DEFAULT_APP_ID
CHECKIN_MOBILE_UA = DEFAULT_MOBILE_UA

DAPI_ME_URL = f"https://prod.rewardsplatform.microsoft.com/dapi/me?channel={DEFAULT_MOBILE_CHANNEL}&options=639"
DAPI_ACTIVITIES_URL = "https://prod.rewardsplatform.microsoft.com/dapi/me/activities"
DEFAULT_READ_OFFER_ID = "ENUS_readarticle3_30points"


def build_mobile_oauth_authorize_url() -> str:
    """Build official Microsoft Live OAuth authorize URL for Rewards Mobile App."""
    params = {
        "client_id": MOBILE_OAUTH_CLIENT_ID,
        "scope": MOBILE_OAUTH_SCOPE,
        "response_type": "code",
        "redirect_uri": MOBILE_OAUTH_REDIRECT_URI,
    }
    return f"{MOBILE_OAUTH_AUTHORIZE_URL}?{urllib.parse.urlencode(params)}"


def extract_oauth_code_from_url(url: str) -> str | None:
    """Extract authorization code from oauth20_desktop.srf redirect URL (query or fragment)."""
    if not url:
        return None
    parsed = urllib.parse.urlparse(url)
    if "oauth20_desktop.srf" not in parsed.path.lower():
        return None
    for raw_params in (parsed.query, parsed.fragment):
        if not raw_params:
            continue
        qs = urllib.parse.parse_qs(raw_params)
        codes = qs.get("code")
        if codes and codes[0]:
            return codes[0]
    return None


def extract_oauth_error_from_url(url: str) -> str | None:
    """Extract OAuth error description if Microsoft redirected to oauth20_desktop.srf?error=..."""
    if not url:
        return None
    parsed = urllib.parse.urlparse(url)
    if "oauth20_desktop.srf" not in parsed.path.lower():
        return None
    for raw_params in (parsed.query, parsed.fragment):
        if not raw_params:
            continue
        qs = urllib.parse.parse_qs(raw_params)
        err = (qs.get("error") or [""])[0]
        if err:
            desc = (qs.get("error_description") or [""])[0]
            return f"{err}: {desc}" if desc else err
    return None


@dataclass
class DailySetCard:
    """One Daily Set card (e.g., Gamification_DailySet_ZHCN_YYYYMMDD_Child1)."""

    offer_id: str
    title: str
    card_type: str = "urlreward"
    points: int = 0
    max_points: int = 10
    complete: bool = False
    destination: str = ""


@dataclass
class MobileProgress:
    """Parsed Microsoft Rewards Mobile Check-in, Read-to-Earn, Daily Set, and PC Search progress."""

    balance: int = 0
    country: str = "CN"
    checkin_done: bool = False
    checkin_streak: int = 0
    checkin_points_today: int = 0
    read_points: int = 0
    read_max_points: int = 30
    read_points_per_article: int = 3
    read_offer_id: str = DEFAULT_READ_OFFER_ID
    pc_points: int | None = None
    pc_max_points: int | None = None
    pc_points_per_search: int = 3
    instant_win_done: bool = False
    edge_browsing_done: bool = False
    daily_set_cards: list[DailySetCard] = field(default_factory=list)
    more_activity_cards: list[DailySetCard] = field(default_factory=list)

    @property
    def read_count(self) -> int:
        if self.read_points_per_article <= 0:
            return 0
        return self.read_points // self.read_points_per_article

    @property
    def read_max_count(self) -> int:
        if self.read_points_per_article <= 0:
            return 10
        return max(1, self.read_max_points // self.read_points_per_article)

    @property
    def daily_set_done_count(self) -> int:
        return sum(1 for c in self.daily_set_cards if c.complete)

    @property
    def daily_set_total_count(self) -> int:
        return len(self.daily_set_cards)

    @property
    def daily_set_points(self) -> int:
        return sum(c.points for c in self.daily_set_cards)

    @property
    def daily_set_max_points(self) -> int:
        return sum(c.max_points for c in self.daily_set_cards)

    @property
    def more_activities_done_count(self) -> int:
        return sum(1 for c in self.more_activity_cards if c.complete)

    @property
    def more_activities_total_count(self) -> int:
        return len(self.more_activity_cards)

    @property
    def more_activities_points(self) -> int:
        return sum(c.points for c in self.more_activity_cards)

    @property
    def more_activities_max_points(self) -> int:
        return sum(c.max_points for c in self.more_activity_cards)


def _is_activity_on_local_day(ts: str, today_iso: str) -> bool:
    """Compare a DAPI ISO-8601 timestamp (typically UTC) against a local YYYY-MM-DD date."""
    if not ts:
        return False
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            return dt.astimezone().date().isoformat() == today_iso
        return dt.date().isoformat() == today_iso
    except ValueError:
        return ts.startswith(today_iso)


def _safe_parse_json(resp: HttpResponse, context: str, *, allow_empty: bool = False) -> Any:
    if allow_empty and not resp.text.strip():
        return {}
    try:
        return resp.json()
    except (ValueError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"{context} 返回非 JSON 响应 (HTTP {resp.status_code}): {resp.text[:160]}") from exc


def parse_dapi_me_progress(
    payload: dict[str, Any],
    today_yyyymmdd: str | None = None,
) -> MobileProgress:
    """Extract balance, check-in status, read-to-earn, and PC search progress from /dapi/me."""
    resp = payload.get("response", payload) if isinstance(payload, dict) else {}
    balance = int(resp.get("balance", 0) or 0)
    country = str(resp.get("country", "") or "").upper()
    today_tag = today_yyyymmdd or date.today().strftime("%Y%m%d")
    today_mmddyyyy = f"{today_tag[4:6]}/{today_tag[6:8]}/{today_tag[:4]}"

    progress = MobileProgress(balance=balance, country=country if len(country) == 2 else "CN")

    # 1. Parse counters (returned when options includes counters bit, e.g. options=639)
    #    Example: DailyCheckIn_Sapphire20261209 = "1;0;50;0;2026-12-09T03:51:04...;7"
    counters = resp.get("counters")
    if isinstance(counters, dict):
        sapphire_key = f"DailyCheckIn_Sapphire{today_tag}"
        sapphire_val = counters.get(sapphire_key)
        if isinstance(sapphire_val, str) and sapphire_val:
            parts = sapphire_val.split(";")
            try:
                count_today = int(parts[0])
                if count_today >= 1:
                    progress.checkin_done = True
                if len(parts) >= 3 and parts[2].isdigit():
                    progress.checkin_points_today = int(parts[2])
                if len(parts) >= 8 and parts[7].isdigit():
                    progress.checkin_streak = int(parts[7])
            except (TypeError, ValueError):
                pass

    # Fallback check in recent activities list for today's type=103 check-in, Instant Win (type=2200),
    # and Edge daily browsing streak (type=29 / DailyCheckIn_Edge)
    activities = resp.get("activities")
    today_iso = f"{today_tag[:4]}-{today_tag[4:6]}-{today_tag[6:8]}"
    if isinstance(activities, list):
        for act in reversed(activities[-60:]):
            if not isinstance(act, dict):
                continue
            act_type = act.get("type")
            ts = str(act.get("t", ""))
            if not _is_activity_on_local_day(ts, today_iso):
                continue
            attrs_act = act.get("a") if isinstance(act.get("a"), dict) else {}
            act_offer = str(attrs_act.get("offerid", "") or "").lower()
            if not progress.checkin_done and act_type == 103 and int(act.get("p", 0) or 0) > 0:
                progress.checkin_done = True
                progress.checkin_points_today = int(act.get("p", 0) or 0)
            if (
                not progress.instant_win_done
                and act_type == 2200
                and "instantwin" in act_offer
                and "played" in act_offer
            ):
                progress.instant_win_done = True

    # Also check date-stamped DailyCheckIn_Edge counter if present in counters
    if isinstance(counters, dict):
        edge_ci_key = f"DailyCheckIn_Edge{today_tag}"
        edge_ci_val = counters.get(edge_ci_key)
        if isinstance(edge_ci_val, str) and edge_ci_val:
            parts = edge_ci_val.split(";")
            try:
                if int(parts[0]) >= 6 or (len(parts) >= 3 and int(parts[2]) > 0):
                    progress.edge_browsing_done = True
            except (TypeError, ValueError):
                pass

    # 2. Parse promotions (Read-to-Earn, PC Search, country, legacy check-in fallback)
    promotions = resp.get("promotions", [])
    if not isinstance(promotions, list):
        return progress

    for promo in promotions:
        if not isinstance(promo, dict):
            continue
        name = str(promo.get("name", "")).lower()
        attrs = promo.get("attributes", {})
        if not isinstance(attrs, dict):
            attrs = {}
        offer_id = str(attrs.get("offerid", "") or promo.get("offerid", "") or "")
        promo_type = str(attrs.get("type", "")).lower()

        if name == "user_info":
            req_country = str(attrs.get("request_country", "") or attrs.get("primary_country", "")).upper()
            if len(req_country) == 2:
                progress.country = req_country

        if name == "level_info":
            if str(attrs.get("points_per_pc_search", "")).isdigit():
                progress.pc_points_per_search = int(attrs["points_per_pc_search"])
            if str(attrs.get("hva_dailystreaks_mobile_days", "")).isdigit() and progress.checkin_streak == 0:
                progress.checkin_streak = int(attrs["hva_dailystreaks_mobile_days"])
            # Note: hva_dailystreaks_mobile_progress="True" stays True across days while streak is active;
            # NEVER treat it as "checked in today" (use date-stamped DailyCheckIn_SapphireYYYYMMDD counter instead).

        # Detect PC Search promotion (e.g. WW_NewLevel3_search_PC)
        is_pc_search = (
            promo_type == "search"
            and (
                "pcsearch" in str(attrs.get("AnswerScenario.Tag", "")).lower()
                or "pcsearch" in str(attrs.get("Classification.Tag", "")).lower()
                or "search_pc" in name
            )
        )
        if is_pc_search:
            try:
                pc_cur = int(attrs.get("progress", 0) or 0)
                pc_max = int(attrs.get("max", 60) or 60)
                progress.pc_points = pc_cur
                progress.pc_max_points = pc_max if pc_max > 0 else 60
            except (TypeError, ValueError):
                pass

        # Detect Read-to-Earn promotion
        if (
            promo_type == "msnreadearn"
            or "readarticle" in offer_id.lower()
            or "readtoearn" in name
            or "read_to_earn" in name
            or ("read" in name and "30" in str(attrs.get("max", "")))
        ):
            try:
                cur = int(attrs.get("progress", 0) or 0)
                mx = int(attrs.get("max", 30) or 30)
                progress.read_points = cur
                progress.read_max_points = mx if mx > 0 else 30
                if offer_id:
                    progress.read_offer_id = offer_id
            except (TypeError, ValueError):
                pass

        # Detect today's Daily Set cards (e.g. Gamification_DailySet_ZHCN_20261209_Child1..3)
        daily_set_date = str(attrs.get("daily_set_date", "")).strip()
        is_any_daily_set = bool(daily_set_date) or ("dailyset_" in name)
        is_today_daily_set = (
            (daily_set_date == today_mmddyyyy)
            or ("dailyset_" in name and today_tag in name)
        )
        if is_today_daily_set and offer_id:
            try:
                pts = int(attrs.get("progress", 0) or 0)
                mx = int(attrs.get("max", 10) or 10)
            except (TypeError, ValueError):
                pts, mx = 0, 10
            is_done = str(attrs.get("complete", "")).lower() == "true" or (mx > 0 and pts >= mx)
            progress.daily_set_cards.append(
                DailySetCard(
                    offer_id=offer_id,
                    title=str(attrs.get("title", "") or offer_id),
                    card_type=promo_type or "urlreward",
                    points=pts,
                    max_points=mx,
                    complete=is_done,
                    destination=str(attrs.get("destination", "") or ""),
                )
            )

        # Detect clickable "More Activities" (更多活动) urlreward cards (e.g. 周中拼图 / 完成此拼图 / 你是否知道答案)
        elif not is_any_daily_set and promo_type == "urlreward" and offer_id:
            is_hidden = str(attrs.get("hidden", "")).lower() == "true"
            dest = str(attrs.get("destination", "") or "").strip()
            dest_lower = dest.lower()
            excluded_dest = any(
                bad in dest_lower
                for bad in ("referandearn", "/redeem", "microsoftstore", "app.adjust.com", "xbox.com")
            )
            try:
                pts = int(attrs.get("progress", 0) or 0)
                mx = int(attrs.get("max", 0) or 0)
            except (TypeError, ValueError):
                pts, mx = 0, 0
            if not is_hidden and dest and not excluded_dest and mx > 0:
                is_done = str(attrs.get("complete", "")).lower() == "true" or (pts >= mx)
                progress.more_activity_cards.append(
                    DailySetCard(
                        offer_id=offer_id,
                        title=str(attrs.get("title", "") or offer_id),
                        card_type="urlreward",
                        points=pts,
                        max_points=mx,
                        complete=is_done,
                        destination=dest,
                    )
                )

        # Legacy Daily Check-in promotion fallback (only if complete flag is explicitly True)
        if (
            "checkin" in name
            or "check_in" in name
            or "dailycheckin" in offer_id.lower()
            or "sapphire_dailycheckin" in name
            or promo_type == "checkin"
        ):
            complete_flag = str(attrs.get("complete", "")).lower()
            if complete_flag == "true":
                progress.checkin_done = True
            for key, val in attrs.items():
                if key.lower().startswith("day_") and str(val).lower() == "today_completed":
                    progress.checkin_done = True
            if progress.checkin_streak == 0 and str(attrs.get("streak", "")).isdigit():
                progress.checkin_streak = int(attrs["streak"])

    return progress


class MobileRewardsClient:
    """Handles OAuth token lifecycle, daily mobile check-in, and read-to-earn requests."""

    def __init__(
        self,
        token_store: TokenStore,
        logger: logging.Logger,
        bypass_proxy: bool = True,
        proxy_url: str = "",
        stop_event: threading.Event | None = None,
    ) -> None:
        self.token_store = token_store
        self.logger = logger
        self.bypass_proxy = bypass_proxy
        self.proxy_url = str(proxy_url or "").strip()
        self.stop_event = stop_event

    def _request(self, method: str, url: str, **kwargs: Any) -> HttpResponse:
        json_body = kwargs.pop("json", None)
        return http_request(
            method,
            url,
            headers=kwargs.get("headers"),
            data=kwargs.get("data"),
            json_body=json_body,
            timeout=kwargs.get("timeout", 25.0),
            bypass_proxy=self.bypass_proxy,
            proxy_url=self.proxy_url,
            retries=kwargs.get("retries", 2),
            retry_delay=kwargs.get("retry_delay", 2.0),
            stop_event=self.stop_event,
        )

    def has_token(self) -> bool:
        token = self.token_store.load()
        return bool(token and token.refresh_token)

    def exchange_code_for_token(self, code: str) -> OAuthTokenData:
        """Exchange interactive OAuth authorization code for access + refresh tokens."""
        data = {
            "client_id": MOBILE_OAUTH_CLIENT_ID,
            "code": code,
            "redirect_uri": MOBILE_OAUTH_REDIRECT_URI,
            "grant_type": "authorization_code",
            "scope": MOBILE_OAUTH_SCOPE,
        }
        resp = self._request(
            "POST",
            MOBILE_OAUTH_TOKEN_URL,
            data=data,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        if resp.status_code != 200:
            raise OAuthRequiredError(f"OAuth 换取令牌失败 (HTTP {resp.status_code}): {resp.text[:200]}")

        body = _safe_parse_json(resp, "OAuth 换取令牌")
        if not isinstance(body, dict):
            raise OAuthRequiredError("OAuth 响应格式无效。")
        access_token = str(body.get("access_token", ""))
        refresh_token = str(body.get("refresh_token", ""))
        expires_in = int(body.get("expires_in", 3600) or 3600)
        if not access_token or not refresh_token:
            raise OAuthRequiredError("OAuth 响应缺少 access_token 或 refresh_token。")

        token = OAuthTokenData(
            access_token=access_token,
            refresh_token=refresh_token,
            expires_at=time.time() + expires_in,
            token_type=str(body.get("token_type", "Bearer")),
            scope=str(body.get("scope", MOBILE_OAUTH_SCOPE)),
        )
        self.token_store.save(token)
        self.logger.info("移动端 OAuth 授权成功，令牌已通过 Windows DPAPI 加密保存。")
        return token

    def _refresh_access_token(self, current: OAuthTokenData) -> OAuthTokenData:
        data = {
            "client_id": MOBILE_OAUTH_CLIENT_ID,
            "refresh_token": current.refresh_token,
            "redirect_uri": MOBILE_OAUTH_REDIRECT_URI,
            "grant_type": "refresh_token",
            "scope": MOBILE_OAUTH_SCOPE,
        }
        resp = self._request(
            "POST",
            MOBILE_OAUTH_TOKEN_URL,
            data=data,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        if resp.status_code != 200:
            raise OAuthRequiredError(f"移动端 OAuth 刷新令牌失败 (HTTP {resp.status_code})，请重新授权。")

        body = _safe_parse_json(resp, "OAuth 刷新令牌")
        if not isinstance(body, dict):
            raise OAuthRequiredError("移动端 OAuth 刷新响应格式无效，请重新授权。")
        access_token = str(body.get("access_token", ""))
        refresh_token = str(body.get("refresh_token", "") or current.refresh_token)
        expires_in = int(body.get("expires_in", 3600) or 3600)
        if not access_token:
            raise OAuthRequiredError("移动端 OAuth 刷新响应无效，请重新授权。")

        updated = OAuthTokenData(
            access_token=access_token,
            refresh_token=refresh_token,
            expires_at=time.time() + expires_in,
            token_type=str(body.get("token_type", "Bearer")),
            scope=str(body.get("scope", MOBILE_OAUTH_SCOPE)),
        )
        self.token_store.save(updated)
        return updated

    def ensure_valid_access_token(self) -> str:
        token = self.token_store.load()
        if not token or not token.refresh_token:
            raise OAuthRequiredError()
        if token.is_access_valid():
            return token.access_token
        self.logger.info("正在刷新移动端 OAuth 访问令牌...")
        refreshed = self._refresh_access_token(token)
        return refreshed.access_token

    def _dapi_headers(
        self,
        access_token: str,
        country: str = "CN",
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Accept": "*/*",
            "Content-Type": "application/json; charset=UTF-8",
            "User-Agent": DEFAULT_MOBILE_UA,
            "X-Rewards-AppId": DEFAULT_APP_ID,
            "X-Rewards-PartnerId": "startapp",
            "X-Rewards-IsMobile": "true",
            "X-Rewards-Country": country.upper(),
            "X-Rewards-Language": "zh-CN",
        }
        if extra_headers:
            headers.update(extra_headers)
        return headers

    def get_progress(self) -> MobileProgress:
        """Query /dapi/me for current mobile check-in and read-to-earn progress."""
        access_token = self.ensure_valid_access_token()
        resp = self._request("GET", DAPI_ME_URL, headers=self._dapi_headers(access_token))
        if resp.status_code in (401, 403):
            # Force one refresh attempt before raising
            token = self.token_store.load()
            if token and token.refresh_token:
                refreshed = self._refresh_access_token(token)
                resp = self._request("GET", DAPI_ME_URL, headers=self._dapi_headers(refreshed.access_token))
        if resp.status_code in (401, 403):
            raise OAuthRequiredError("移动端 OAuth 令牌已被微软拒绝，请重新授权。")
        if resp.status_code != 200:
            raise RuntimeError(f"查询移动端积分状态失败 (HTTP {resp.status_code}): {resp.text[:200]}")

        parsed = _safe_parse_json(resp, "查询移动端积分状态")
        return parse_dapi_me_progress(parsed if isinstance(parsed, dict) else {})

    def _dapi_post_with_retry(
        self,
        payload: dict[str, Any],
        country: str,
        error_msg: str,
        extra_headers: dict[str, str] | None = None,
    ) -> HttpResponse:
        access_token = self.ensure_valid_access_token()
        resp = self._request(
            "POST",
            DAPI_ACTIVITIES_URL,
            json=payload,
            headers=self._dapi_headers(access_token, country=country, extra_headers=extra_headers),
            retries=1,
        )
        if resp.status_code in (401, 403):
            token = self.token_store.load()
            if token and token.refresh_token:
                refreshed = self._refresh_access_token(token)
                resp = self._request(
                    "POST",
                    DAPI_ACTIVITIES_URL,
                    json=payload,
                    headers=self._dapi_headers(
                        refreshed.access_token, country=country, extra_headers=extra_headers
                    ),
                    retries=1,
                )
        if resp.status_code in (401, 403):
            raise OAuthRequiredError(error_msg)
        return resp

    def perform_daily_checkin(self, country: str = "CN") -> tuple[bool, int]:
        """Submit daily check-in activity (type=103). Returns (success, points_awarded)."""
        # Microsoft Rewards backend expects channel + X-Rewards-PartnerId + X-Rewards-Flights for type=103
        checkin_headers = {
            "X-Rewards-Flights": "rwgobig",
        }
        payload = {
            "risk_context": {},
            "amount": 1,
            "country": country.lower(),
            "channel": CHECKIN_CHANNEL,
            "id": str(uuid.uuid4()),
            "type": 103,
            "attributes": {},
        }
        resp = self._dapi_post_with_retry(
            payload,
            country=country,
            error_msg="移动端签到授权失效，请重新授权。",
            extra_headers=checkin_headers,
        )
        if resp.status_code not in (200, 201):
            self.logger.warning("移动端签到接口返回 HTTP %d: %s", resp.status_code, resp.text[:200])
            return False, 0

        data = _safe_parse_json(resp, "移动端签到", allow_empty=True)
        body = data.get("response", data) if isinstance(data, dict) else {}
        activity = body.get("activity") if isinstance(body, dict) else None
        awarded = int(activity.get("p", 0) or 0) if isinstance(activity, dict) else 0
        return True, awarded

    def perform_single_read(
        self,
        offer_id: str = DEFAULT_READ_OFFER_ID,
        country: str = "CN",
    ) -> tuple[bool, int]:
        """Submit one read-to-earn article activity (type=101). Returns (success, points_awarded)."""
        # Match Bing Mobile App 64-hex activity id format for type=101 (using same unified SAIOS headers)
        activity_id = hashlib.sha256(uuid.uuid4().bytes).hexdigest()
        payload = {
            "amount": 1,
            "country": country.lower(),
            "id": activity_id,
            "type": 101,
            "attributes": {
                "offerid": offer_id or DEFAULT_READ_OFFER_ID,
            },
        }
        resp = self._dapi_post_with_retry(
            payload, country=country, error_msg="移动端阅读授权失效，请重新授权。"
        )
        if resp.status_code not in (200, 201):
            self.logger.warning("移动端阅读接口返回 HTTP %d: %s", resp.status_code, resp.text[:200])
            return False, 0

        data = _safe_parse_json(resp, "移动端阅读", allow_empty=True)
        body = data.get("response", data) if isinstance(data, dict) else {}
        activity = body.get("activity") if isinstance(body, dict) else None
        awarded = int(activity.get("p", 0) or 0) if isinstance(activity, dict) else 0
        return True, awarded
