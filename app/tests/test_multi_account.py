"""Comprehensive unit & integration tests for multi-account support, proxy relay, and staggered scheduling."""

from __future__ import annotations

import base64
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import socket
import socketserver
import struct
import subprocess
import sys
import threading
import time

import pytest

APP_DIR = Path(__file__).resolve().parent.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from src.account_store import AccountStore, DEFAULT_ACCOUNT_ID
from src.config import AppConfig, load_config, save_config
from src.exceptions import LoginRequiredError, ProxyConnectionError
from src.logging_setup import read_and_filter_log
from src.multi_manager import MultiAccountManager
from src.pc_search import PcPointsProgress, build_edge_launch_args
from src.proxy_utils import (
    LocalProxyRelay,
    ensure_proxy_ready,
    mask_proxy_url,
    parse_proxy_url,
    verify_proxy_connectivity,
)
from src.scheduler import MultiAccountScheduler
from src.state_store import StateStore
from src.token_store import OAuthTokenData, TokenStore


# ---------- Helper local loopback servers for zero-internet proxy tests ----------


class _EchoHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        try:
            data = self.request.recv(4096)
            if data:
                self.request.sendall(b"ECHO:" + data)
        except OSError:
            pass


class _AuthHttpConnectProxyHandler(socketserver.BaseRequestHandler):
    expected_auth: str = ""

    def handle(self) -> None:
        raw = b""
        while b"\r\n\r\n" not in raw:
            chunk = self.request.recv(4096)
            if not chunk:
                return
            raw += chunk
        lines = raw.split(b"\r\n")
        req_line = lines[0].decode("latin-1")
        parts = req_line.split(" ")
        if len(parts) < 3 or parts[0].upper() != "CONNECT":
            self.request.sendall(b"HTTP/1.1 405 Method Not Allowed\r\n\r\n")
            return
        headers = {}
        for ln in lines[1:]:
            if b":" in ln:
                k, v = ln.decode("latin-1").split(":", 1)
                headers[k.strip().lower()] = v.strip()
        if self.expected_auth and headers.get("proxy-authorization") != self.expected_auth:
            self.request.sendall(
                b"HTTP/1.1 407 Proxy Authentication Required\r\nProxy-Authenticate: Basic realm=\"test\"\r\n\r\n"
            )
            return
        host, port_s = parts[1].rsplit(":", 1)
        upstream = socket.create_connection((host, int(port_s)), timeout=5.0)
        try:
            self.request.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            data = self.request.recv(4096)
            if data:
                upstream.sendall(data)
                resp = upstream.recv(4096)
                if resp:
                    self.request.sendall(resp)
        finally:
            upstream.close()


class _AuthSocks5ProxyHandler(socketserver.BaseRequestHandler):
    expected_user: str = ""
    expected_pass: str = ""

    def _recv_exact(self, n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            c = self.request.recv(n - len(buf))
            if not c:
                raise EOFError
            buf.extend(c)
        return bytes(buf)

    def handle(self) -> None:
        try:
            ver, nmethods = self._recv_exact(2)
            if ver != 0x05:
                return
            methods = self._recv_exact(nmethods)
            if self.expected_user:
                if 0x02 not in methods:
                    self.request.sendall(b"\x05\xff")
                    return
                self.request.sendall(b"\x05\x02")
                _aver, ulen = self._recv_exact(2)
                uname = self._recv_exact(ulen).decode("utf-8")
                plen = self._recv_exact(1)[0]
                upass = self._recv_exact(plen).decode("utf-8")
                if uname != self.expected_user or upass != self.expected_pass:
                    self.request.sendall(b"\x01\x01")
                    return
                self.request.sendall(b"\x01\x00")
            else:
                self.request.sendall(b"\x05\x00")

            _v, cmd, _rsv, atyp = self._recv_exact(4)
            if cmd != 0x01:
                self.request.sendall(b"\x05\x07\x00\x01\x00\x00\x00\x00\x00\x00")
                return
            if atyp == 0x01:
                host = socket.inet_ntoa(self._recv_exact(4))
            elif atyp == 0x03:
                dlen = self._recv_exact(1)[0]
                host = self._recv_exact(dlen).decode("ascii")
            else:
                self.request.sendall(b"\x05\x08\x00\x01\x00\x00\x00\x00\x00\x00")
                return
            port = struct.unpack("!H", self._recv_exact(2))[0]

            upstream = socket.create_connection((host, port), timeout=5.0)
            try:
                self.request.sendall(b"\x05\x00\x00\x01\x7f\x00\x00\x01\x00\x00")
                data = self.request.recv(4096)
                if data:
                    upstream.sendall(data)
                    resp = upstream.recv(4096)
                    if resp:
                        self.request.sendall(resp)
            finally:
                upstream.close()
        except Exception:
            pass


def _start_tcp_server(handler_cls) -> tuple[socketserver.ThreadingTCPServer, int]:
    class _Srv(socketserver.ThreadingTCPServer):
        allow_reuse_address = True
        daemon_threads = True

    srv = _Srv(("127.0.0.1", 0), handler_cls)
    port = int(srv.server_address[1])
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
    t.start()
    return srv, port


# ---------- Tests ----------


def test_legacy_single_account_seamless_migration(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    legacy_profile = data_dir / "edge_profile" / "Default"
    legacy_profile.mkdir(parents=True)
    (legacy_profile / "Cookies").write_bytes(b"cookie-data-v1")

    legacy_token = TokenStore(data_dir / "oauth_token.bin")
    legacy_token.save(
        OAuthTokenData(access_token="acc_legacy", refresh_token="ref_legacy", expires_at=time.time() + 3600)
    )

    legacy_state = StateStore(data_dir / "state.db")
    legacy_state.update_daily_fields("2026-12-26", pc_points=45, completed=False)
    legacy_state.record_query("历史搜索词")

    store = AccountStore(data_dir=data_dir)
    assert store.migrated_from_legacy is True
    accounts = store.list_accounts()
    assert len(accounts) == 1
    assert accounts[0].id == DEFAULT_ACCOUNT_ID
    assert accounts[0].name == "默认账户"
    assert accounts[0].enabled is True

    paths = store.get_paths(DEFAULT_ACCOUNT_ID)
    assert (paths.edge_profile_dir / "Default" / "Cookies").read_bytes() == b"cookie-data-v1"
    migrated_tok = TokenStore(paths.token_path).load()
    assert migrated_tok is not None and migrated_tok.refresh_token == "ref_legacy"
    migrated_state = StateStore(paths.state_db_path)
    assert migrated_state.get_daily_state("2026-12-26").pc_points == 45
    assert "历史搜索词" in migrated_state.get_recent_queries()

    # Re-opening does not re-migrate or lose data
    store2 = AccountStore(data_dir=data_dir)
    assert store2.migrated_from_legacy is False
    assert len(store2.list_accounts()) == 1


def test_account_store_crud_and_effective_config_overrides(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    store = AccountStore(data_dir=data_dir)

    acc2 = store.add_account(
        "小号1",
        enabled=True,
        proxy_url="socks5://user:pass@127.0.0.1:1080",
        custom_tasks_enabled=True,
        task_overrides={"enable_edge_browse_30min": True, "enable_mobile_read": False},
    )
    assert acc2.name == "小号1"
    assert store.get_paths(acc2.id).edge_profile_dir.is_dir()

    # Duplicate name rejected
    with pytest.raises(ValueError):
        store.add_account("小号1")

    global_cfg = AppConfig(enable_edge_browse_30min=False, enable_mobile_read=True)
    default_acc = store.get_account(DEFAULT_ACCOUNT_ID)
    assert default_acc is not None
    # Default account follows global switches dynamically
    eff_default = default_acc.resolve_config(global_cfg)
    assert eff_default.enable_edge_browse_30min is False
    assert eff_default.enable_mobile_read is True

    # Account 2 uses its independent task overrides without mutating global_cfg
    eff_acc2 = acc2.resolve_config(global_cfg)
    assert eff_acc2.enable_edge_browse_30min is True
    assert eff_acc2.enable_mobile_read is False
    assert global_cfg.enable_edge_browse_30min is False

    # Multi-account global config persistence & clamping
    cfg_path = tmp_path / "config.json"
    global_cfg.multi_account_mode = "concurrent"
    global_cfg.multi_account_max_concurrency = 9  # clamped to 5
    global_cfg.multi_account_gap_min_minutes = 4
    global_cfg.multi_account_gap_max_minutes = 2  # clamped >= min
    save_config(global_cfg, cfg_path)
    loaded_cfg = load_config(cfg_path)
    assert loaded_cfg.multi_account_mode == "concurrent"
    assert loaded_cfg.multi_account_max_concurrency == 5
    assert loaded_cfg.multi_account_gap_min_minutes == 4
    assert loaded_cfg.multi_account_gap_max_minutes == 4

    # Delete account cleans local folder; cannot delete last remaining account
    acc2_root = store.get_paths(acc2.id).root_dir
    store.delete_account(acc2.id, purge_files=True)
    assert not acc2_root.exists()
    with pytest.raises(ValueError):
        store.delete_account(DEFAULT_ACCOUNT_ID)


def test_proxy_parser_masking_http_and_socks5_relay_and_fail_closed() -> None:
    assert parse_proxy_url("") is None
    assert mask_proxy_url("") == "跟随全局"
    p_http = parse_proxy_url("http://alice:secret@127.0.0.1:8080")
    assert p_http is not None and p_http.has_auth and p_http.needs_local_relay
    assert "secret" not in p_http.masked_url
    assert p_http.masked_url == "http://***@127.0.0.1:8080"

    p_socks = parse_proxy_url("socks5://127.0.0.1:1080")
    assert p_socks is not None and p_socks.is_socks5 and not p_socks.needs_local_relay
    assert p_socks.edge_direct_arg == "socks5://127.0.0.1:1080"

    with pytest.raises(ProxyConnectionError):
        parse_proxy_url("ftp://127.0.0.1:21")

    # Edge launch args with proxy & concurrent window_slot cascading
    args_proxy = build_edge_launch_args(
        bypass_proxy=True, window_mode="small_corner", proxy_server="http://127.0.0.1:18888", window_slot=0
    )
    assert "--proxy-server=http://127.0.0.1:18888" in args_proxy
    assert "--proxy-bypass-list=127.0.0.1;localhost" in args_proxy
    assert "--no-proxy-server" not in args_proxy
    args_slot1 = build_edge_launch_args(
        bypass_proxy=True, window_mode="small_corner", proxy_server="http://127.0.0.1:18888", window_slot=1
    )
    pos0 = next(a for a in args_proxy if a.startswith("--window-position="))
    pos1 = next(a for a in args_slot1 if a.startswith("--window-position="))
    assert pos0 != pos1

    # Real local echo server + authenticated HTTP CONNECT proxy + authenticated SOCKS5 proxy
    echo_srv, echo_port = _start_tcp_server(_EchoHandler)

    expected_basic = "Basic " + base64.b64encode(b"u1:p1").decode("ascii")

    class _HttpProxyH(_AuthHttpConnectProxyHandler):
        expected_auth = expected_basic

    class _SocksProxyH(_AuthSocks5ProxyHandler):
        expected_user = "su"
        expected_pass = "sp"

    http_srv, http_port = _start_tcp_server(_HttpProxyH)
    socks_srv, socks_port = _start_tcp_server(_SocksProxyH)

    try:
        # 1. Authenticated HTTP proxy: valid vs wrong password (fail-closed)
        good_http = f"http://u1:p1@127.0.0.1:{http_port}"
        bad_http = f"http://u1:wrong@127.0.0.1:{http_port}"
        ok, ms, _msg = verify_proxy_connectivity(good_http, probe_host="127.0.0.1", probe_port=echo_port)
        assert ok and ms >= 1
        with pytest.raises(ProxyConnectionError):
            ensure_proxy_ready(bad_http, probe_host="127.0.0.1", probe_port=echo_port)

        # 2. LocalProxyRelay over authenticated HTTP proxy
        relay_http = LocalProxyRelay(parse_proxy_url(good_http))  # type: ignore[arg-type]
        listen_http = relay_http.start()
        try:
            relay_p = parse_proxy_url(listen_http)
            assert relay_p is not None
            sock = socket.create_connection((relay_p.host, relay_p.port), timeout=5.0)
            sock.sendall(f"CONNECT 127.0.0.1:{echo_port} HTTP/1.1\r\nHost: 127.0.0.1:{echo_port}\r\n\r\n".encode())
            hdr = sock.recv(1024)
            assert b"200 Connection Established" in hdr
            sock.sendall(b"ping-http")
            assert sock.recv(1024) == b"ECHO:ping-http"
            sock.close()
        finally:
            relay_http.stop()

        # 3. Authenticated SOCKS5 proxy: valid vs wrong password (fail-closed)
        good_socks = f"socks5://su:sp@127.0.0.1:{socks_port}"
        bad_socks = f"socks5://su:bad@127.0.0.1:{socks_port}"
        ok_s, _ms_s, _msg_s = verify_proxy_connectivity(good_socks, probe_host="127.0.0.1", probe_port=echo_port)
        assert ok_s
        with pytest.raises(ProxyConnectionError):
            ensure_proxy_ready(bad_socks, probe_host="127.0.0.1", probe_port=echo_port)

        # 4. LocalProxyRelay over authenticated SOCKS5 proxy
        relay_socks = LocalProxyRelay(parse_proxy_url(good_socks))  # type: ignore[arg-type]
        listen_socks = relay_socks.start()
        try:
            relay_sp = parse_proxy_url(listen_socks)
            assert relay_sp is not None
            sock2 = socket.create_connection((relay_sp.host, relay_sp.port), timeout=5.0)
            sock2.sendall(f"CONNECT 127.0.0.1:{echo_port} HTTP/1.1\r\nHost: 127.0.0.1:{echo_port}\r\n\r\n".encode())
            hdr2 = sock2.recv(1024)
            assert b"200 Connection Established" in hdr2
            sock2.sendall(b"ping-socks5")
            assert sock2.recv(1024) == b"ECHO:ping-socks5"
            sock2.close()
        finally:
            relay_socks.stop()
    finally:
        echo_srv.shutdown()
        echo_srv.server_close()
        http_srv.shutdown()
        http_srv.server_close()
        socks_srv.shutdown()
        socks_srv.server_close()


def test_multi_manager_concurrent_sequential_batch_skip_and_exit_gate(tmp_path: Path, monkeypatch) -> None:
    import src.orchestrator as orch_mod

    data_dir = tmp_path / "data"
    logger = logging.getLogger("test_multi_mgr")
    store = AccountStore(data_dir=data_dir, logger=logger)
    acc2 = store.add_account("小号1", enabled=True)
    acc3 = store.add_account("小号2", enabled=True)
    acc4 = store.add_account("停用号", enabled=False)

    cfg = AppConfig(
        enable_pc_search=True,
        enable_daily_set=False,
        enable_more_activities=False,
        enable_desktop_rewards=False,
        enable_edge_browse_30min=False,
        enable_instant_win=False,
        enable_mobile_checkin=False,
        enable_mobile_read=False,
        pc_target_points_override=3,
        multi_account_mode="concurrent",
        multi_account_max_concurrency=2,
        multi_account_gap_min_minutes=0,
        multi_account_gap_max_minutes=0,
    )

    active_lock = threading.Lock()
    active_count = {"cur": 0, "peak": 0}
    seen_slots: set[int] = set()
    fail_login_for: set[Path] = set()

    class FakeMultiBrowser:
        def __init__(self, _cfg, _logger, profile_dir=None, proxy_url="", window_slot=0):
            self.profile_dir = Path(profile_dir)
            self.window_slot = window_slot
            self.pts = 0

        def start(self, force_visible=False):
            with active_lock:
                active_count["cur"] += 1
                active_count["peak"] = max(active_count["peak"], active_count["cur"])
                seen_slots.add(self.window_slot)
            time.sleep(0.2)
            return None

        def ensure_bing_logged_in(self):
            if self.profile_dir in fail_login_for:
                raise LoginRequiredError("模拟登录失效")

        def fetch_pc_points_progress(self):
            return PcPointsProgress(current_points=self.pts, max_points=60, verified_from_api=True)

        def perform_human_search(self, query, **_kw):
            self.pts = 3

        def close(self):
            with active_lock:
                if active_count["cur"] > 0:
                    active_count["cur"] -= 1

    class FakeQueryProvider:
        def __init__(self, *_a, **_kw):
            pass

        def refresh_hot_queries(self, force=False):
            return []

        def next_query(self, *_a):
            return "测试搜索词"

    monkeypatch.setattr(orch_mod, "EdgeBrowserSession", FakeMultiBrowser)
    monkeypatch.setattr(orch_mod, "QueryProvider", FakeQueryProvider)

    notifications: list[tuple[str, str]] = []
    all_done_events: list[float] = []
    mgr = MultiAccountManager(
        account_store=store,
        get_global_config=lambda: cfg,
        logger=logger,
        on_notify=lambda t, m: notifications.append((t, m)),
        on_all_enabled_done=lambda: all_done_events.append(time.time()),
    )

    try:
        # 1. Concurrent mode (cap=2 across 3 enabled accounts; disabled acc4 never runs)
        enqueued = mgr.start_all_enabled()
        assert enqueued == 3
        deadline = time.monotonic() + 10.0
        while mgr.is_any_running() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not mgr.is_any_running()
        assert active_count["peak"] == 2
        assert seen_slots == {0, 1}
        assert len(all_done_events) == 1
        assert mgr.get_snapshot(DEFAULT_ACCOUNT_ID).status == "COMPLETED"
        assert mgr.get_snapshot(acc2.id).status == "COMPLETED"
        assert mgr.get_snapshot(acc3.id).status == "COMPLETED"
        assert mgr.get_snapshot(acc4.id).status == "IDLE"

        # 2. Sequential mode + batch intervention skip & consolidated summary notification
        # Reset today's state for default & acc2, make default fail login in batch mode
        today = StateStore.today_str()
        for aid in (DEFAULT_ACCOUNT_ID, acc2.id):
            rt = mgr.get_runtime(aid)
            assert rt is not None
            rt.state_store.update_daily_fields(today, completed=False, pc_points=0)
        fail_login_for.add(store.get_paths(DEFAULT_ACCOUNT_ID).edge_profile_dir)

        cfg.multi_account_mode = "sequential"
        active_count["cur"] = 0
        active_count["peak"] = 0
        notifications.clear()
        all_done_events.clear()

        mgr.start_all_enabled()
        deadline = time.monotonic() + 10.0
        while mgr.is_any_running() and time.monotonic() < deadline:
            time.sleep(0.05)

        assert active_count["peak"] == 1
        assert mgr.get_snapshot(DEFAULT_ACCOUNT_ID).status == "NEEDS_ATTENTION"
        assert mgr.get_snapshot(acc2.id).status == "COMPLETED"
        assert any("多账户任务汇总提醒" in t and "默认账户" in m for t, m in notifications)
        assert len(all_done_events) == 1  # all enabled accounts finished/terminated in batch

        # 3. Single-account manual run must NEVER trigger on_all_enabled_done (exit_after_run)
        fail_login_for.clear()
        rt_acc2 = mgr.get_runtime(acc2.id)
        assert rt_acc2 is not None
        rt_acc2.state_store.update_daily_fields(today, completed=False, pc_points=0)
        all_done_events.clear()
        assert mgr.start_single_account(acc2.id) is True
        deadline = time.monotonic() + 10.0
        while mgr.is_any_running() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert mgr.get_snapshot(acc2.id).status == "COMPLETED"
        assert len(all_done_events) == 0
    finally:
        mgr.shutdown(timeout=2.0)


def test_multi_account_staggered_scheduler_independent_times_and_catchup(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    logger = logging.getLogger("test_multi_sched")
    store = AccountStore(data_dir=data_dir, logger=logger)
    acc2 = store.add_account("小号B", enabled=True)
    acc3 = store.add_account("停用C", enabled=False)

    cfg = AppConfig(
        schedule_enabled=True,
        schedule_window_start="09:00",
        schedule_window_end="11:30",
        schedule_catchup_enabled=True,
        schedule_catchup_delay_min=3,
    )

    stores = {
        DEFAULT_ACCOUNT_ID: StateStore(store.get_paths(DEFAULT_ACCOUNT_ID).state_db_path),
        acc2.id: StateStore(store.get_paths(acc2.id).state_db_path),
        acc3.id: StateStore(store.get_paths(acc3.id).state_db_path),
    }
    triggered: list[str] = []
    latest_summary = {"text": "", "per": {}}

    def _targets():
        out = []
        for acc in store.list_accounts():
            out.append((acc.id, acc.name, acc.enabled, stores[acc.id], lambda: False))
        return out

    sched = MultiAccountScheduler(
        get_config=lambda: cfg,
        list_targets=_targets,
        trigger_account=lambda aid: triggered.append(aid),
        on_schedule_update=lambda s, p: latest_summary.update(text=s, per=p),
        logger=logger,
    )

    # Morning boot before window: both enabled accounts roll times in [09:00, 11:30], disabled ignored
    morning = datetime(2026, 12, 26, 8, 30)
    summary, per_map = sched.recompute_plan(morning)
    assert "错峰定时" in summary
    assert per_map[acc3.id] == "已停用"
    t1 = stores[DEFAULT_ACCOUNT_ID].get_daily_state("2026-12-26").scheduled_time
    t2 = stores[acc2.id].get_daily_state("2026-12-26").scheduled_time
    assert "09:00" <= t1 <= "11:30"
    assert "09:00" <= t2 <= "11:30"

    # Pin staggered times deterministically to verify independent triggering
    stores[DEFAULT_ACCOUNT_ID].update_daily_fields("2026-12-26", scheduled_time="09:15", schedule_triggered=False)
    stores[acc2.id].update_daily_fields("2026-12-26", scheduled_time="10:40", schedule_triggered=False)

    assert sched.check_once(datetime(2026, 12, 26, 9, 10)) == []
    assert sched.check_once(datetime(2026, 12, 26, 9, 16)) == [DEFAULT_ACCOUNT_ID]
    assert sched.check_once(datetime(2026, 12, 26, 10, 0)) == []
    assert sched.check_once(datetime(2026, 12, 26, 10, 41)) == [acc2.id]
    assert triggered == [DEFAULT_ACCOUNT_ID, acc2.id]

    # Late-boot catch-up on next day
    triggered.clear()
    late = datetime(2026, 12, 27, 14, 0)
    assert sched.check_once(late) == []
    assert "补跑" in latest_summary["per"][DEFAULT_ACCOUNT_ID]
    assert "补跑" in latest_summary["per"][acc2.id]
    fired = sched.check_once(datetime(2026, 12, 27, 14, 4))
    assert set(fired) == {DEFAULT_ACCOUNT_ID, acc2.id}


def test_log_account_filter_and_multi_account_gui_smoke(tmp_path: Path) -> None:
    log_path = tmp_path / "bing_rewards.log"
    log_path.write_text(
        "2026-12-26 09:00:01 [INFO] [默认账户] 启动搜索\n"
        "2026-12-26 09:00:05 [WARNING] [小号1] 登录已失效\n"
        "  Traceback line detail\n"
        "2026-12-26 09:00:10 [INFO] [默认账户] 今日任务全部完成\n",
        encoding="utf-8",
    )
    filtered = read_and_filter_log(log_path, account_filter="小号1")
    assert len(filtered) == 2
    assert "[小号1]" in filtered[0][1]
    assert "Traceback line detail" in filtered[1][1]

    # Run real Tkinter 4-tab multi-account GUI smoke probe in an isolated subprocess
    probe = "\n".join(
        [
            "import json, logging, sys, tempfile",
            "from pathlib import Path",
            f"sys.path.insert(0, {str(APP_DIR)!r})",
            "from src.account_store import AccountStore",
            "from src.config import AppConfig",
            "from src.gui import BingRewardsApp",
            "from src.multi_manager import MultiAccountManager",
            "from src.scheduler import MultiAccountScheduler",
            "td = Path(tempfile.mkdtemp())",
            "logger = logging.getLogger('gui_multi_smoke')",
            "store = AccountStore(data_dir=td / 'data', logger=logger)",
            "acc2 = store.add_account('小号A', enabled=True, proxy_url='socks5://u:p@127.0.0.1:1080', custom_tasks_enabled=True, task_overrides={'enable_edge_browse_30min': True})",
            "cfg = AppConfig(enable_edge_browse_30min=False, exit_after_run=True)",
            "app = BingRewardsApp(",
            "    config=cfg,",
            "    multi_manager_factory=lambda get_cfg, on_snap, on_chg, on_not, on_win, on_done: MultiAccountManager(",
            "        account_store=store, get_global_config=get_cfg, logger=logger,",
            "        on_account_snapshot=on_snap, on_accounts_changed=on_chg, on_notify=on_not,",
            "        on_instant_win_prize=on_win, on_all_enabled_done=on_done,",
            "    ),",
            "    multi_scheduler_factory=lambda get_cfg, targets, trig, on_sc: MultiAccountScheduler(",
            "        get_config=get_cfg, list_targets=targets, trigger_account=trig, on_schedule_update=on_sc, logger=logger,",
            "    ),",
            "    logger=logger, start_minimized=True,",
            ")",
            "try:",
            "    app.root.update_idletasks()",
            "    tabs = [app.notebook.tab(t, 'text').strip() for t in app.notebook.tabs()]",
            "    acc_rows = [app.accounts_tree.item(iid, 'values') for iid in app.accounts_tree.get_children()]",
            "    # Switch to acc2 and confirm per-account Edge 30m override reflects on Dashboard card",
            "    app._selected_account_id = acc2.id",
            "    app._apply_snapshot(app._current_snapshot())",
            "    edge_txt_acc2 = app.edge_browse_text.get()",
            "    # Trigger multi-account Instant Win alert and verify account name + exit deferral",
            "    app._start_win_alert('中奖 1000 积分', acc2.id, '小号A')",
            "    win_msg = app.win_alert_msg_var.get()",
            "    app._refresh_daily_records_table()",
            "    daily_cols = list(app.daily_tree['columns'])",
            "    print(json.dumps({'tabs': tabs, 'rows': len(acc_rows), 'masked_proxy': acc_rows[1][5], 'edge_txt_acc2': edge_txt_acc2, 'win_msg': win_msg, 'daily_cols': daily_cols}, ensure_ascii=True))",
            "finally:",
            "    app._exit_app()",
        ]
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**os.environ, "PYTHONUTF8": "1"},
        timeout=30,
    )
    assert proc.returncode == 0, f"GUI smoke probe failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    info = json.loads(proc.stdout.strip().splitlines()[-1])
    assert info["tabs"] == ["主控台", "账户管理", "日志中心", "参数设置"]
    assert info["rows"] == 2
    assert info["masked_proxy"] == "socks5://***@127.0.0.1:1080"
    assert "已关闭" not in info["edge_txt_acc2"]
    assert "[小号A]" in info["win_msg"]
    assert info["daily_cols"][:2] == ["day", "account"]


def test_settings_auto_save_no_save_button_and_fast_daily_table(tmp_path: Path) -> None:
    """Verify Settings tab has no Save button, auto-saves changes live, and daily table uses FastRecordTable."""
    probe = "\n".join(
        [
            "import json, logging, sys, tempfile",
            "from pathlib import Path",
            "import tkinter as tk",
            "from tkinter import ttk",
            f"sys.path.insert(0, {str(APP_DIR)!r})",
            "import src.config as cfg_mod",
            "import src.gui as gui_mod",
            "from src.account_store import AccountStore",
            "from src.config import AppConfig, load_config",
            "from src.fast_table import FastRecordTable",
            "from src.gui import BingRewardsApp",
            "from src.multi_manager import MultiAccountManager",
            "from src.scheduler import MultiAccountScheduler",
            "td = Path(tempfile.mkdtemp())",
            "cfg_file = td / 'config.json'",
            "orig_save = cfg_mod.save_config",
            "gui_mod.save_config = lambda c: orig_save(c, cfg_file)",
            "logger = logging.getLogger('gui_autosave_test')",
            "store = AccountStore(data_dir=td / 'data', logger=logger)",
            "cfg = AppConfig(autostart_enabled=False, auto_check_update=False, enable_edge_browse_30min=False)",
            "app = BingRewardsApp(",
            "    config=cfg,",
            "    multi_manager_factory=lambda get_cfg, on_snap, on_chg, on_not, on_win, on_done: MultiAccountManager(",
            "        account_store=store, get_global_config=get_cfg, logger=logger,",
            "        on_account_snapshot=on_snap, on_accounts_changed=on_chg, on_notify=on_not,",
            "        on_instant_win_prize=on_win, on_all_enabled_done=on_done,",
            "    ),",
            "    multi_scheduler_factory=lambda get_cfg, targets, trig, on_sc: MultiAccountScheduler(",
            "        get_config=get_cfg, list_targets=targets, trigger_account=trig, on_schedule_update=on_sc, logger=logger,",
            "    ),",
            "    logger=logger, start_minimized=True,",
            ")",
            "try:",
            "    # 1. Confirm Save button is removed from Settings tab",
            "    btn_texts = []",
            "    def _collect(w):",
            "        if isinstance(w, ttk.Button):",
            "            btn_texts.append(str(w.cget('text')))",
            "        for ch in w.winfo_children():",
            "            _collect(ch)",
            "    _collect(app.settings_tab)",
            "    assert '保存配置' not in btn_texts, btn_texts",
            "    assert '恢复默认配置' in btn_texts, btn_texts",
            "    # 2. Instant toggle auto-saves immediately to disk",
            "    app.var_enable_edge_30min.set(True)",
            "    assert app.config.enable_edge_browse_30min is True",
            "    assert load_config(cfg_file).enable_edge_browse_30min is True",
            "    assert '已自动保存' in app.settings_status_var.get()",
            "    # 3. Invalid partial text shows non-blocking status and preserves last good config",
            "    app.var_win_start.set('09:')",
            "    ok_bad = app._flush_auto_save_settings(normalize_inputs=False)",
            "    assert ok_bad is False",
            "    assert '暂未保存' in app.settings_status_var.get()",
            "    assert app.config.schedule_window_start == '09:00'",
            "    # 4. Valid entry change flushes and persists cleanly",
            "    app.var_win_start.set('08:30')",
            "    app.var_log_max_mb.set('25')",
            "    ok_good = app._flush_auto_save_settings(normalize_inputs=True)",
            "    assert ok_good is True",
            "    reloaded = load_config(cfg_file)",
            "    assert reloaded.schedule_window_start == '08:30'",
            "    assert reloaded.log_max_total_mb == 25",
            "    assert reloaded.update_mirror_url == 'https://gh-proxy.com/'",
            "    # 4b. Chinese option labels map cleanly to underlying config keys & auto-save",
            "    assert app.var_multi_mode.get() == '顺序轮流'",
            "    assert app.var_edge_window_mode.get() == '最小化后台'",
            "    app.var_multi_mode.set('同时并发')",
            "    app.var_edge_window_mode.set('右下角小窗')",
            "    app.var_cooldown_mode.set('固定批次（按每批次数冷却）')",
            "    reloaded2 = load_config(cfg_file)",
            "    assert reloaded2.multi_account_mode == 'concurrent'",
            "    assert reloaded2.edge_window_mode == 'small_corner'",
            "    assert reloaded2.cooldown_mode == 'fixed_batch'",
            "    # 4c. Project URL label at bottom of settings & manual update hint in update dialog",
            "    assert 'github.com/zhao242800-alt/bing-rewards-assistant' in str(app.project_url_label.cget('text'))",
            "    dlg = app._show_update_dialog('已是最新版本', '当前已是最新', close_text='确定')",
            "    dlg_texts = []",
            "    def _collect_lbl(w):",
            "        if isinstance(w, ttk.Label):",
            "            dlg_texts.append(str(w.cget('text')))",
            "        for ch in w.winfo_children():",
            "            _collect_lbl(ch)",
            "    _collect_lbl(dlg)",
            "    dlg.destroy()",
            "    assert any('若无法更新，请到 GitHub 手动更新' in t for t in dlg_texts), dlg_texts",
            "    assert any('/releases' in t for t in dlg_texts), dlg_texts",
            "    # 5. Daily records table uses FastRecordTable and renders 30 rows cleanly",
            "    assert isinstance(app.daily_tree, FastRecordTable)",
            "    rt = app.multi_manager.get_runtime(app.multi_manager.default_account_id())",
            "    for d in range(1, 31):",
            "        rt.state_store.update_daily_fields(f'2026-12-{d:02d}', pc_points=60, completed=(d % 2 == 0))",
            "    app._refresh_daily_records_table()",
            "    assert app.daily_tree.row_count() == 30",
            "    print(json.dumps({'ok': True, 'rows': app.daily_tree.row_count(), 'btns': btn_texts}, ensure_ascii=True))",
            "finally:",
            "    app._exit_app()",
        ]
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**os.environ, "PYTHONUTF8": "1"},
        timeout=30,
    )
    assert proc.returncode == 0, f"Auto-save/FastTable probe failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    info = json.loads(proc.stdout.strip().splitlines()[-1])
    assert info["ok"] is True
    assert info["rows"] == 30
