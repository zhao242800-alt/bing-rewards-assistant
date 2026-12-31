"""Unit tests for core Bing Rewards Assistant modules."""

from __future__ import annotations

import logging
import sys
from datetime import datetime
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent
PROJECT_ROOT = APP_DIR.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from src.config import AppConfig, load_config, save_config  # noqa: E402
from src.mobile_rewards import (  # noqa: E402
    build_mobile_oauth_authorize_url,
    extract_oauth_code_from_url,
    parse_dapi_me_progress,
)
from src.pc_search import build_edge_launch_args, parse_pc_points_from_userinfo  # noqa: E402
from src.query_provider import QueryProvider, clean_query_phrase  # noqa: E402
from src.scheduler import DailyScheduler, pick_random_time_in_window, time_in_window  # noqa: E402
from src.state_store import StateStore  # noqa: E402
from src.token_store import OAuthTokenData, TokenStore  # noqa: E402


def test_config_roundtrip_and_validation(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.json"
    cfg = AppConfig(
        cooldown_min_minutes=5,
        cooldown_max_minutes=8,
        stagnant_threshold=2,
        bypass_proxy=True,
        custom_keywords=["  苏州园林  ", "", "Python 教程"],
    )
    save_config(cfg, cfg_path)
    loaded = load_config(cfg_path)
    assert loaded.cooldown_min_minutes == 5
    assert loaded.cooldown_max_minutes == 8
    assert loaded.bypass_proxy is True
    assert loaded.custom_keywords == ["苏州园林", "Python 教程"]

    # Validation clamps invalid ranges cleanly
    loaded.cooldown_min_minutes = 9
    loaded.cooldown_max_minutes = 3
    loaded.validate()
    assert loaded.cooldown_max_minutes == 9


def test_dpapi_token_store_roundtrip(tmp_path: Path) -> None:
    token_file = tmp_path / "oauth_token.bin"
    store = TokenStore(token_file)
    assert not store.exists()

    orig = OAuthTokenData(
        access_token="access-secret-123",
        refresh_token="refresh-secret-456",
        expires_at=9999999999.0,
    )
    store.save(orig)
    assert store.exists()
    # Ensure ciphertext on disk is NOT plaintext JSON
    raw_bytes = token_file.read_bytes()
    assert b"refresh-secret-456" not in raw_bytes

    restored = store.load()
    assert restored is not None
    assert restored.access_token == "access-secret-123"
    assert restored.refresh_token == "refresh-secret-456"
    assert restored.is_access_valid()


def test_state_store_dedup_and_daily_resume(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    store = StateStore(db_path)

    store.record_query("苏州园林推荐路线")
    store.record_query("番茄炒蛋做法")
    recent = store.get_recent_queries(days=30)
    assert "苏州园林推荐路线" in recent
    assert "番茄炒蛋做法" in recent

    daily = store.get_daily_state("2026-12-09")
    daily.pc_points = 36
    daily.pc_searches_done = 12
    daily.mobile_checkin_done = True
    daily.mobile_read_count = 7
    daily.mobile_read_points = 21
    daily.cooldown_until = 123456.0
    store.save_daily_state(daily)

    reloaded = store.get_daily_state("2026-12-09")
    assert reloaded.pc_points == 36
    assert reloaded.pc_searches_done == 12
    assert reloaded.mobile_checkin_done is True
    assert reloaded.mobile_read_count == 7
    assert reloaded.cooldown_until == 123456.0


def test_clean_query_phrase_and_provider_dedup(tmp_path: Path) -> None:
    assert clean_query_phrase("“请4休9”要来了！") is None or len(clean_query_phrase("“请4休9”要来了！") or "") <= 12
    p1 = clean_query_phrase("女孩恋爱三年分手遭遇“仅退款”，别让算计绑架了亲密关系")
    assert p1 is not None
    assert 4 <= len(p1.replace(" ", "")) <= 12
    assert "“" not in p1 and "，" not in p1

    p2 = clean_query_phrase("学者：中美不出事世界才能做大事")
    assert p2 is not None
    assert not p2.startswith("学者")
    assert 4 <= len(p2.replace(" ", "")) <= 12

    assert clean_query_phrase("12345678") is None
    assert clean_query_phrase("短") is None

    store = StateStore(tmp_path / "state.db")
    logger = logging.getLogger("test_qp")
    qp = QueryProvider(store, logger, bypass_proxy=True)
    # Force fallback only by mocking refresh_hot_queries
    qp.refresh_hot_queries = lambda force=False: ["天气回暖养花技巧", "清明上河图朝代"]  # type: ignore[method-assign]
    q1 = qp.next_query()
    store.record_query(q1)
    q2 = qp.next_query()
    assert q1 != q2


def test_mobile_oauth_and_dapi_parsing() -> None:
    url = build_mobile_oauth_authorize_url()
    assert "0000000040170455" in url
    assert "prod.rewardsplatform.microsoft.com" in url

    code = extract_oauth_code_from_url(
        "https://login.live.com/oauth20_desktop.srf?code=M.C512_BAY.2.U.abc-123&lc=2052"
    )
    assert code == "M.C512_BAY.2.U.abc-123"
    assert extract_oauth_code_from_url("https://cn.bing.com/?q=test") is None

    sample_dapi = {
        "response": {
            "balance": 8420,
            "country": "cn",
            "counters": {
                "DailyCheckIn_Sapphire20261209": "1;0;50;0;2026-12-09T03:51:04+00:00;2026-12-09T03:51:04+00:00;2026-12-09T03:51:04+00:00;7"
            },
            "promotions": [
                {
                    "name": "Gamification_Sapphire_DailyCheckIn_Promotion",
                    "attributes": {"complete": "False", "progress": "3", "max": "11760", "type": "checkin"},
                },
                {
                    "name": "WW_NewLevel3_search_PC",
                    "attributes": {
                        "AnswerScenario.Tag": "PCSearch",
                        "type": "search",
                        "progress": "60",
                        "max": "60",
                        "complete": "True",
                    },
                },
                {
                    "name": "ENUS_readarticle3_30points_Default",
                    "attributes": {
                        "offerid": "ENUS_readarticle3_30points",
                        "type": "msnreadearn",
                        "progress": "18",
                        "max": "30",
                    },
                },
                {
                    "name": "Gamification_DailySet_ZHCN_20261209_Child1",
                    "attributes": {
                        "daily_set_date": "12/09/2026",
                        "offerid": "Gamification_DailySet_ZHCN_20261209_Child1",
                        "title": "Upcoming live music events",
                        "type": "urlreward",
                        "progress": "10",
                        "max": "10",
                        "complete": "True",
                        "destination": "https://www.bing.com/search?q=Concerts",
                    },
                },
                {
                    "name": "Gamification_DailySet_ZHCN_20261209_Child2",
                    "attributes": {
                        "daily_set_date": "12/09/2026",
                        "offerid": "Gamification_DailySet_ZHCN_20261209_Child2",
                        "title": "Brisbane Warm River Sunny",
                        "type": "urlreward",
                        "progress": "0",
                        "max": "10",
                        "complete": "False",
                        "destination": "https://www.bing.com/search?q=Brisbane",
                    },
                },
                {
                    "name": "Gamification_DailySet_ZHCN_20261210_Child1",
                    "attributes": {
                        "daily_set_date": "12/10/2026",
                        "offerid": "Gamification_DailySet_ZHCN_20261210_Child1",
                        "title": "Tomorrow Card",
                        "type": "urlreward",
                        "progress": "0",
                        "max": "10",
                        "complete": "False",
                    },
                },
            ],
        }
    }
    prog = parse_dapi_me_progress(sample_dapi, today_yyyymmdd="20261209")
    assert prog.balance == 8420
    assert prog.country == "CN"
    assert prog.checkin_done is True
    assert prog.checkin_streak == 7
    assert prog.checkin_points_today == 50
    assert prog.read_points == 18
    assert prog.read_max_points == 30
    assert prog.read_count == 6
    assert prog.read_offer_id == "ENUS_readarticle3_30points"
    assert prog.pc_points == 60
    assert prog.pc_max_points == 60
    assert prog.daily_set_total_count == 2
    assert prog.daily_set_done_count == 1
    assert prog.daily_set_points == 10
    assert prog.daily_set_max_points == 20


def test_pc_points_parsing_and_lockscreen_flags() -> None:
    sample_userinfo = {
        "dashboard": {
            "userStatus": {
                "availablePoints": 9000,
                "counters": {
                    "pcSearch": [
                        {"pointProgress": 33, "pointMax": 60},
                    ]
                },
            }
        }
    }
    res = parse_pc_points_from_userinfo(sample_userinfo)
    assert res.verified_from_api is True
    assert res.current_points == 33
    assert res.max_points == 60
    assert res.available_points == 9000

    args = build_edge_launch_args(bypass_proxy=True, window_mode="minimized")
    assert "--disable-background-timer-throttling" in args
    assert "--disable-backgrounding-occluded-windows" in args
    assert "--disable-features=CalculateNativeWinOcclusion" in args
    assert "--no-proxy-server" in args
    assert "--mute-audio" in args
    assert "--mute-audio" not in build_edge_launch_args(bypass_proxy=True, window_mode="normal")


def test_scheduler_random_window_and_catchup(tmp_path: Path) -> None:
    for _ in range(30):
        t = pick_random_time_in_window("09:00", "11:30")
        assert time_in_window(t, "09:00", "11:30")

    store = StateStore(tmp_path / "sched.db")
    cfg = AppConfig(
        schedule_enabled=True,
        schedule_window_start="09:00",
        schedule_window_end="11:30",
        schedule_catchup_enabled=True,
        schedule_catchup_delay_min=3,
    )
    triggered: list[bool] = []
    texts: list[str] = []
    sched = DailyScheduler(
        get_config=lambda: cfg,
        state_store=store,
        is_busy=lambda: False,
        trigger_run=lambda: triggered.append(True),
        on_schedule_update=lambda s: texts.append(s),
        logger=logging.getLogger("test_sched"),
    )

    # Late boot at 14:00 schedules catchup at 14:03
    t_boot = datetime(2026, 12, 9, 14, 0, 0)
    assert sched.check_once(now=t_boot) is False
    assert any("自动补跑" in x for x in texts)

    # At 14:04 catchup triggers once
    assert sched.check_once(now=datetime(2026, 12, 9, 14, 4, 0)) is True
    assert len(triggered) == 1
    # Calling again does not double-trigger
    assert sched.check_once(now=datetime(2026, 12, 9, 14, 5, 0)) is False


def test_orchestrator_adaptive_cooldown_and_completion(tmp_path: Path, monkeypatch) -> None:
    from src.orchestrator import RewardsOrchestrator
    from src.pc_search import PcPointsProgress
    import src.orchestrator as orch_mod

    store = StateStore(tmp_path / "orch.db")
    tok = TokenStore(tmp_path / "tok.bin")
    cfg = AppConfig(
        enable_pc_search=True,
        enable_daily_set=False,
        enable_desktop_rewards=False,
        enable_edge_browse_30min=False,
        enable_instant_win=False,
        enable_mobile_checkin=False,
        enable_mobile_read=False,
        pc_target_points_override=6,
        cooldown_mode="adaptive",
        cooldown_min_minutes=5,
        cooldown_max_minutes=8,
        stagnant_threshold=2,
        search_delay_min_sec=1,
        search_delay_max_sec=1,
    )

    # Sequence of API point reads: initial=0, search1=0 (stagnant 1), search2=0 (stagnant 2 -> cooldown!), search3=3, search4=6
    points_seq = iter([0, 0, 0, 3, 6])
    searches_done: list[str] = []

    class FakeBrowser:
        def __init__(self, *_a, **_kw) -> None:
            pass

        def start(self):
            return None

        def ensure_bing_logged_in(self) -> None:
            return None

        def fetch_pc_points_progress(self) -> PcPointsProgress:
            pts = next(points_seq, 6)
            return PcPointsProgress(current_points=pts, max_points=60, verified_from_api=True)

        def perform_human_search(self, query: str, **_kw) -> None:
            searches_done.append(query)

        def close(self) -> None:
            return None

    class FakeQueryProvider:
        def __init__(self, *_a, **_kw) -> None:
            self.n = 0

        def refresh_hot_queries(self, force: bool = False):
            return []

        def next_query(self, _custom=()):
            self.n += 1
            return f"自然测试词{self.n}"

    monkeypatch.setattr(orch_mod, "EdgeBrowserSession", FakeBrowser)
    monkeypatch.setattr(orch_mod, "QueryProvider", FakeQueryProvider)

    cooldown_sleeps: list[float] = []
    snaps = []
    notifies = []

    orch = RewardsOrchestrator(
        get_config=lambda: cfg,
        state_store=store,
        token_store=tok,
        logger=logging.getLogger("test_orch"),
        on_snapshot=lambda s: snaps.append(s.status),
        on_notify=lambda t, m: notifies.append((t, m)),
    )

    def fake_sleep(seconds: float, status=None, detail_prefix="", show_cooldown_timer=False):
        if status == "COOLDOWN":
            cooldown_sleeps.append(seconds)

    monkeypatch.setattr(orch, "_interruptible_sleep", fake_sleep)

    orch._run_safe()

    # Exactly 1 adaptive cooldown triggered between 5 and 8 minutes (300..480s)
    assert len(cooldown_sleeps) == 1
    assert 300 <= cooldown_sleeps[0] <= 480
    assert len(searches_done) == 4
    daily = store.get_daily_state()
    assert daily.completed is True
    assert daily.pc_points == 6
    assert "COMPLETED" in snaps
    assert any("完成" in t for t, _ in notifies)


def test_orchestrator_mobile_checkin_and_reads(tmp_path: Path, monkeypatch) -> None:
    from src.mobile_rewards import MobileProgress
    from src.orchestrator import RewardsOrchestrator
    import src.orchestrator as orch_mod

    store = StateStore(tmp_path / "mobile_orch.db")
    tok = TokenStore(tmp_path / "tok.bin")
    cfg = AppConfig(
        enable_pc_search=False,
        enable_daily_set=False,
        enable_desktop_rewards=False,
        enable_edge_browse_30min=False,
        enable_instant_win=False,
        enable_mobile_checkin=True,
        enable_mobile_read=True,
        mobile_read_target_count=3,
        read_delay_min_sec=1,
        read_delay_max_sec=1,
    )

    state_holder = {"checkin": False, "read_pts": 0, "reads": 0}

    class FakeMobileClient:
        def __init__(self, *_a, **_kw) -> None:
            pass

        def has_token(self) -> bool:
            return True

        def get_progress(self) -> MobileProgress:
            return MobileProgress(
                balance=5000,
                country="CN",
                checkin_done=state_holder["checkin"],
                checkin_streak=2,
                read_points=state_holder["read_pts"],
                read_max_points=9,
                read_points_per_article=3,
                read_offer_id="ENUS_readarticle3_30points",
            )

        def perform_daily_checkin(self, country: str = "CN"):
            state_holder["checkin"] = True
            return True, 10

        def perform_single_read(self, offer_id: str = "", country: str = "CN"):
            state_holder["reads"] += 1
            state_holder["read_pts"] += 3
            return True, 3

    monkeypatch.setattr(orch_mod, "MobileRewardsClient", FakeMobileClient)

    orch = RewardsOrchestrator(
        get_config=lambda: cfg,
        state_store=store,
        token_store=tok,
        logger=logging.getLogger("test_mobile_orch"),
        on_snapshot=lambda _s: None,
        on_notify=lambda _t, _m: None,
    )
    monkeypatch.setattr(orch, "_interruptible_sleep", lambda *_a, **_kw: None)

    orch._run_safe()

    assert state_holder["checkin"] is True
    assert state_holder["reads"] == 3
    daily = store.get_daily_state()
    assert daily.completed is True
    assert daily.mobile_checkin_done is True
    assert daily.mobile_read_count == 3
    assert daily.mobile_read_points == 9


def test_native_tray_icon_and_profile_cache_pruning(tmp_path: Path) -> None:
    from src.pc_search import prune_edge_profile_cache
    from src.win_tray import build_tray_icon_dib, create_native_hicon

    dib = build_tray_icon_dib(32)
    assert len(dib) == 40 + (32 * 32 * 4) + (32 * 4)
    hicon = create_native_hicon()
    assert hicon

    # Verify cache pruning deletes Cache/BrowserMetrics while keeping Network/Cookies intact
    prof = tmp_path / "edge_profile"
    (prof / "BrowserMetrics").mkdir(parents=True)
    (prof / "BrowserMetrics" / "metrics.pma").write_bytes(b"x" * 2048)
    (prof / "component_crx_cache").mkdir(parents=True)
    (prof / "component_crx_cache" / "crx.bin").write_bytes(b"c" * 4096)
    (prof / "ProvenanceData").mkdir(parents=True)
    (prof / "ProvenanceData" / "model.bin").write_bytes(b"m" * 4096)
    (prof / "Default" / "Cache").mkdir(parents=True)
    (prof / "Default" / "Cache" / "data_0").write_bytes(b"y" * 4096)
    (prof / "Default" / "Network").mkdir(parents=True)
    cookies_file = prof / "Default" / "Network" / "Cookies"
    cookies_file.write_bytes(b"cookie-data")

    freed = prune_edge_profile_cache(prof)
    assert freed >= 14336
    assert not (prof / "BrowserMetrics").exists()
    assert not (prof / "component_crx_cache").exists()
    assert not (prof / "ProvenanceData").exists()
    assert not (prof / "Default" / "Cache").exists()
    assert cookies_file.is_file()
    assert cookies_file.read_bytes() == b"cookie-data"

    assert "--disable-component-update" in build_edge_launch_args()
    assert "--disable-extensions" in build_edge_launch_args()


def test_config_time_normalization_and_captcha_false_positive_guard() -> None:
    from src.exceptions import HumanVerificationRequiredError
    from src.pc_search import EdgeBrowserSession

    cfg = AppConfig(schedule_window_start="9:5", schedule_window_end="invalid")
    cfg.validate()
    assert cfg.schedule_window_start == "09:05"
    assert cfg.schedule_window_end == "11:30"

    sess = EdgeBrowserSession(cfg, logging.getLogger("test_guard"))

    class FakePageNormalSerp:
        def get_url(self) -> str:
            return "https://cn.bing.com/search?q=cloudflare+turnstile+captcha"

        def evaluate(self, _expr: str, **_kw):
            return {
                "hasNormalBing": True,
                "hasCaptchaWidget": False,
                "title": "cloudflare turnstile captcha - 搜索",
                "text": "cloudflare turnstile captcha 人机验证技术介绍",
            }

    # Normal SERP mentioning 'captcha' / '人机验证' must NOT false-trigger pause
    sess.check_page_health(FakePageNormalSerp())  # type: ignore[arg-type]

    class FakePageRealInterstitial:
        def get_url(self) -> str:
            return "https://cn.bing.com/challenge"

        def evaluate(self, _expr: str, **_kw):
            return {
                "hasNormalBing": False,
                "hasCaptchaWidget": False,
                "title": "Verify you are human",
                "text": "Please verify you are human to continue",
            }

    import pytest

    with pytest.raises(HumanVerificationRequiredError):
        sess.check_page_health(FakePageRealInterstitial())  # type: ignore[arg-type]


def test_log_center_helpers_and_daily_history(tmp_path: Path) -> None:
    from src.logging_setup import export_log_lines, list_log_files, read_and_filter_log

    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    main_log = log_dir / "bing_rewards.log"
    backup_log = log_dir / "bing_rewards.log.1"
    backup_log.write_text("2026-12-08 10:00:00 [INFO] 旧日志记录\n", encoding="utf-8")
    main_log.write_text(
        "\n".join(
            [
                "2026-12-09 09:00:01 [INFO] 执行 PC 搜索 #1：苏州园林",
                "2026-12-09 09:05:00 [WARNING] 连续 2 次未加分，进入冷却",
                "2026-12-09 09:10:00 [ERROR] 网络连接超时",
                "Traceback (most recent call last):",
                "  File 'test.py', line 1, in <module>",
                "TimeoutError: timed out",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    files = list_log_files(log_dir)
    assert [p.name for p in files] == ["bing_rewards.log", "bing_rewards.log.1"]

    all_lines = read_and_filter_log(main_log, level="ALL")
    assert len(all_lines) == 6

    err_lines = read_and_filter_log(main_log, level="ERROR")
    assert len(err_lines) == 4
    assert all(lv == "ERROR" for lv, _ in err_lines)
    assert any("TimeoutError" in ln for _, ln in err_lines)

    kw_lines = read_and_filter_log(main_log, level="ALL", keyword="苏州")
    assert len(kw_lines) == 1 and "苏州园林" in kw_lines[0][1]

    exported = tmp_path / "out.log"
    export_log_lines(err_lines, exported)
    assert "TimeoutError" in exported.read_text(encoding="utf-8")

    st = StateStore(tmp_path / "hist.db")
    d1 = st.get_daily_state("2026-12-08")
    d1.completed = True
    d1.pc_points = 60
    st.save_daily_state(d1)
    d2 = st.get_daily_state("2026-12-09")
    d2.pc_points = 30
    st.save_daily_state(d2)
    rows = st.list_daily_states(limit=30)
    assert [r.day for r in rows] == ["2026-12-09", "2026-12-08"]
    assert rows[1].completed is True


def test_bing_search_url_guard_and_zero_point_checkin_verification(tmp_path: Path, monkeypatch) -> None:
    from src.mobile_rewards import MobileProgress
    from src.orchestrator import RewardsOrchestrator
    from src.pc_search import is_bing_search_url
    import src.orchestrator as orch_mod

    # Ensure rewards.bing.com and panelflyout are NOT treated as valid Bing search pages
    assert is_bing_search_url("https://cn.bing.com/") is True
    assert is_bing_search_url("https://cn.bing.com/search?q=test") is True
    assert is_bing_search_url("https://www.bing.com/search?q=test") is True
    assert is_bing_search_url("https://rewards.bing.com/") is False
    assert is_bing_search_url("https://rewards.bing.com/about") is False
    assert is_bing_search_url("https://cn.bing.com/rewards/panelflyout?channel=bingflyout") is False
    assert is_bing_search_url("about:blank") is False

    # Ensure HTTP 200 + 0 points with server checkin_done=False does NOT falsely mark check-in done
    store = StateStore(tmp_path / "zero_ci.db")
    tok = TokenStore(tmp_path / "tok.bin")
    cfg = AppConfig(
        enable_pc_search=False,
        enable_daily_set=False,
        enable_desktop_rewards=False,
        enable_edge_browse_30min=False,
        enable_instant_win=False,
        enable_mobile_checkin=True,
        enable_mobile_read=False,
    )

    class FakeZeroCheckinClient:
        def __init__(self, *_a, **_kw) -> None:
            pass

        def has_token(self) -> bool:
            return True

        def get_progress(self) -> MobileProgress:
            return MobileProgress(balance=1000, country="CN", checkin_done=False)

        def perform_daily_checkin(self, country: str = "CN"):
            return True, 0

    monkeypatch.setattr(orch_mod, "MobileRewardsClient", FakeZeroCheckinClient)
    orch = RewardsOrchestrator(
        get_config=lambda: cfg,
        state_store=store,
        token_store=tok,
        logger=logging.getLogger("test_zero_ci"),
        on_snapshot=lambda _s: None,
        on_notify=lambda _t, _m: None,
    )
    monkeypatch.setattr(orch, "_interruptible_sleep", lambda *_a, **_kw: None)
    orch._run_safe()

    daily = store.get_daily_state()
    assert daily.mobile_checkin_done is False
    assert daily.completed is False


def test_cdp_enter_key_sends_keydown_with_cr() -> None:
    from src.cdp_client import CDPPageClient

    sent: list[tuple[str, dict]] = []

    class DummyPage(CDPPageClient):
        def __init__(self) -> None:
            self._closed = False

        def send(self, method: str, params=None, timeout: float = 20.0):
            sent.append((method, dict(params or {})))
            return {}

    p = DummyPage()
    p.press_key("Enter", "Enter", 13)
    assert len(sent) == 2
    assert sent[0][1]["type"] == "keyDown"
    assert sent[0][1]["text"] == "\r"
    assert sent[0][1]["unmodifiedText"] == "\r"
    assert sent[1][1]["type"] == "keyUp"

    sent.clear()
    p.press_key("Backspace", "Backspace", 8)
    assert sent[0][1]["type"] == "rawKeyDown"
    assert "text" not in sent[0][1]


def test_more_activities_parsing_and_state_persistence(tmp_path: Path) -> None:
    sample = {
        "response": {
            "balance": 2000,
            "country": "cn",
            "promotions": [
                {
                    "name": "Gamification_DailySet_ZHCN_20261210_Child1",
                    "attributes": {
                        "daily_set_date": "12/10/2026",
                        "offerid": "Gamification_DailySet_ZHCN_20261210_Child1",
                        "title": "即将举行的体育赛事",
                        "type": "urlreward",
                        "progress": "10",
                        "max": "10",
                        "complete": "True",
                        "destination": "https://www.bing.com/search?q=sports",
                    },
                },
                {
                    "name": "ZHstar_Rewards_DailyGlobalOffer_Evergreen_Thursday",
                    "attributes": {
                        "offerid": "ZHstar_Rewards_DailyGlobalOffer_Evergreen_Thursday",
                        "title": "周中拼图",
                        "type": "urlreward",
                        "progress": "0",
                        "max": "5",
                        "complete": "False",
                        "destination": "https://www.bing.com/spotlight/imagepuzzle?form=ML2BF0",
                    },
                },
                {
                    "name": "ZHstar_Rewards_DailyGlobalOffer_Evergreen_Tuesday",
                    "attributes": {
                        "offerid": "ZHstar_Rewards_DailyGlobalOffer_Evergreen_Tuesday",
                        "title": "你是否知道答案？",
                        "type": "urlreward",
                        "progress": "5",
                        "max": "5",
                        "complete": "True",
                        "destination": "https://www.bing.com/search?q=Bing%20Homepage%20quiz",
                    },
                },
                # Should be ignored: hidden / 0-point / referral / store
                {
                    "name": "Hidden_Url_Offer",
                    "attributes": {
                        "offerid": "Hidden_Url_Offer",
                        "type": "urlreward",
                        "hidden": "True",
                        "max": "5",
                        "destination": "https://www.bing.com/",
                    },
                },
                {
                    "name": "Refer_Promo",
                    "attributes": {
                        "offerid": "Refer_Promo",
                        "type": "urlreward",
                        "max": "100",
                        "destination": "https://rewards.bing.com/referandearn",
                    },
                },
                {
                    "name": "Zero_Point_Ad",
                    "attributes": {
                        "offerid": "Zero_Point_Ad",
                        "type": "urlreward",
                        "max": "0",
                        "destination": "https://www.bing.com/search?q=epl",
                    },
                },
            ],
        }
    }

    prog = parse_dapi_me_progress(sample, today_yyyymmdd="20261210")
    assert prog.daily_set_total_count == 1
    assert prog.more_activities_total_count == 2
    assert prog.more_activities_done_count == 1
    assert prog.more_activities_points == 5
    assert prog.more_activities_max_points == 10
    assert [c.title for c in prog.more_activity_cards] == ["周中拼图", "你是否知道答案？"]

    # Verify StateStore persists more_act_* cleanly
    st = StateStore(tmp_path / "more.db")
    d = st.get_daily_state("2026-12-10")
    d.more_act_done = 2
    d.more_act_total = 3
    d.more_act_points = 10
    d.more_act_max_points = 15
    st.save_daily_state(d)
    loaded = st.get_daily_state("2026-12-10")
    assert (loaded.more_act_done, loaded.more_act_total, loaded.more_act_points, loaded.more_act_max_points) == (
        2,
        3,
        10,
        15,
    )


def test_mobile_checkin_streak_active_not_confused_with_today_done() -> None:
    """hva_dailystreaks_mobile_progress=True from previous day must NOT mark today checked in."""
    sample = {
        "response": {
            "balance": 4100,
            "country": "cn",
            "counters": {
                "DailyCheckIn_Sapphire20261210": "1;0;5;0;2026-12-10T02:52:31+00:00;2026-12-10T02:52:31+00:00;2026-12-10T02:52:31+00:00;1"
            },
            "promotions": [
                {
                    "name": "level_info",
                    "attributes": {
                        "hva_dailystreaks_mobile_days": "1",
                        "hva_dailystreaks_mobile_progress": "True",
                    },
                }
            ],
        }
    }
    prog = parse_dapi_me_progress(sample, today_yyyymmdd="20261211")
    assert prog.checkin_done is False
    assert prog.checkin_streak == 1


def test_tray_taskbar_recreate_and_wakeup_handlers(monkeypatch) -> None:
    import src.win_tray as wt

    shown: list[bool] = []
    tray = wt.WindowsTrayIcon(
        title="Test",
        on_show=lambda: shown.append(True),
        on_start=lambda: None,
        on_pause=lambda: None,
        on_exit=lambda: None,
    )
    tray._hwnd = 12345
    tray._hicon = 67890
    tray._icon_added = True

    calls: list[int] = []
    monkeypatch.setattr(wt._shell32, "Shell_NotifyIconW", lambda op, _nid: calls.append(op) or True)
    monkeypatch.setattr(wt._user32, "KillTimer", lambda *_a: True)

    assert tray._wndproc(12345, wt.WM_TASKBARCREATED, 0, 0) == 0
    assert calls == [wt.NIM_ADD]
    assert tray._wndproc(12345, wt.WM_SHOW_EXISTING_APP, 0, 0) == 0
    assert shown == [True]


def test_app_boot_trace_and_fatal_reporting(tmp_path: Path, monkeypatch) -> None:
    import app as app_mod

    log_dir = tmp_path / "logs"
    trace_log = log_dir / "startup_trace.log"
    err_log = log_dir / "startup_error.log"
    marker = log_dir / ".boot_ok"

    monkeypatch.setattr(app_mod, "LOGS_DIR", log_dir)
    monkeypatch.setattr(app_mod, "STARTUP_TRACE_LOG", trace_log)
    monkeypatch.setattr(app_mod, "STARTUP_ERROR_LOG", err_log)
    monkeypatch.setattr(app_mod, "BOOT_OK_MARKER", marker)
    monkeypatch.setattr(app_mod, "_show_fatal_box", lambda *_a: None)

    app_mod._mark_boot_entered()
    assert marker.is_file()

    try:
        raise RuntimeError("boom_boot")
    except RuntimeError as exc:
        app_mod._report_fatal_exception("测试阶段", exc)

    assert "boom_boot" in trace_log.read_text(encoding="utf-8")
    assert "RuntimeError: boom_boot" in err_log.read_text(encoding="utf-8")


def test_oauth_url_fragment_and_error_extraction() -> None:
    from src.mobile_rewards import extract_oauth_code_from_url, extract_oauth_error_from_url

    assert extract_oauth_code_from_url("https://login.live.com/oauth20_desktop.srf#code=M.C501_frag&lc=2052") == "M.C501_frag"
    assert (
        extract_oauth_error_from_url(
            "https://login.live.com/oauth20_desktop.srf?error=access_denied&error_description=User+cancelled"
        )
        == "access_denied: User cancelled"
    )
    assert extract_oauth_error_from_url("https://login.live.com/oauth20_desktop.srf?code=abc") is None


def test_startup_session_window_logger_and_masking(tmp_path: Path, monkeypatch) -> None:
    import time as time_mod
    from src.logging_setup import list_log_files, read_and_filter_log, setup_logging
    from src.pc_search import mask_oauth_url

    assert (
        mask_oauth_url("https://login.live.com/oauth20_desktop.srf?code=SECRET_CODE&lc=2052")
        == "https://login.live.com/oauth20_desktop.srf?code=***&lc=2052"
    )
    assert (
        mask_oauth_url("https://login.live.com/oauth20_desktop.srf#access_token=TOK123&expires_in=3600")
        == "https://login.live.com/oauth20_desktop.srf#access_token=***&expires_in=3600"
    )

    log_dir = tmp_path / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    main_log = log_dir / "bing_rewards.log"
    first_diag = log_dir / "first_run_diag.log"

    ui_lines: list[tuple[str, str]] = []
    # 1st launch (first_run_diag.log does not exist): records DEBUG inside 0.05s window + WARNING after
    logger = setup_logging(
        log_path=main_log,
        ui_callback=lambda lv, ln: ui_lines.append((lv, ln)),
        session_window_seconds=0.05,
    )
    logger.debug("dbg_inside_window")
    logger.info("info_inside_window")
    time_mod.sleep(0.08)
    logger.debug("dbg_after_window")
    logger.warning("warn_after_window")
    for h in list(logger.handlers):
        logger.removeHandler(h)
        h.close()

    latest_text = first_diag.read_text(encoding="utf-8")
    assert "dbg_inside_window" in latest_text
    assert "info_inside_window" in latest_text
    assert "dbg_after_window" not in latest_text
    assert "warn_after_window" in latest_text

    # 2nd launch (first_run_diag.log already exists): skips detailed session logging & preserves first-run file
    logger2 = setup_logging(
        log_path=main_log,
        ui_callback=lambda lv, ln: ui_lines.append((lv, ln)),
        session_window_seconds=60.0,
    )
    logger2.debug("dbg_second_run_should_skip")
    logger2.info("info_second_run")
    for h in list(logger2.handlers):
        logger2.removeHandler(h)
        h.close()

    assert "dbg_second_run_should_skip" not in first_diag.read_text(encoding="utf-8")
    assert "info_second_run" not in first_diag.read_text(encoding="utf-8")

    # Main bing_rewards.log & UI callback remain clean INFO+ only
    main_text = main_log.read_text(encoding="utf-8")
    assert "dbg_inside_window" not in main_text
    assert "info_inside_window" in main_text
    assert "info_second_run" in main_text
    assert all(lv != "DEBUG" for lv, _ in ui_lines)

    listed_names = [p.name for p in list_log_files(log_dir)]
    assert listed_names == ["bing_rewards.log", "first_run_diag.log"]
    assert any("dbg_inside_window" in ln for _, ln in read_and_filter_log(first_diag, level="DEBUG"))


def test_open_new_tab_uses_background_create_target_when_minimized(monkeypatch) -> None:
    from src.pc_search import EdgeBrowserSession
    import src.pc_search as pc_mod

    sent_cmds: list[tuple[str, dict]] = []

    class FakePage:
        is_closed = False
        target_id = "main_tid"

        def send(self, method, params=None, timeout=5.0):
            sent_cmds.append((method, params or {}))
            if method == "Target.createTarget":
                return {"targetId": "bg_tid_1"}
            return {}

    class FakeTabClient:
        def __init__(self, ws_url, target_id=""):
            self.ws_url = ws_url
            self.target_id = target_id
            self.domains_enabled = False

        def enable_domains(self):
            self.domains_enabled = True

        def close(self):
            pass

    monkeypatch.setattr(pc_mod, "CDPPageClient", FakeTabClient)
    sess = EdgeBrowserSession(
        AppConfig(edge_window_mode="minimized", enable_edge_browse_30min=False),
        logging.getLogger("test_bg"),
    )
    sess._debug_port = 55555
    sess._page = FakePage()
    monkeypatch.setattr(
        sess,
        "_list_page_targets",
        lambda: [{"id": "bg_tid_1", "webSocketDebuggerUrl": "ws://127.0.0.1:55555/devtools/page/bg_tid_1"}],
    )

    tab = sess._open_new_tab("https://rewards.bing.com/")
    assert tab.target_id == "bg_tid_1"
    assert sent_cmds[0] == ("Target.createTarget", {"url": "https://rewards.bing.com/", "background": True})
    sess._close_tab(tab)
    assert sent_cmds[1] == ("Target.closeTarget", {"targetId": "bg_tid_1"})


def test_minimized_profile_preferences_and_launch_guards(tmp_path: Path) -> None:
    import json
    from src.pc_search import _MINIMIZED_SAME_TAB_GUARD_JS, _prepare_profile_preferences

    default_dir = tmp_path / "Default"
    default_dir.mkdir(parents=True)
    pref_path = default_dir / "Preferences"
    pref_path.write_text(
        json.dumps(
            {
                "profile": {"exit_type": "Crashed", "name": "Person 1"},
                "custom_keep": {"token": "ok"},
            }
        ),
        encoding="utf-8",
    )

    _prepare_profile_preferences(tmp_path)
    updated = json.loads(pref_path.read_text(encoding="utf-8"))
    assert updated["custom_keep"] == {"token": "ok"}
    assert updated["profile"]["name"] == "Person 1"
    assert updated["profile"]["exit_type"] == "Normal"
    assert updated["profile"]["exited_cleanly"] is True
    assert updated["profile"]["default_content_setting_values"]["notifications"] == 2
    assert updated["profile"]["default_content_setting_values"]["popups"] == 2
    assert updated["profile"]["default_content_setting_values"]["geolocation"] == 2
    assert updated["profile"]["default_content_setting_values"]["local_network_access"] == 2
    assert updated["browser"]["check_default_browser"] is False

    args = build_edge_launch_args(bypass_proxy=True, window_mode="minimized")
    assert "--window-position=-32000,-32000" in args
    assert "--start-minimized" in args
    assert "--disable-notifications" in args
    assert "--disable-session-crashed-bubble" in args
    assert "--hide-crash-restore-bubble" in args

    assert "capture: false" in _MINIMIZED_SAME_TAB_GUARD_JS
    assert "Notification.requestPermission" in _MINIMIZED_SAME_TAB_GUARD_JS
    assert "composedPath" in _MINIMIZED_SAME_TAB_GUARD_JS
    assert "__brAllowPopups" in _MINIMIZED_SAME_TAB_GUARD_JS


def test_http_request_retries_transient_timeout(monkeypatch) -> None:
    import urllib.request
    from src.http_client import http_request

    attempts = {"count": 0}

    class FakeResp:
        status = 200
        headers = {"Content-Type": "application/json"}

        def read(self) -> bytes:
            return b'{"ok": true}'

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    class FakeOpener:
        def open(self, _req, timeout=15.0):
            attempts["count"] += 1
            if attempts["count"] < 2:
                raise TimeoutError("The read operation timed out")
            return FakeResp()

    monkeypatch.setattr(urllib.request, "build_opener", lambda *_a: FakeOpener())
    resp = http_request("GET", "https://example.com/test", retries=2, retry_delay=0.0)
    assert attempts["count"] == 2
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}


def test_orchestrator_survives_mobile_read_timeouts(tmp_path: Path, monkeypatch) -> None:
    from src.mobile_rewards import MobileProgress
    from src.orchestrator import RewardsOrchestrator
    import src.orchestrator as orch_mod
    from src.pc_search import PcPointsProgress

    store = StateStore(tmp_path / "timeout_orch.db")
    tok = TokenStore(tmp_path / "tok.bin")
    cfg = AppConfig(
        enable_pc_search=True,
        enable_daily_set=False,
        enable_more_activities=False,
        enable_desktop_rewards=False,
        enable_edge_browse_30min=False,
        enable_instant_win=False,
        enable_mobile_checkin=False,
        enable_mobile_read=True,
        pc_target_points_override=3,
        mobile_read_target_count=2,
        read_delay_min_sec=1,
        read_delay_max_sec=1,
    )

    pc_ran = {"done": False}

    class TimeoutMobileClient:
        def __init__(self, *_a, **_kw) -> None:
            pass

        def has_token(self) -> bool:
            return True

        def get_progress(self) -> MobileProgress:
            return MobileProgress(
                balance=5000,
                country="CN",
                checkin_done=True,
                read_points=0,
                read_max_points=6,
                read_points_per_article=3,
                read_offer_id="ENUS_readarticle3_30points",
            )

        def perform_single_read(self, offer_id: str = "", country: str = "CN"):
            raise TimeoutError("The read operation timed out")

    class FakeBrowser:
        def __init__(self, *_a, **_kw) -> None:
            pass

        def start(self):
            return None

        def ensure_bing_logged_in(self) -> None:
            return None

        def fetch_pc_points_progress(self) -> PcPointsProgress:
            return PcPointsProgress(current_points=3, max_points=60, verified_from_api=True)

        def perform_human_search(self, query: str, **_kw) -> None:
            pc_ran["done"] = True

        def close(self) -> None:
            return None

    monkeypatch.setattr(orch_mod, "MobileRewardsClient", TimeoutMobileClient)
    monkeypatch.setattr(orch_mod, "EdgeBrowserSession", FakeBrowser)

    statuses: list[str] = []
    orch = RewardsOrchestrator(
        get_config=lambda: cfg,
        state_store=store,
        token_store=tok,
        logger=logging.getLogger("test_timeout_orch"),
        on_snapshot=lambda s: statuses.append(s.status),
        on_notify=lambda _t, _m: None,
    )
    monkeypatch.setattr(orch, "_interruptible_sleep", lambda *_a, **_kw: None)

    orch._run_safe()

    # Should NOT abort with ERROR; skips remaining reads after 3 consecutive timeouts and finishes PC phase
    assert "ERROR" not in statuses
    assert statuses[-1] == "IDLE"
    assert store.get_daily_state().pc_points == 3


def test_desktop_rewards_app_attribution_and_orchestrator_step(tmp_path: Path, monkeypatch) -> None:
    from src.orchestrator import RewardsOrchestrator
    import src.orchestrator as orch_mod
    from src.pc_search import (
        BING_CN_URL,
        DESKTOP_APP_SOURCE_HEADER,
        DESKTOP_APP_UA_SUFFIX,
        EdgeBrowserSession,
        REWARDS_EARN_URL,
    )

    sent: list[tuple[str, dict]] = []
    navigated: list[str] = []

    class FakePage:
        is_closed = False
        target_id = "main_tid"

        def evaluate(self, expr: str, timeout: float = 5.0):
            if "navigator.userAgent" in expr:
                return "Mozilla/5.0 Edg/131.0.0.0"
            if "/earn/quest/" in expr:
                return {
                    "quests": [{"href": "https://rewards.bing.com/earn/quest/test_q", "title": "桌面每周"}],
                    "earnCards": [{"href": "https://www.bing.com/search?q=art&form=ML2W4J", "title": "塞尚的艺术 15"}],
                }
            if "奖励应用专属" in expr:
                return [{"title": "测试子项", "href": "https://www.bing.com/search?q=sub", "ctext": "10 分"}]
            return True

        def send(self, method: str, params=None, timeout: float = 5.0):
            sent.append((method, params or {}))
            return {}

        def navigate(self, url: str, wait_ready_timeout: float = 20.0):
            navigated.append(url)

        def get_url(self) -> str:
            return navigated[-1] if navigated else REWARDS_EARN_URL

        def mouse_click(self, _x: float, _y: float):
            return None

    sess = EdgeBrowserSession(AppConfig(edge_window_mode="normal"), logging.getLogger("test_desk"))
    sess._page = FakePage()
    monkeypatch.setattr(sess, "_sleep_checked", lambda *_a, **_kw: None)
    monkeypatch.setattr(sess, "check_page_health", lambda *_a, **_kw: None)
    monkeypatch.setattr(sess, "_list_page_targets", lambda: [{"id": "main_tid"}])
    monkeypatch.setattr(sess, "_dwell_after_click_and_guard", lambda *_a, **_kw: None)

    # First call uses fake page.evaluate returning list[pos] when locating/centering
    monkeypatch.setattr(
        sess,
        "_click_located_control_and_dwell",
        lambda *_a, **_kw: True,
    )
    count = sess.complete_desktop_rewards_tasks()
    assert count == 2
    assert any(
        m == "Emulation.setUserAgentOverride" and DESKTOP_APP_UA_SUFFIX in p.get("userAgent", "")
        for m, p in sent
    )
    assert (
        "Network.setExtraHTTPHeaders",
        {"headers": {"X-Rewards-Source": DESKTOP_APP_SOURCE_HEADER}},
    ) in sent
    # Must clean up UA, extra header, and return to cn.bing.com in finally
    assert ("Emulation.setUserAgentOverride", {"userAgent": "Mozilla/5.0 Edg/131.0.0.0"}) in sent
    assert ("Network.setExtraHTTPHeaders", {"headers": {}}) in sent
    assert navigated[-1] == BING_CN_URL

    # Orchestrator marks desktop_rewards_done in StateStore cleanly
    store = StateStore(tmp_path / "desk_orch.db")
    tok = TokenStore(tmp_path / "tok.bin")
    cfg = AppConfig(
        enable_pc_search=False,
        enable_daily_set=False,
        enable_more_activities=False,
        enable_desktop_rewards=True,
        enable_edge_browse_30min=False,
        enable_instant_win=False,
        enable_mobile_checkin=False,
        enable_mobile_read=False,
    )
    desk_calls = {"n": 0}

    class FakeDesktopBrowser:
        def __init__(self, *_a, **_kw) -> None:
            pass

        def start(self):
            return None

        def ensure_bing_logged_in(self) -> None:
            return None

        def complete_desktop_rewards_tasks(self, **_kw) -> int:
            desk_calls["n"] += 1
            return 1

        def close(self) -> None:
            return None

    monkeypatch.setattr(orch_mod, "EdgeBrowserSession", FakeDesktopBrowser)
    orch = RewardsOrchestrator(
        get_config=lambda: cfg,
        state_store=store,
        token_store=tok,
        logger=logging.getLogger("test_desk_orch"),
        on_snapshot=lambda _s: None,
        on_notify=lambda _t, _m: None,
    )
    orch._run_safe()
    assert desk_calls["n"] == 1
    assert store.get_daily_state().desktop_rewards_done is True
    assert store.get_daily_state().completed is True


def test_scheduler_respects_catchup_disabled_after_window_and_atomic_fields(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "sched_nocatchup.db")
    cfg = AppConfig(
        schedule_enabled=True,
        schedule_window_start="09:00",
        schedule_window_end="11:30",
        schedule_catchup_enabled=False,
    )
    triggered: list[bool] = []
    texts: list[str] = []
    sched = DailyScheduler(
        get_config=lambda: cfg,
        state_store=store,
        is_busy=lambda: False,
        trigger_run=lambda: triggered.append(True),
        on_schedule_update=lambda s: texts.append(s),
        logger=logging.getLogger("test_sched_nc"),
    )

    # Booting at 14:00 with catchup disabled MUST NOT fall through to Case 2 and trigger
    assert sched.check_once(now=datetime(2026, 12, 19, 14, 0, 0)) is False
    assert triggered == []
    assert any("已过今日窗口" in x for x in texts)

    # Atomic field update must not clobber unrelated columns
    store.update_daily_fields("2026-12-19", pc_points=42, pc_searches_done=14)
    store.update_daily_fields("2026-12-19", completed=True)
    st = store.get_daily_state("2026-12-19")
    assert st.pc_points == 42
    assert st.pc_searches_done == 14
    assert st.completed is True

    # Completed day updates scheduler label on next check
    texts.clear()
    assert sched.check_once(now=datetime(2026, 12, 19, 14, 5, 0)) is False
    assert texts[-1] == "今日任务已完成"


def test_websocket_close_sends_close_frame() -> None:
    from src.cdp_client import LocalWebSocket

    sent_frames: list[bytes] = []

    class FakeSock:
        def __init__(self) -> None:
            self.closed = False

        def sendall(self, data: bytes) -> None:
            sent_frames.append(data)

        def close(self) -> None:
            self.closed = True

    ws = LocalWebSocket.__new__(LocalWebSocket)
    ws._sock = FakeSock()
    ws._buf = bytearray()
    ws._closed = False

    ws.close()
    assert ws._closed is True
    assert ws._sock.closed is True
    assert len(sent_frames) == 1
    # FIN(0x80) | CLOSE opcode(0x08) == 0x88
    assert sent_frames[0][0] == 0x88


def test_read_and_filter_log_keeps_older_matches_beyond_max_lines(tmp_path: Path) -> None:
    from src.logging_setup import read_and_filter_log

    log_path = tmp_path / "big.log"
    lines = ["2026-12-18 09:00:00 [ERROR] 较早的严重报错记录"]
    lines.extend(f"2026-12-19 10:00:{i % 60:02d} [INFO] 普通信息 #{i}" for i in range(250))
    log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    errors = read_and_filter_log(log_path, level="ERROR", max_lines=50)
    assert len(errors) == 1
    assert "较早的严重报错记录" in errors[0][1]

    kw = read_and_filter_log(log_path, level="ALL", keyword="严重报错", max_lines=50)
    assert len(kw) == 1


def test_clean_query_phrase_decimals_vertical_bar_and_no_midword_truncation() -> None:
    assert clean_query_phrase("日本发生7.2级强震") == "日本发生7.2级强震"
    assert clean_query_phrase("视频丨两股冷空气接踵而来") == "两股冷空气接踵而来"
    # Overlong clause with no fitting short sub-clause should be rejected instead of hard-sliced mid-word
    assert clean_query_phrase("央视快评丨坚持不懈用党的创新理论武装全党") is None


def test_mobile_rewards_null_activity_and_http_503_retry(tmp_path: Path, monkeypatch) -> None:
    import io
    import threading
    import urllib.error
    import urllib.request
    from src.http_client import HttpResponse, http_request
    from src.mobile_rewards import (
        CHECKIN_APP_ID,
        CHECKIN_CHANNEL,
        CHECKIN_MOBILE_UA,
        DAPI_ME_URL,
        DEFAULT_APP_ID,
        DEFAULT_MOBILE_CHANNEL,
        DEFAULT_MOBILE_UA,
        MobileRewardsClient,
    )
    import pytest

    # 0. All mobile DAPI requests share one unified fixed device profile (no cross-OS switching)
    assert DEFAULT_MOBILE_CHANNEL == CHECKIN_CHANNEL == "SAIOS"
    assert DEFAULT_APP_ID == CHECKIN_APP_ID
    assert DEFAULT_MOBILE_UA == CHECKIN_MOBILE_UA
    assert "channel=SAIOS" in DAPI_ME_URL

    # 1. perform_single_read handles {"response": {"activity": null}} without AttributeError
    tok = TokenStore(tmp_path / "tok.bin")
    client = MobileRewardsClient(tok, logging.getLogger("test_null_act"))
    monkeypatch.setattr(
        client,
        "_dapi_post_with_retry",
        lambda *_a, **_kw: HttpResponse(200, '{"response": {"activity": null}}', {}),
    )
    ok, pts = client.perform_single_read()
    assert (ok, pts) == (True, 0)

    # 2. http_request retries HTTP 503 and succeeds on retry
    attempts = {"n": 0}

    class FakeResp:
        status = 200
        headers = {"Content-Type": "application/json"}

        def read(self) -> bytes:
            return b'{"retried": true}'

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    class FakeOpener:
        def open(self, req, timeout=15.0):
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise urllib.error.HTTPError(
                    req.full_url, 503, "Service Unavailable", hdrs={}, fp=io.BytesIO(b"busy")
                )
            return FakeResp()

    monkeypatch.setattr(urllib.request, "build_opener", lambda *_a: FakeOpener())
    resp = http_request("GET", "https://example.com/api", retries=2, retry_delay=0.0)
    assert attempts["n"] == 2
    assert resp.status_code == 200

    # 3. Pre-set stop_event aborts immediately
    stop_ev = threading.Event()
    stop_ev.set()
    with pytest.raises(TimeoutError):
        http_request("GET", "https://example.com/api", retries=2, stop_event=stop_ev)


def test_orchestrator_else_timeout_desktop_unhydrated_and_overnight_refresh(tmp_path: Path, monkeypatch) -> None:
    import time as time_mod
    from src.mobile_rewards import MobileProgress
    from src.orchestrator import RewardsOrchestrator
    import src.orchestrator as orch_mod

    # 1. Mobile read else-branch get_progress() timeout must NOT abort daily run with ERROR
    store = StateStore(tmp_path / "else_to.db")
    tok = TokenStore(tmp_path / "tok.bin")
    cfg = AppConfig(
        enable_pc_search=False,
        enable_daily_set=False,
        enable_more_activities=False,
        enable_desktop_rewards=False,
        enable_edge_browse_30min=False,
        enable_instant_win=False,
        enable_mobile_checkin=False,
        enable_mobile_read=True,
        mobile_read_target_count=2,
        read_delay_min_sec=1,
        read_delay_max_sec=1,
    )
    calls = {"gp": 0}

    class ElseTimeoutClient:
        def __init__(self, *_a, **_kw) -> None:
            pass

        def has_token(self) -> bool:
            return True

        def get_progress(self) -> MobileProgress:
            calls["gp"] += 1
            if calls["gp"] == 1:
                return MobileProgress(balance=1000, read_points=0, read_max_points=6)
            raise TimeoutError("read verify timed out")

        def perform_single_read(self, **_kw):
            return False, 0

    monkeypatch.setattr(orch_mod, "MobileRewardsClient", ElseTimeoutClient)
    statuses: list[str] = []
    orch = RewardsOrchestrator(
        get_config=lambda: cfg,
        state_store=store,
        token_store=tok,
        logger=logging.getLogger("test_else_to"),
        on_snapshot=lambda s: statuses.append(s.status),
        on_notify=lambda _t, _m: None,
    )
    monkeypatch.setattr(orch, "_interruptible_sleep", lambda *_a, **_kw: None)
    orch._run_safe()
    assert "ERROR" not in statuses

    # 2. Unhydrated /earn page must NOT mark desktop_rewards_done=True
    store2 = StateStore(tmp_path / "desk_fail.db")
    cfg2 = AppConfig(
        enable_pc_search=False,
        enable_daily_set=False,
        enable_more_activities=False,
        enable_desktop_rewards=True,
        enable_edge_browse_30min=False,
        enable_instant_win=False,
        enable_mobile_checkin=False,
        enable_mobile_read=False,
    )

    class FailingDeskBrowser:
        last_desktop_rewards_ok = False

        def __init__(self, *_a, **_kw) -> None:
            pass

        def start(self):
            return None

        def ensure_bing_logged_in(self) -> None:
            return None

        def complete_desktop_rewards_tasks(self, **_kw) -> int:
            self.last_desktop_rewards_ok = False
            return 0

        def close(self) -> None:
            return None

    monkeypatch.setattr(orch_mod, "EdgeBrowserSession", FailingDeskBrowser)
    orch2 = RewardsOrchestrator(
        get_config=lambda: cfg2,
        state_store=store2,
        token_store=tok,
        logger=logging.getLogger("test_desk_fail"),
        on_snapshot=lambda _s: None,
        on_notify=lambda _t, _m: None,
    )
    orch2._run_safe()
    assert store2.get_daily_state().desktop_rewards_done is False
    assert store2.get_daily_state().completed is False

    # 3. Overnight refresh resets yesterday's COMPLETED status and pc_searches_done
    class NewDayClient:
        def __init__(self, *_a, **_kw) -> None:
            pass

        def has_token(self) -> bool:
            return True

        def get_progress(self) -> MobileProgress:
            return MobileProgress(balance=5000, pc_points=0, pc_max_points=60, checkin_done=False)

    monkeypatch.setattr(orch_mod, "MobileRewardsClient", NewDayClient)
    cfg3 = AppConfig(enable_pc_search=True, enable_desktop_rewards=False)
    store3 = StateStore(tmp_path / "overnight.db")
    snaps3 = []
    orch3 = RewardsOrchestrator(
        get_config=lambda: cfg3,
        state_store=store3,
        token_store=tok,
        logger=logging.getLogger("test_overnight"),
        on_snapshot=lambda s: snaps3.append(s),
        on_notify=lambda _t, _m: None,
    )
    orch3._snapshot.status = "COMPLETED"
    orch3._snapshot.pc_searches_done = 20
    orch3.refresh_mobile_status_async()
    for _ in range(40):
        if snaps3:
            break
        time_mod.sleep(0.05)
    assert snaps3
    assert snaps3[-1].status == "IDLE"
    assert snaps3[-1].pc_searches_done == 0


def test_config_corrupt_types_and_third_party_indexeddb_pruning(tmp_path: Path) -> None:
    from src.pc_search import prune_edge_profile_cache

    cfg_path = tmp_path / "bad_cfg.json"
    cfg_path.write_text('{"cooldown_min_minutes": "bad_int", "bypass_proxy": true}', encoding="utf-8")
    loaded = load_config(cfg_path)
    assert loaded.cooldown_min_minutes == 5
    assert loaded.bypass_proxy is True

    prof = tmp_path / "edge_profile"
    bing_idb = prof / "Default" / "IndexedDB" / "https_cn.bing.com_0.indexeddb.leveldb"
    sina_idb = prof / "Default" / "IndexedDB" / "https_finance.sina.cn_0.indexeddb.leveldb"
    bing_idb.mkdir(parents=True)
    sina_idb.mkdir(parents=True)
    (bing_idb / "CURRENT").write_bytes(b"bing-keep")
    (sina_idb / "000003.log").write_bytes(b"s" * 2048)

    freed = prune_edge_profile_cache(prof)
    assert freed >= 2048
    assert bing_idb.is_dir()
    assert not sina_idb.exists()


def test_desktop_quest_allows_rnoreward_param_and_avoids_cursor_pointer_match() -> None:
    import inspect
    from src.pc_search import EdgeBrowserSession

    quest_src = inspect.getsource(EdgeBrowserSession._complete_desktop_quest_page)
    discover_src = inspect.getsource(EdgeBrowserSession._discover_desktop_earn_items)
    # Weekly desktop quest links legitimately carry &rnoreward=1 (suppresses duplicate +3 search pts)
    assert "includes('rnoreward=1')" not in quest_src
    assert "includes('rnoreward=1')" not in discover_src
    # Must not use [class*="point"] which false-matches Tailwind cursor-pointer
    assert '[class*="point"' not in discover_src


def test_vbs_launcher_layout_and_exit_after_run_config_and_callback(tmp_path: Path) -> None:
    import logging
    from src.autostart import build_autostart_command
    from src.config import AppConfig, load_config, save_config
    from src.orchestrator import RewardsOrchestrator
    from src.paths import APP_DIR, APPLY_UPDATE_SCRIPT, DATA_DIR, LAUNCHER_PATH, LOG_DIR, PROJECT_ROOT
    from src.state_store import StateStore
    from src.token_store import TokenStore

    # 1. Single VBS launcher + README at project root, core files inside app/, no docs/ or unsigned .exe
    assert LAUNCHER_PATH == PROJECT_ROOT / "启动助手.vbs"
    assert LAUNCHER_PATH.is_file()
    assert (PROJECT_ROOT / "README.md").is_file()
    assert not (PROJECT_ROOT / "docs").exists()
    assert not (PROJECT_ROOT / "启动助手.exe").exists()
    assert not (PROJECT_ROOT / "启动助手(带控制台日志).bat").exists()
    assert not (PROJECT_ROOT / "启动助手(无黑框).vbs").exists()
    assert not (PROJECT_ROOT / "app.py").exists()
    assert APP_DIR == PROJECT_ROOT / "app"
    assert (APP_DIR / "app.py").is_file()
    assert APPLY_UPDATE_SCRIPT == APP_DIR / "apply_update.py" and APPLY_UPDATE_SCRIPT.is_file()
    assert DATA_DIR == PROJECT_ROOT / "data"
    assert LOG_DIR == PROJECT_ROOT / "logs"
    cmd = build_autostart_command()
    assert "wscript.exe" in cmd.lower() and "启动助手.vbs" in cmd

    # 2. exit_after_run & update config defaults & roundtrip
    from src.version import DEFAULT_UPDATE_MIRROR_URL

    cfg_path = tmp_path / "config.json"
    cfg = AppConfig()
    assert cfg.exit_after_run is False
    assert cfg.auto_check_update is True
    assert cfg.update_mirror_url == DEFAULT_UPDATE_MIRROR_URL
    cfg.exit_after_run = True
    cfg.auto_check_update = False
    cfg.update_mirror_url = "https://gh-proxy.com/"
    save_config(cfg, cfg_path)
    loaded = load_config(cfg_path)
    assert loaded.exit_after_run is True
    assert loaded.auto_check_update is False
    assert loaded.update_mirror_url == "https://gh-proxy.com/"

    # 3. on_run_completed fires only when a run finishes with COMPLETED (not on cancel)
    store = StateStore(tmp_path / "state.db")
    tokens = TokenStore(tmp_path / "token.bin")
    logger = logging.getLogger("test_exit_after_run")
    events: list[str] = []

    run_cfg = AppConfig(
        enable_pc_search=False,
        enable_daily_set=False,
        enable_more_activities=False,
        enable_desktop_rewards=False,
        enable_edge_browse_30min=False,
        enable_instant_win=False,
        enable_mobile_checkin=False,
        enable_mobile_read=False,
        exit_after_run=True,
    )
    orch = RewardsOrchestrator(
        get_config=lambda: run_cfg,
        state_store=store,
        token_store=tokens,
        logger=logger,
        on_snapshot=lambda snap: events.append(f"snap:{snap.status}"),
        on_notify=lambda _t, _m: None,
        on_run_completed=lambda: events.append("run_completed"),
    )
    orch._run_safe()
    assert "snap:COMPLETED" in events
    assert events[-1] == "run_completed"

    # Cancelled run must NOT trigger on_run_completed
    events.clear()
    orch._stop_event.set()
    orch._run_safe()
    assert "run_completed" not in events


def test_updater_validation_bundle_and_pure_python_hot_update_and_rollback(tmp_path: Path) -> None:
    import hashlib
    import os
    import shutil
    import subprocess
    import zipfile
    from make_release_bundle import build_source_bundle
    from src.paths import APPLY_UPDATE_SCRIPT, PROJECT_ROOT
    from src.updater import (
        UpdateError,
        _classify_mirror_or_proxy,
        _parse_sha256sums,
        is_newer_version,
        parse_version,
        validate_source_bundle_zip,
    )

    # 1. Version parsing & comparison
    assert parse_version("v1.2.10") == (1, 2, 10)
    assert is_newer_version("1.0.1", "1.0.0") is True
    assert is_newer_version("v1.10.0", "1.2.0") is True
    assert is_newer_version("1.0.0", "1.0.0") is False
    assert is_newer_version("0.9.9", "1.0.0") is False

    # 2. Mirror vs local proxy classification & sha256sums parsing
    assert _classify_mirror_or_proxy("http://127.0.0.1:7890") == ("http://127.0.0.1:7890", "")
    assert _classify_mirror_or_proxy("127.0.0.1:7890") == ("http://127.0.0.1:7890", "")
    assert _classify_mirror_or_proxy("https://gh-proxy.com/") == ("", "https://gh-proxy.com")
    fake_sha = "a" * 64
    assert _parse_sha256sums(f"{fake_sha}  bing-rewards-src-v1.0.1.zip\n", "bing-rewards-src-v1.0.1.zip") == fake_sha

    # 3. Build real source bundle (~80 KB) and validate it passes allowlist
    bundle_zip, _bundle_sha = build_source_bundle(PROJECT_ROOT, tmp_path / "dist", "1.0.1")
    assert bundle_zip.is_file()
    assert bundle_zip.stat().st_size < 512 * 1024  # lightweight source bundle
    members = validate_source_bundle_zip(bundle_zip)
    assert "app/app.py" in members and "app/src/version.py" in members and "README.md" in members
    assert not any(m.startswith("data/") or m.startswith("logs/") or "runtime/" in m for m in members)

    # 4. Security: reject zip touching data/ or path traversal
    for bad_name in ("../evil.py", "data/config.json", "evil.exe", "app/runtime/python/evil.dll"):
        bad_zip = tmp_path / f"bad_{abs(hash(bad_name))}.zip"
        with zipfile.ZipFile(bad_zip, "w") as zf:
            zf.writestr("app/app.py", "pass\n")
            zf.writestr("app/src/version.py", 'APP_VERSION = "1.0.1"\n')
            zf.writestr(bad_name, "malicious")
        try:
            validate_source_bundle_zip(bad_zip)
            raise AssertionError(f"Expected UpdateError for {bad_name}")
        except UpdateError:
            pass

    # 5. End-to-end test of pure-Python app/apply_update.py (success + auto-rollback)
    sandbox = tmp_path / "sandbox"
    (sandbox / "app" / "src").mkdir(parents=True)
    (sandbox / "data" / "updates").mkdir(parents=True)
    shutil.copy2(APPLY_UPDATE_SCRIPT, sandbox / "app" / "apply_update.py")

    # Existing personal data must remain untouched
    user_cfg = sandbox / "data" / "config.json"
    user_cfg.write_text('{"keep_me": true}', encoding="utf-8")

    v1_code = (
        "from pathlib import Path\n"
        "root = Path(__file__).resolve().parent.parent\n"
        "(root / 'logs').mkdir(exist_ok=True)\n"
        "(root / 'logs' / '.boot_ok').write_text('v1', encoding='utf-8')\n"
        "(root / 'data' / 'ran_version.txt').write_text('1.0.0', encoding='utf-8')\n"
    )
    (sandbox / "app" / "app.py").write_text(v1_code, encoding="utf-8")
    (sandbox / "app" / "src" / "version.py").write_text('APP_VERSION = "1.0.0"\n', encoding="utf-8")

    # 5a. Valid update v2 -> succeeds, preserves data/config.json, writes last_updated.txt
    v2_code = v1_code.replace("'1.0.0'", "'2.0.0'")
    v2_zip = sandbox / "data" / "updates" / "staged.zip"
    with zipfile.ZipFile(v2_zip, "w") as zf:
        zf.writestr("app/app.py", v2_code)
        zf.writestr("app/src/version.py", 'APP_VERSION = "2.0.0"\n')
    v2_sha = hashlib.sha256(v2_zip.read_bytes()).hexdigest()
    (sandbox / "data" / "updates" / "pending.txt").write_text(
        f"zip={v2_zip}\nsha256={v2_sha}\nversion=2.0.0\nargs=\n",
        encoding="utf-8",
    )
    env = dict(os.environ)
    env["BING_LAUNCHER_NO_UI"] = "1"
    res = subprocess.run(
        [sys.executable, "-s", str(sandbox / "app" / "apply_update.py"), "0"],
        cwd=str(sandbox),
        env=env,
        timeout=20,
        check=False,
    )
    assert res.returncode == 0
    assert (sandbox / "data" / "ran_version.txt").read_text(encoding="utf-8").strip() == "2.0.0"
    assert (sandbox / "data" / "updates" / "last_updated.txt").read_text(encoding="utf-8").strip() == "2.0.0"
    assert user_cfg.read_text(encoding="utf-8") == '{"keep_me": true}'
    assert not (sandbox / "data" / "updates" / "pending.txt").exists()

    # 5b. Broken update v3 (crashes immediately without .boot_ok) -> auto-rolls back to v2!
    v3_zip = sandbox / "data" / "updates" / "staged.zip"
    with zipfile.ZipFile(v3_zip, "w") as zf:
        zf.writestr("app/app.py", "raise RuntimeError('broken v3 update')\n")
        zf.writestr("app/src/version.py", 'APP_VERSION = "3.0.0"\n')
    v3_sha = hashlib.sha256(v3_zip.read_bytes()).hexdigest()
    (sandbox / "data" / "updates" / "pending.txt").write_text(
        f"zip={v3_zip}\nsha256={v3_sha}\nversion=3.0.0\nargs=\n",
        encoding="utf-8",
    )
    res_rb = subprocess.run(
        [sys.executable, "-s", str(sandbox / "app" / "apply_update.py"), "0"],
        cwd=str(sandbox),
        env=env,
        timeout=25,
        check=False,
    )
    assert res_rb.returncode == 0
    assert 'APP_VERSION = "2.0.0"' in (sandbox / "app" / "src" / "version.py").read_text(encoding="utf-8")
    assert (sandbox / "data" / "ran_version.txt").read_text(encoding="utf-8").strip() == "2.0.0"
    assert user_cfg.read_text(encoding="utf-8") == '{"keep_me": true}'

    # 5c. Regression for OneDrive/AV WinError 183: pre-existing legacy backup/src AND post-.boot_ok crash
    legacy_bak_src = sandbox / "data" / "updates" / "backup" / "src"
    legacy_bak_src.mkdir(parents=True, exist_ok=True)
    # Also test post-.boot_ok crash (writes .boot_ok then exits rc=1 like ModuleNotFoundError) -> must rollback cleanly!
    v4_crash_after_marker = (
        "import sys\n"
        "from pathlib import Path\n"
        "root = Path(__file__).resolve().parent.parent\n"
        "(root / 'logs').mkdir(exist_ok=True)\n"
        "(root / 'logs' / '.boot_ok').write_text('early', encoding='utf-8')\n"
        "sys.exit(1)\n"
    )
    v4_zip = sandbox / "data" / "updates" / "staged.zip"
    with zipfile.ZipFile(v4_zip, "w") as zf:
        zf.writestr("app/app.py", v4_crash_after_marker)
        zf.writestr("app/src/version.py", 'APP_VERSION = "4.0.0"\n')
        zf.writestr("app/src/extra_broken.py", "raise RuntimeError('bad')\n")
    v4_sha = hashlib.sha256(v4_zip.read_bytes()).hexdigest()
    (sandbox / "data" / "updates" / "pending.txt").write_text(
        f"zip={v4_zip}\nsha256={v4_sha}\nversion=4.0.0\nargs=\n",
        encoding="utf-8",
    )
    res_rb4 = subprocess.run(
        [sys.executable, "-s", str(sandbox / "app" / "apply_update.py"), "0"],
        cwd=str(sandbox),
        env=env,
        timeout=25,
        check=False,
    )
    assert res_rb4.returncode == 0
    assert 'APP_VERSION = "2.0.0"' in (sandbox / "app" / "src" / "version.py").read_text(encoding="utf-8")
    assert not (sandbox / "app" / "src" / "extra_broken.py").exists()
    assert (sandbox / "data" / "ran_version.txt").read_text(encoding="utf-8").strip() == "2.0.0"



def test_configurable_log_max_total_mb_rotation_and_pruning(tmp_path: Path) -> None:
    from logging.handlers import RotatingFileHandler
    from src.config import AppConfig, load_config, save_config
    from src.logging_setup import apply_log_size_limit, compute_log_rotation_params, setup_logging

    # 1. Config default, clamping, and JSON roundtrip
    cfg = AppConfig()
    assert cfg.log_max_total_mb == 10
    cfg.log_max_total_mb = 9999
    cfg.validate()
    assert cfg.log_max_total_mb == 500
    cfg.log_max_total_mb = 0
    cfg.validate()
    assert cfg.log_max_total_mb == 1
    cfg.log_max_total_mb = 20
    cfg_path = tmp_path / "config.json"
    save_config(cfg, cfg_path)
    assert load_config(cfg_path).log_max_total_mb == 20

    # 2. Rotation budget never exceeds max_total_mb
    for mb in (1, 2, 3, 5, 10, 20, 50, 100):
        max_bytes, backups = compute_log_rotation_params(mb)
        assert max_bytes * (backups + 1) <= mb * 1024 * 1024

    # 3. Live apply_log_size_limit updates handler and prunes excess rotated files
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    active = log_dir / "bing_rewards.log"
    active.write_bytes(b"a" * (600 * 1024))
    (log_dir / "bing_rewards.log.1").write_bytes(b"1" * (600 * 1024))
    (log_dir / "bing_rewards.log.2").write_bytes(b"2" * (600 * 1024))
    (log_dir / "bing_rewards.log.3").write_bytes(b"3" * (600 * 1024))

    logger = setup_logging(log_path=active, max_total_mb=10, force_session_diag=False)
    try:
        freed = apply_log_size_limit(logger, max_total_mb=1, log_dir=log_dir)
        assert freed >= 1200 * 1024
        assert active.is_file()
        assert not (log_dir / "bing_rewards.log.2").exists()
        assert not (log_dir / "bing_rewards.log.3").exists()
        rot = [h for h in logger.handlers if isinstance(h, RotatingFileHandler)][0]
        assert rot.maxBytes == 512 * 1024
        assert rot.backupCount == 1
    finally:
        for h in list(logger.handlers):
            logger.removeHandler(h)
            h.close()


def test_edge_30min_browsing_config_prefs_flags_and_topup(tmp_path: Path, monkeypatch) -> None:
    import json
    from src.orchestrator import RewardsOrchestrator
    import src.orchestrator as orch_mod
    from src.pc_search import (
        EdgeBrowserSession,
        build_edge_launch_args,
        prune_edge_profile_cache,
        read_edge_browsing_streak_status,
    )

    # 1. Config defaults & validation
    cfg = AppConfig()
    assert cfg.enable_edge_browse_30min is False
    assert cfg.edge_browse_target_minutes == 30
    assert cfg.enable_instant_win is True
    cfg.edge_browse_target_minutes = 2
    cfg.validate()
    assert cfg.edge_browse_target_minutes == 5
    cfg.edge_browse_target_minutes = 999
    cfg.validate()
    assert cfg.edge_browse_target_minutes == 120

    # 2. Edge launch flags: allow_edge_metrics omits --disable-metrics* and --disable-extensions (keeps Edge Sidebar/Rewards working)
    args_off = build_edge_launch_args(bypass_proxy=True, window_mode="minimized", allow_edge_metrics=False)
    assert "--disable-metrics" in args_off and "--disable-metrics-reporting" in args_off
    assert "--disable-extensions" in args_off
    args_on = build_edge_launch_args(bypass_proxy=True, window_mode="small_corner", allow_edge_metrics=True)
    assert "--disable-metrics" not in args_on and "--disable-metrics-reporting" not in args_on
    assert "--disable-extensions" not in args_on
    assert "--disable-component-update" in args_on

    # 3. effective_window_mode upgrades minimized -> small_corner when 30-min streak is enabled
    sess_30m = EdgeBrowserSession(
        AppConfig(edge_window_mode="minimized", enable_edge_browse_30min=True),
        logging.getLogger("test_30m"),
    )
    assert sess_30m.effective_window_mode() == "small_corner"
    assert sess_30m.effective_window_mode(force_visible=True) == "normal"

    # 4. keep_metrics=True preserves BrowserMetrics, Edge Signal Triggers & Edge Sidebar/Extensions while pruning Cache
    prof = tmp_path / "edge_profile"
    (prof / "BrowserMetrics").mkdir(parents=True)
    (prof / "BrowserMetrics" / "m.pma").write_bytes(b"1" * 1024)
    (prof / "Edge Signal Triggers").mkdir(parents=True)
    (prof / "Edge Signal Triggers" / "s.dat").write_bytes(b"2" * 1024)
    (prof / "Edge Sidebar").mkdir(parents=True)
    (prof / "Edge Sidebar" / "sb.dat").write_bytes(b"4" * 1024)
    (prof / "Default" / "Cache").mkdir(parents=True)
    (prof / "Default" / "Cache" / "c.bin").write_bytes(b"3" * 2048)
    freed = prune_edge_profile_cache(prof, keep_metrics=True)
    assert freed >= 2048
    assert (prof / "BrowserMetrics").is_dir()
    assert (prof / "Edge Signal Triggers").is_dir()
    assert (prof / "Edge Sidebar").is_dir()
    assert not (prof / "Default" / "Cache").exists()

    # 5. Preferences parser handles both uncompleted sentinel (9999-12-31) and completed today
    pref_path = prof / "Default" / "Preferences"
    pref_path.write_text(
        json.dumps(
            {
                "edge_rewards_browsing_streak": {"enrolled": True},
                "edge_rewards": {
                    "promotions": [
                        {
                            "name": "edge_browsing_streak_flight",
                            "attributes": {
                                "offerid": "DailyCheckIn_Edge",
                                "complete": "False",
                                "daily_minutes_max": "75",
                                "report_per_minutes": "5",
                                "lastcompletedate": "9999-12-31T23:59:59.9999999+00:00",
                                "progress": "0",
                            },
                        }
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    st_before = read_edge_browsing_streak_status(prof, today_iso="2026-12-25")
    assert st_before["enrolled"] is True
    assert st_before["found"] is True
    assert st_before["completed_today"] is False
    assert st_before["report_per_minutes"] == 5

    pref_done = json.loads(pref_path.read_text(encoding="utf-8"))
    pref_done["edge_rewards"]["promotions"][0]["attributes"]["complete"] = "True"
    pref_done["edge_rewards"]["promotions"][0]["attributes"]["lastcompletedate"] = "2026-12-25T11:30:00+08:00"
    pref_path.write_text(json.dumps(pref_done), encoding="utf-8")
    st_after = read_edge_browsing_streak_status(prof, today_iso="2026-12-25")
    assert st_after["completed_today"] is True

    # Local State -> edge_rewards_usage_reporter.daily_usage_minutes is parsed cleanly
    (prof / "Local State").write_text(
        json.dumps({"edge_rewards_usage_reporter": {"daily_usage_minutes": 15}}),
        encoding="utf-8",
    )
    st_ls = read_edge_browsing_streak_status(prof, today_iso="2026-12-25")
    assert st_ls["daily_usage_minutes"] == 15

    # 6. Orchestrator top-up reaches target minutes and persists to StateStore
    store = StateStore(tmp_path / "edge30.db")
    tok = TokenStore(tmp_path / "tok.bin")
    empty_prof = tmp_path / "empty_prof"
    monkeypatch.setattr(orch_mod, "EDGE_PROFILE_DIR", empty_prof)

    run_cfg = AppConfig(
        enable_pc_search=False,
        enable_daily_set=False,
        enable_more_activities=False,
        enable_desktop_rewards=False,
        enable_edge_browse_30min=True,
        edge_browse_target_minutes=10,
        enable_instant_win=False,
        enable_mobile_checkin=False,
        enable_mobile_read=False,
    )
    keepalive_calls: list[int] = []

    class FakeEdgeBrowseBrowser:
        profile_dir = empty_prof

        def __init__(self, *_a, **_kw) -> None:
            pass

        def start(self):
            return None

        def ensure_bing_logged_in(self) -> None:
            return None

        def browse_edge_keepalive_step(self, page_index: int = 0, **_kw) -> None:
            keepalive_calls.append(page_index)

        def close(self) -> None:
            return None

    monkeypatch.setattr(orch_mod, "EdgeBrowserSession", FakeEdgeBrowseBrowser)
    orch = RewardsOrchestrator(
        get_config=lambda: run_cfg,
        state_store=store,
        token_store=tok,
        logger=logging.getLogger("test_edge30_orch"),
        on_snapshot=lambda _s: None,
        on_notify=lambda _t, _m: None,
    )
    monkeypatch.setattr(orch, "_interruptible_sleep", lambda *_a, **_kw: None)
    orch._run_safe()

    daily = store.get_daily_state()
    assert keepalive_calls
    assert daily.edge_browse_done is True
    assert daily.edge_browse_seconds >= 600
    assert daily.completed is True


def test_instant_win_dapi_detection_free_only_guard_and_orchestrator(tmp_path: Path, monkeypatch) -> None:
    import inspect
    from src.mobile_rewards import parse_dapi_me_progress
    from src.orchestrator import RewardsOrchestrator
    import src.orchestrator as orch_mod
    from src.pc_search import BING_CN_URL, EdgeBrowserSession, REWARDS_INSTANT_WIN_URL

    # 1. DAPI parses today's InstantWin actual played activity (type=2200) and DailyCheckIn_Edge counter
    sample_dapi = {
        "response": {
            "balance": 7605,
            "country": "cn",
            "counters": {
                "DailyCheckIn_Edge20261225": "6;0;30;0;2026-12-25T11:30:00+08:00;2026-12-25T11:30:00+08:00;2026-12-25T11:30:00+08:00;1"
            },
            "activities": [
                {
                    "type": 2200,
                    "t": "2026-12-25T12:20:21+08:00",
                    "p": 0,
                    "a": {"offerid": "HVA_1M_Sweeps_V4_InstantWin_ActualPlayed_Count"},
                }
            ],
            "promotions": [],
        }
    }
    prog_today = parse_dapi_me_progress(sample_dapi, today_yyyymmdd="20261225")
    assert prog_today.instant_win_done is True
    assert prog_today.edge_browsing_done is True

    prog_next_day = parse_dapi_me_progress(sample_dapi, today_yyyymmdd="20261226")
    assert prog_next_day.instant_win_done is False
    assert prog_next_day.edge_browsing_done is False

    # 2. complete_instant_win only clicks free buttons inside section#instantwin and guards against paid redemption
    src_iw = inspect.getsource(EdgeBrowserSession.complete_instant_win)
    assert "section#instantwin" in src_iw
    assert "兑换" in src_iw and "redeem" in src_iw

    navs: list[str] = []
    clicks: list[tuple[float, float]] = []
    eval_state = {"plays_left": 1}

    class FakeInstantWinPage:
        is_closed = False
        target_id = "iw_tid"

        def navigate(self, url: str, wait_ready_timeout: float = 25.0) -> None:
            navs.append(url)

        def evaluate(self, expr: str, timeout: float = 5.0):
            if "animate-pulse" in expr and "hasInteractive" in expr:
                return True
            if "foundSection" in expr:
                if eval_state["plays_left"] > 0:
                    return {
                        "foundSection": True,
                        "playable": True,
                        "cx": 300.0,
                        "cy": 420.0,
                        "buttonText": "立即抽奖",
                        "summary": "你会成为即时赢家吗?",
                    }
                return {
                    "foundSection": True,
                    "playable": False,
                    "summary": "今日免费抽奖已完成，明天再来",
                }
            if "hasBtn" in expr:
                return {"pending": False, "text": "今日免费抽奖已完成，明天再来", "hasBtn": False}
            return True

        def mouse_click(self, x: float, y: float) -> None:
            clicks.append((x, y))
            eval_state["plays_left"] -= 1

    sess = EdgeBrowserSession(
        AppConfig(edge_window_mode="normal", enable_edge_browse_30min=False),
        logging.getLogger("test_iw"),
    )
    sess._page = FakeInstantWinPage()
    monkeypatch.setattr(sess, "_sleep_checked", lambda *_a, **_kw: None)
    monkeypatch.setattr(sess, "check_page_health", lambda *_a, **_kw: None)

    ok, plays, summary = sess.complete_instant_win()
    assert ok is True
    assert plays == 1
    assert clicks == [(300.0, 420.0)]
    assert navs[0] == REWARDS_INSTANT_WIN_URL
    assert navs[-1] == BING_CN_URL
    assert "明天" in summary

    # 3. Orchestrator runs instant_win step and persists state
    store = StateStore(tmp_path / "iw_orch.db")
    tok = TokenStore(tmp_path / "tok.bin")
    run_cfg = AppConfig(
        enable_pc_search=False,
        enable_daily_set=False,
        enable_more_activities=False,
        enable_desktop_rewards=False,
        enable_edge_browse_30min=False,
        enable_instant_win=True,
        enable_mobile_checkin=False,
        enable_mobile_read=False,
    )

    class FakeIWBrowser:
        def __init__(self, *_a, **_kw) -> None:
            pass

        def start(self):
            return None

        def ensure_bing_logged_in(self) -> None:
            return None

        def complete_instant_win(self, **_kw):
            return True, 1, "今日抽奖已完成"

        def close(self) -> None:
            return None

    monkeypatch.setattr(orch_mod, "EdgeBrowserSession", FakeIWBrowser)
    orch = RewardsOrchestrator(
        get_config=lambda: run_cfg,
        state_store=store,
        token_store=tok,
        logger=logging.getLogger("test_iw_orch"),
        on_snapshot=lambda _s: None,
        on_notify=lambda _t, _m: None,
    )
    orch._run_safe()

    daily = store.get_daily_state()
    assert daily.instant_win_done is True
    assert "已免费抽奖 1 次" in daily.instant_win_result
    assert daily.completed is True


def test_instant_win_prize_detection_and_20s_repeating_alert(tmp_path: Path, monkeypatch) -> None:
    from src.gui import BingRewardsApp, WIN_ALERT_INTERVAL_MS
    from src.orchestrator import RewardsOrchestrator
    import src.orchestrator as orch_mod
    from src.pc_search import detect_instant_win_prize
    from src.scheduler import DailyScheduler
    import src.win_tray as wt

    # 1. Boilerplate & non-win messages must NOT false-trigger win alert
    assert detect_instant_win_prize("你会成为即时赢家吗? 想要赢取即时奖品，请每天搜索，查看您是否中奖。")[0] is False
    assert detect_instant_win_prize("很遗憾，今天未中奖，明天再来试试手气吧！")[0] is False
    assert detect_instant_win_prize("Sorry, you are not a winner today. Better luck tomorrow!")[0] is False

    # 2. Genuine win messages or claim CTA trigger win alert cleanly
    won1, detail1 = detect_instant_win_prize("你会成为即时赢家吗? 恭喜！你赢了 500 积分奖励，请立即领取奖品！")
    assert won1 is True and "恭喜" in detail1
    won2, detail2 = detect_instant_win_prize("Congratulations! You won a gift card!", has_claim_cta=True)
    assert won2 is True and "Congratulations" in detail2

    # 3. Tray NIN_BALLOONUSERCLICK routes to on_balloon_click
    clicked_balloon: list[bool] = []
    tray = wt.WindowsTrayIcon(
        title="Test",
        on_show=lambda: None,
        on_start=lambda: None,
        on_pause=lambda: None,
        on_exit=lambda: None,
        on_balloon_click=lambda: clicked_balloon.append(True),
    )
    assert tray._wndproc(12345, wt.WM_TRAYICON, 1, wt.NIN_BALLOONUSERCLICK) == 0
    assert clicked_balloon == [True]

    # 4. Orchestrator fires on_instant_win_prize callback and persists instant_win_won=True
    store = StateStore(tmp_path / "win_alert.db")
    tok = TokenStore(tmp_path / "tok.bin")
    prize_events: list[str] = []
    run_cfg = AppConfig(
        enable_pc_search=False,
        enable_daily_set=False,
        enable_more_activities=False,
        enable_desktop_rewards=False,
        enable_edge_browse_30min=False,
        enable_instant_win=True,
        enable_mobile_checkin=False,
        enable_mobile_read=False,
    )

    class FakeWinningBrowser:
        last_instant_win_won = True
        last_instant_win_prize_detail = "恭喜！你赢得了即时大奖"

        def __init__(self, *_a, **_kw) -> None:
            pass

        def start(self):
            return None

        def ensure_bing_logged_in(self) -> None:
            return None

        def complete_instant_win(self, **_kw):
            return True, 1, "恭喜！你赢得了即时大奖"

        def close(self) -> None:
            return None

    monkeypatch.setattr(orch_mod, "EdgeBrowserSession", FakeWinningBrowser)
    orch = RewardsOrchestrator(
        get_config=lambda: run_cfg,
        state_store=store,
        token_store=tok,
        logger=logging.getLogger("test_win_orch"),
        on_snapshot=lambda _s: None,
        on_notify=lambda _t, _m: None,
    )
    orch.set_on_instant_win_prize(lambda d: prize_events.append(d))
    orch._run_safe()
    assert prize_events == ["恭喜！你赢得了即时大奖"]
    assert store.get_daily_state().instant_win_won is True

    # 5. GUI repeats notifications every 20s and stops immediately when user clicks notification or enters app
    assert WIN_ALERT_INTERVAL_MS == 20_000
    gui_cfg = AppConfig(autostart_enabled=False, auto_check_update=False, exit_after_run=True)
    app = BingRewardsApp(
        config=gui_cfg,
        orchestrator_factory=lambda gc, osn, on: RewardsOrchestrator(gc, store, tok, logging.getLogger("g_win"), osn, on),
        scheduler_factory=lambda gc, b, tr, u: DailyScheduler(gc, store, b, tr, u, logging.getLogger("g_win")),
        logger=logging.getLogger("g_win"),
        start_minimized=True,
    )
    try:
        sent_notifies: list[tuple[str, str, bool]] = []

        class FakeTray:
            def notify(self, message: str, title: str = "", *, urgent: bool = False) -> None:
                sent_notifies.append((title, message, urgent))

            def set_tooltip(self, _t: str) -> None:
                pass

            def is_registered(self) -> bool:
                return True

            def stop(self) -> None:
                pass

        if app._tray_icon is not None:
            app._tray_icon.stop()
        app._tray_icon = FakeTray()  # type: ignore[assignment]

        app._start_win_alert("恭喜！你赢了大奖")
        assert app._win_alert_active is True
        assert app._win_alert_after_id is not None
        assert len(sent_notifies) == 1
        assert sent_notifies[0][2] is True  # urgent=True

        # Auto-exit must be deferred while win alert is unacknowledged
        app._handle_run_completed()
        assert app._auto_exit_after_id is None

        # Simulate 20s tick firing a second notification
        app._fire_win_alert_tick()
        assert len(sent_notifies) == 2

        # Clicking notification stops repeating notifications immediately
        app._on_tray_balloon_clicked()
        assert app._win_alert_active is False
        assert app._win_alert_after_id is None

        # Re-arm and verify entering app window directly also stops repeating notifications
        app._start_win_alert("再次测试中奖")
        assert app._win_alert_active is True
        app._on_user_entered_app()
        assert app._win_alert_active is False
        assert app._win_alert_after_id is None
    finally:
        app._exit_app()
        import gc

        del app
        gc.collect()


def test_windows_dpi_awareness_and_hidpi_layout_scaling(tmp_path: Path) -> None:
    import subprocess
    import sys
    import src.win_tray as wt

    mode1 = wt.enable_windows_dpi_awareness()
    mode2 = wt.enable_windows_dpi_awareness()
    assert mode1 == mode2 and len(mode1) > 0
    if sys.platform == "win32":
        assert mode1 in ("per_monitor_v2", "per_monitor", "system", "already_set", "legacy_system")

    dpi = wt.get_window_dpi()
    assert 96 <= dpi <= 384

    # Run full BingRewardsApp HiDPI + smooth-reveal check in an isolated interpreter so
    # DPI awareness is set cleanly before Tk initializes and Tcl 8.6 never collides across Tk roots.
    app_dir = str(Path(__file__).resolve().parents[1])
    probe = "\n".join(
        [
            "import logging, sys",
            "from pathlib import Path",
            f"sys.path.insert(0, {app_dir!r})",
            "from src.config import AppConfig",
            "from src.gui import BingRewardsApp",
            "from src.orchestrator import RewardsOrchestrator",
            "from src.scheduler import DailyScheduler",
            "from src.state_store import StateStore",
            "from src.token_store import TokenStore",
            "from src.win_tray import has_tk_window_layered_style",
            f"td = Path({str(tmp_path)!r})",
            "st = StateStore(td / 'dpi.db')",
            "tok = TokenStore(td / 'tok.bin')",
            "app = BingRewardsApp("
            "AppConfig(autostart_enabled=False, auto_check_update=False), "
            "lambda gc, osn, on: RewardsOrchestrator(gc, st, tok, logging.getLogger('g_dpi'), osn, on), "
            "lambda gc, b, tr, u: DailyScheduler(gc, st, b, tr, u, logging.getLogger('g_dpi')), "
            "logging.getLogger('g_dpi'), start_minimized=True)",
            "try:",
            "    assert 96 <= app._dpi <= 384",
            "    assert app._dpi_scale == max(1.0, app._dpi / 96.0)",
            "    assert app._px(100) == max(1, round(100 * app._dpi_scale))",
            "    assert app._px(0) == 0",
            "    rh = int(app._style.lookup('Treeview', 'rowheight'))",
            "    assert rh >= app._px(24)",
            "    assert int(app.daily_tree.column('day', 'width')) == app._px(84)",
            "    app.root.update_idletasks()",
            "    assert app.dashboard_tab.winfo_reqwidth() <= app.root.minsize()[0]",
            "    app._reveal_window_smoothly(focus=False)",
            "    assert float(app.root.attributes('-alpha')) == 1.0",
            "    assert not has_tk_window_layered_style(app.root)",
            "finally:",
            "    app._exit_app()",
        ]
    )
    proc = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, f"HiDPI probe failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"


def test_mobile_backoff_retry_and_post_browser_recovery(tmp_path: Path, monkeypatch) -> None:
    """Transient RemoteDisconnected on mobile query/read backs off and auto-retries after browser phase."""
    import http.client
    from src.mobile_rewards import MobileProgress
    from src.orchestrator import MOBILE_RETRY_BACKOFF_SECS, RewardsOrchestrator
    import src.orchestrator as orch_mod
    from src.pc_search import PcPointsProgress

    store = StateStore(tmp_path / "mobile_recovery.db")
    tok = TokenStore(tmp_path / "tok.bin")
    cfg = AppConfig(
        enable_pc_search=True,
        enable_daily_set=False,
        enable_more_activities=False,
        enable_desktop_rewards=False,
        enable_edge_browse_30min=False,
        enable_instant_win=False,
        enable_mobile_checkin=False,
        enable_mobile_read=True,
        pc_target_points_override=3,
        mobile_read_target_count=2,
        read_delay_min_sec=1,
        read_delay_max_sec=1,
    )

    state = {
        "gp_calls": 0,
        "read_calls": 0,
        "read_pts": 0,
        "browser_started": 0,
        "pc_done": False,
    }
    sleeps: list[float] = []

    class FlakyMobileClient:
        def __init__(self, *_a, **_kw) -> None:
            pass

        def has_token(self) -> bool:
            return True

        def get_progress(self) -> MobileProgress:
            state["gp_calls"] += 1
            # Initial query fails once with RemoteDisconnected, then succeeds on backoff retry
            if state["gp_calls"] == 1:
                raise http.client.RemoteDisconnected("Remote end closed connection without response")
            return MobileProgress(
                balance=5000 + state["read_pts"],
                country="CN",
                checkin_done=True,
                read_points=state["read_pts"],
                read_max_points=6,
                read_points_per_article=3,
                pc_points=3 if state["pc_done"] else 0,
                pc_max_points=60,
            )

        def perform_single_read(self, offer_id: str = "", country: str = "CN"):
            state["read_calls"] += 1
            # 1st article succeeds immediately
            if state["read_calls"] == 1:
                state["read_pts"] = 3
                return True, 3
            # 2nd article drops all attempts during Phase 1 until browser finishes
            if not state["pc_done"]:
                raise http.client.RemoteDisconnected("Remote end closed connection without response")
            # Post-browser Phase 3 auto-retry succeeds!
            state["read_pts"] = 6
            return True, 3

    class FakePcBrowser:
        def __init__(self, *_a, **_kw) -> None:
            pass

        def start(self):
            state["browser_started"] += 1
            return None

        def ensure_bing_logged_in(self) -> None:
            return None

        def fetch_pc_points_progress(self) -> PcPointsProgress:
            return PcPointsProgress(
                current_points=3 if state["pc_done"] else 0,
                max_points=60,
                available_points=5003,
                verified_from_api=True,
            )

        def perform_human_search(self, query: str, **_kw) -> None:
            state["pc_done"] = True

        def close(self) -> None:
            return None

    monkeypatch.setattr(orch_mod, "MobileRewardsClient", FlakyMobileClient)
    monkeypatch.setattr(orch_mod, "EdgeBrowserSession", FakePcBrowser)

    statuses: list[str] = []
    orch = RewardsOrchestrator(
        get_config=lambda: cfg,
        state_store=store,
        token_store=tok,
        logger=logging.getLogger("test_mobile_recovery"),
        on_snapshot=lambda s: statuses.append(s.status),
        on_notify=lambda _t, _m: None,
    )
    monkeypatch.setattr(orch, "_interruptible_sleep", lambda sec, *_a, **_kw: sleeps.append(float(sec)))

    orch._run_safe()

    daily = store.get_daily_state()
    assert state["browser_started"] == 1
    assert daily.pc_points == 3
    assert daily.mobile_read_points == 6
    assert daily.mobile_read_count == 2
    assert daily.completed is True
    assert statuses[-1] == "COMPLETED"
    # Verified escalating backoff delays (6s, 15s, 30s) were applied
    for d in MOBILE_RETRY_BACKOFF_SECS:
        assert d in sleeps


def test_precheck_skips_browser_when_full_on_live_or_cached_day(tmp_path: Path, monkeypatch) -> None:
    """Clicking start must pre-check points and never launch Edge when all browser tasks are full."""
    import http.client
    from src.mobile_rewards import DailySetCard, MobileProgress
    from src.orchestrator import RewardsOrchestrator
    import src.orchestrator as orch_mod
    from src.token_store import OAuthTokenData

    # Case A: PC-only config + valid OAuth token -> live DAPI pre-check sees 60/60, skips browser completely
    store_a = StateStore(tmp_path / "precheck_a.db")
    tok_a = TokenStore(tmp_path / "tok_a.bin")
    tok_a.save(OAuthTokenData(access_token="at", refresh_token="rt", expires_at=9999999999.0))
    cfg_a = AppConfig(
        enable_pc_search=True,
        enable_daily_set=False,
        enable_more_activities=False,
        enable_desktop_rewards=False,
        enable_edge_browse_30min=False,
        enable_instant_win=False,
        enable_mobile_checkin=False,
        enable_mobile_read=False,
    )
    launched_a = {"count": 0}

    class FullPcDapiClient:
        def __init__(self, *_a, **_kw) -> None:
            pass

        def has_token(self) -> bool:
            return True

        def get_progress(self) -> MobileProgress:
            return MobileProgress(balance=9100, pc_points=60, pc_max_points=60, checkin_done=True)

    class FailIfLaunchedBrowser:
        def __init__(self, *_a, **_kw) -> None:
            launched_a["count"] += 1

        def start(self):
            raise AssertionError("Browser must NOT be launched when scores are already full")

        def close(self) -> None:
            return None

    monkeypatch.setattr(orch_mod, "MobileRewardsClient", FullPcDapiClient)
    monkeypatch.setattr(orch_mod, "EdgeBrowserSession", FailIfLaunchedBrowser)
    statuses_a: list[str] = []
    orch_a = RewardsOrchestrator(
        get_config=lambda: cfg_a,
        state_store=store_a,
        token_store=tok_a,
        logger=logging.getLogger("test_precheck_a"),
        on_snapshot=lambda s: statuses_a.append(s.status),
        on_notify=lambda _t, _m: None,
    )
    monkeypatch.setattr(orch_a, "_interruptible_sleep", lambda *_a, **_kw: None)
    orch_a._run_safe()
    assert launched_a["count"] == 0
    assert store_a.get_daily_state().pc_points == 60
    assert store_a.get_daily_state().completed is True
    assert statuses_a[-1] == "COMPLETED"

    # Case B: Browser tasks already full in today's state, mobile read at 27/30, DAPI disconnects -> do NOT launch browser
    store_b = StateStore(tmp_path / "precheck_b.db")
    today = store_b.today_str()
    store_b.update_daily_fields(
        today,
        pc_points=60,
        pc_max_points=60,
        daily_set_done=3,
        daily_set_total=3,
        daily_set_points=30,
        daily_set_max_points=30,
        more_act_done=3,
        more_act_total=3,
        more_act_points=15,
        more_act_max_points=15,
        desktop_rewards_done=True,
        instant_win_done=True,
        edge_browse_done=True,
        mobile_checkin_done=True,
        mobile_read_count=9,
        mobile_read_points=27,
        mobile_read_max_points=30,
    )
    cfg_b = AppConfig(
        enable_pc_search=True,
        enable_daily_set=True,
        enable_more_activities=True,
        enable_desktop_rewards=True,
        enable_edge_browse_30min=True,
        enable_instant_win=True,
        enable_mobile_checkin=True,
        enable_mobile_read=True,
    )

    class AlwaysDropClient:
        def __init__(self, *_a, **_kw) -> None:
            pass

        def has_token(self) -> bool:
            return True

        def get_progress(self) -> MobileProgress:
            raise http.client.RemoteDisconnected("Remote end closed connection without response")

    monkeypatch.setattr(orch_mod, "MobileRewardsClient", AlwaysDropClient)
    orch_b = RewardsOrchestrator(
        get_config=lambda: cfg_b,
        state_store=store_b,
        token_store=tok_a,
        logger=logging.getLogger("test_precheck_b"),
        on_snapshot=lambda _s: None,
        on_notify=lambda _t, _m: None,
    )
    monkeypatch.setattr(orch_b, "_interruptible_sleep", lambda *_a, **_kw: None)
    orch_b._run_safe()
    assert launched_a["count"] == 0

    # Case C: Today's cached state was full, but live DAPI reveals 1 new More Activity card -> launches browser for cards ONLY (skips PC)
    cards_ran = {"cards": 0, "pc_called": 0}

    class NewCardDapiClient:
        def __init__(self, *_a, **_kw) -> None:
            pass

        def has_token(self) -> bool:
            return True

        def get_progress(self) -> MobileProgress:
            return MobileProgress(
                balance=9109,
                pc_points=60,
                pc_max_points=60,
                checkin_done=True,
                read_points=30,
                read_max_points=30,
                daily_set_cards=[DailySetCard(offer_id="ds1", title="DS1", points=10, max_points=10, complete=True)],
                more_activity_cards=[
                    DailySetCard(offer_id="ma_new", title="新活动", points=0, max_points=10, complete=False, destination="https://cn.bing.com/")
                ],
            )

    class CardsOnlyBrowser:
        def __init__(self, *_a, **_kw) -> None:
            pass

        def start(self):
            return None

        def ensure_bing_logged_in(self) -> None:
            return None

        def complete_daily_set_cards(self, daily_cards, check_cancel=None, more_activity_cards=None) -> None:
            cards_ran["cards"] += len(more_activity_cards or [])

        def fetch_pc_points_progress(self):
            cards_ran["pc_called"] += 1
            raise AssertionError("PC phase must NOT run when pc_already_full is True")

        def close(self) -> None:
            return None

    monkeypatch.setattr(orch_mod, "MobileRewardsClient", NewCardDapiClient)
    monkeypatch.setattr(orch_mod, "EdgeBrowserSession", CardsOnlyBrowser)
    orch_c = RewardsOrchestrator(
        get_config=lambda: cfg_b,
        state_store=store_b,
        token_store=tok_a,
        logger=logging.getLogger("test_precheck_c"),
        on_snapshot=lambda _s: None,
        on_notify=lambda _t, _m: None,
    )
    monkeypatch.setattr(orch_c, "_interruptible_sleep", lambda *_a, **_kw: None)
    orch_c._run_safe()
    assert cards_ran["cards"] == 1
    assert cards_ran["pc_called"] == 0


def test_is_running_clears_before_finished_callback_so_ui_stops_cleanly(tmp_path: Path, monkeypatch) -> None:
    """When a run completes quickly (e.g. already full), is_running() & running_counts() must be idle inside on_finished."""
    import threading
    from src.account_store import AccountStore, DEFAULT_ACCOUNT_ID
    from src.mobile_rewards import MobileProgress
    from src.multi_manager import MultiAccountManager
    import src.orchestrator as orch_mod
    from src.token_store import OAuthTokenData

    cfg = AppConfig(
        enable_pc_search=True,
        enable_daily_set=False,
        enable_more_activities=False,
        enable_desktop_rewards=False,
        enable_edge_browse_30min=False,
        enable_instant_win=False,
        enable_mobile_checkin=False,
        enable_mobile_read=False,
    )

    class InstantFullClient:
        def __init__(self, *_a, **_kw) -> None:
            pass

        def has_token(self) -> bool:
            return True

        def get_progress(self) -> MobileProgress:
            return MobileProgress(balance=9109, pc_points=60, pc_max_points=60, checkin_done=True)

    monkeypatch.setattr(orch_mod, "MobileRewardsClient", InstantFullClient)

    acc_store = AccountStore(tmp_path)
    rt_tok = TokenStore(acc_store.get_paths(DEFAULT_ACCOUNT_ID).token_path)
    rt_tok.save(OAuthTokenData(access_token="at", refresh_token="rt", expires_at=9999999999.0))

    observed: list[tuple[int, int, bool, bool]] = []
    done_evt = threading.Event()
    mgr_holder: dict[str, MultiAccountManager] = {}

    def _on_accounts_changed() -> None:
        m = mgr_holder.get("mgr")
        if m is None:
            return
        rt = m.get_runtime(DEFAULT_ACCOUNT_ID)
        assert rt is not None
        active, queued, _total = m.running_counts()
        busy = m.is_account_busy(DEFAULT_ACCOUNT_ID)
        running = rt.orchestrator.is_running()
        observed.append((active, queued, busy, running))
        if rt.orchestrator.get_snapshot().status == "COMPLETED" and active == 0 and not busy and not running:
            done_evt.set()

    mgr = MultiAccountManager(
        account_store=acc_store,
        get_global_config=lambda: cfg,
        logger=logging.getLogger("test_stop_clean"),
        on_account_snapshot=lambda _aid, _s: None,
        on_accounts_changed=_on_accounts_changed,
    )
    mgr_holder["mgr"] = mgr
    try:
        assert mgr.start_all_enabled() == 1
        assert done_evt.wait(timeout=5.0), f"UI never saw idle state after completion! observed={observed}"
        assert observed[-1] == (0, 0, False, False)
    finally:
        mgr.shutdown(timeout=2.0)











