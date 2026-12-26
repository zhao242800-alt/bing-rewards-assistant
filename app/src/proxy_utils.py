"""Zero-dependency HTTP/SOCKS5 proxy parser, tunnel client, local Edge relay, and fail-closed probe."""

from __future__ import annotations

import base64
import ipaddress
import logging
import socket
import socketserver
import ssl
import struct
import threading
import time
import urllib.parse
from dataclasses import dataclass

from .exceptions import ProxyConnectionError

SUPPORTED_PROXY_SCHEMES = ("http", "https", "socks5", "socks5h")
DEFAULT_PROBE_HOST = "www.bing.com"
DEFAULT_PROBE_PORT = 443


@dataclass(frozen=True)
class ParsedProxy:
    """Validated HTTP/HTTPS/SOCKS5 proxy endpoint."""

    raw_url: str
    scheme: str
    host: str
    port: int
    username: str = ""
    password: str = ""

    @property
    def has_auth(self) -> bool:
        return bool(self.username or self.password)

    @property
    def is_socks5(self) -> bool:
        return self.scheme in ("socks5", "socks5h")

    @property
    def needs_local_relay(self) -> bool:
        """Chromium --proxy-server rejects embedded credentials and https proxy auth; use local relay."""
        return self.has_auth or self.scheme == "https"

    @property
    def edge_direct_arg(self) -> str:
        """Direct --proxy-server value when no local relay is required."""
        scheme = "socks5" if self.is_socks5 else "http"
        host_part = f"[{self.host}]" if ":" in self.host and not self.host.startswith("[") else self.host
        return f"{scheme}://{host_part}:{self.port}"

    @property
    def masked_url(self) -> str:
        host_part = f"[{self.host}]" if ":" in self.host and not self.host.startswith("[") else self.host
        auth_part = "***@" if self.has_auth else ""
        return f"{self.scheme}://{auth_part}{host_part}:{self.port}"

    @property
    def basic_auth_header(self) -> str:
        raw = f"{self.username}:{self.password}".encode("utf-8")
        return "Basic " + base64.b64encode(raw).decode("ascii")


def parse_proxy_url(url: str) -> ParsedProxy | None:
    """Parse and validate an optional proxy URL. Empty string returns None."""
    text = str(url or "").strip()
    if not text:
        return None
    if "://" not in text:
        text = "http://" + text
    parsed = urllib.parse.urlsplit(text)
    scheme = (parsed.scheme or "").lower()
    if scheme not in SUPPORTED_PROXY_SCHEMES:
        raise ProxyConnectionError(
            f"不支持的代理协议 '{scheme}'（仅支持 http://、https://、socks5://、socks5h://）"
        )
    host = (parsed.hostname or "").strip()
    if not host:
        raise ProxyConnectionError("代理地址缺少主机名。")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ProxyConnectionError(f"代理端口格式无效: {exc}") from exc
    if port is None or not (1 <= port <= 65535):
        raise ProxyConnectionError("代理地址必须包含有效端口 (1-65535)。")

    username = urllib.parse.unquote(parsed.username) if parsed.username is not None else ""
    password = urllib.parse.unquote(parsed.password) if parsed.password is not None else ""
    return ParsedProxy(
        raw_url=text,
        scheme=scheme,
        host=host,
        port=int(port),
        username=username,
        password=password,
    )


def mask_proxy_url(url: str) -> str:
    """Return a log/UI-safe masked representation of a proxy URL."""
    text = str(url or "").strip()
    if not text:
        return "跟随全局"
    try:
        parsed = parse_proxy_url(text)
        return parsed.masked_url if parsed else "跟随全局"
    except ProxyConnectionError:
        return "格式无效"


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ProxyConnectionError("代理连接在握手阶段意外中断。")
        buf.extend(chunk)
    return bytes(buf)


def _read_http_headers(sock: socket.socket, max_bytes: int = 32768) -> tuple[bytes, bytes]:
    """Read until CRLFCRLF; return (header_block, leftover_body_bytes)."""
    buf = bytearray()
    while True:
        idx = buf.find(b"\r\n\r\n")
        if idx >= 0:
            end = idx + 4
            return bytes(buf[:end]), bytes(buf[end:])
        if len(buf) >= max_bytes:
            raise ProxyConnectionError("代理响应头过长。")
        chunk = sock.recv(4096)
        if not chunk:
            raise ProxyConnectionError("代理在返回响应头前断开连接。")
        buf.extend(chunk)


def open_socks5_tunnel(
    proxy: ParsedProxy,
    dest_host: str,
    dest_port: int,
    timeout: float = 15.0,
) -> socket.socket:
    """Open a TCP tunnel through a SOCKS5 proxy (RFC 1928 + RFC 1929 auth + remote DNS)."""
    try:
        sock = socket.create_connection((proxy.host, proxy.port), timeout=timeout)
    except OSError as exc:
        raise ProxyConnectionError(f"无法连接 SOCKS5 代理 {proxy.masked_url}: {exc}") from exc

    try:
        sock.settimeout(timeout)
        # 1. Greeting
        methods = bytes([0x00, 0x02]) if proxy.has_auth else bytes([0x00])
        sock.sendall(bytes([0x05, len(methods)]) + methods)
        ver, chosen = _recv_exact(sock, 2)
        if ver != 0x05:
            raise ProxyConnectionError(f"SOCKS5 代理协议版本异常: {ver}")
        if chosen == 0xFF:
            raise ProxyConnectionError("SOCKS5 代理拒绝了客户端支持的认证方式（可能需要账号密码）。")

        # 2. Username/Password auth (RFC 1929)
        if chosen == 0x02:
            u_bytes = proxy.username.encode("utf-8")
            p_bytes = proxy.password.encode("utf-8")
            if len(u_bytes) > 255 or len(p_bytes) > 255:
                raise ProxyConnectionError("SOCKS5 代理用户名或密码超过 255 字节上限。")
            sock.sendall(bytes([0x01, len(u_bytes)]) + u_bytes + bytes([len(p_bytes)]) + p_bytes)
            auth_ver, auth_status = _recv_exact(sock, 2)
            if auth_ver != 0x01 or auth_status != 0x00:
                raise ProxyConnectionError("SOCKS5 代理账号密码认证失败。")
        elif chosen != 0x00:
            raise ProxyConnectionError(f"SOCKS5 代理返回了不支持的认证方式: {chosen}")

        # 3. CONNECT request (remote DNS via ATYP=0x03 for hostnames to prevent DNS leaks)
        addr_part: bytes
        try:
            ip_obj = ipaddress.ip_address(dest_host)
            if ip_obj.version == 4:
                addr_part = bytes([0x01]) + ip_obj.packed
            else:
                addr_part = bytes([0x04]) + ip_obj.packed
        except ValueError:
            host_bytes = dest_host.encode("idna")
            if len(host_bytes) > 255:
                raise ProxyConnectionError("目标域名过长，无法通过 SOCKS5 转发。")
            addr_part = bytes([0x03, len(host_bytes)]) + host_bytes

        req = bytes([0x05, 0x01, 0x00]) + addr_part + struct.pack("!H", int(dest_port))
        sock.sendall(req)

        r_ver, rep, _rsv, atyp = _recv_exact(sock, 4)
        if r_ver != 0x05:
            raise ProxyConnectionError(f"SOCKS5 CONNECT 响应版本异常: {r_ver}")
        if rep != 0x00:
            rep_map = {
                1: "一般性代理服务器故障",
                2: "规则禁止连接",
                3: "目标网络不可达",
                4: "目标主机不可达",
                5: "目标拒绝连接",
                6: "TTL 超时",
                7: "不支持的命令",
                8: "不支持的地址类型",
            }
            detail = rep_map.get(rep, f"错误码 {rep}")
            raise ProxyConnectionError(f"SOCKS5 代理转发失败 ({detail})")

        # Drain BND.ADDR + BND.PORT
        if atyp == 0x01:
            _recv_exact(sock, 4 + 2)
        elif atyp == 0x04:
            _recv_exact(sock, 16 + 2)
        elif atyp == 0x03:
            dlen = _recv_exact(sock, 1)[0]
            _recv_exact(sock, dlen + 2)
        else:
            raise ProxyConnectionError(f"SOCKS5 代理返回了未知地址类型: {atyp}")
        return sock
    except Exception:
        try:
            sock.close()
        except OSError:
            pass
        raise


def open_http_proxy_tunnel(
    proxy: ParsedProxy,
    dest_host: str,
    dest_port: int,
    timeout: float = 15.0,
) -> socket.socket:
    """Open a TCP tunnel through an HTTP/HTTPS proxy via HTTP CONNECT."""
    try:
        sock = socket.create_connection((proxy.host, proxy.port), timeout=timeout)
    except OSError as exc:
        raise ProxyConnectionError(f"无法连接 HTTP 代理 {proxy.masked_url}: {exc}") from exc

    try:
        sock.settimeout(timeout)
        if proxy.scheme == "https":
            ctx = ssl.create_default_context()
            sock = ctx.wrap_socket(sock, server_hostname=proxy.host)

        host_hdr = f"[{dest_host}]:{dest_port}" if ":" in dest_host else f"{dest_host}:{dest_port}"
        lines = [
            f"CONNECT {host_hdr} HTTP/1.1",
            f"Host: {host_hdr}",
            "Proxy-Connection: Keep-Alive",
        ]
        if proxy.has_auth:
            lines.append(f"Proxy-Authorization: {proxy.basic_auth_header}")
        payload = ("\r\n".join(lines) + "\r\n\r\n").encode("ascii")
        sock.sendall(payload)

        header_bytes, _leftover = _read_http_headers(sock)
        status_line = header_bytes.split(b"\r\n", 1)[0].decode("latin-1", errors="replace")
        parts = status_line.split(" ", 2)
        code = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 0
        if code == 407:
            raise ProxyConnectionError("HTTP 代理认证失败 (407 Proxy Authentication Required)。")
        if code != 200:
            raise ProxyConnectionError(f"HTTP 代理 CONNECT 失败: {status_line}")
        return sock
    except Exception:
        try:
            sock.close()
        except OSError:
            pass
        raise


def open_proxy_tunnel(
    proxy: ParsedProxy,
    dest_host: str,
    dest_port: int,
    timeout: float = 15.0,
) -> socket.socket:
    """Open an authenticated or unauthenticated TCP tunnel to dest_host:dest_port via proxy."""
    if proxy.is_socks5:
        return open_socks5_tunnel(proxy, dest_host, dest_port, timeout=timeout)
    return open_http_proxy_tunnel(proxy, dest_host, dest_port, timeout=timeout)


def verify_proxy_connectivity(
    proxy_url: str,
    *,
    timeout: float = 8.0,
    probe_host: str = DEFAULT_PROBE_HOST,
    probe_port: int = DEFAULT_PROBE_PORT,
) -> tuple[bool, int, str]:
    """Fail-closed proxy preflight check (verifies TCP reachability, auth, and CONNECT tunnel)."""
    start = time.monotonic()
    try:
        parsed = parse_proxy_url(proxy_url)
    except ProxyConnectionError as exc:
        return False, 0, str(exc)
    if parsed is None:
        return True, 0, "未配置独立代理（跟随全局设置）"

    sock: socket.socket | None = None
    try:
        sock = open_proxy_tunnel(parsed, probe_host, probe_port, timeout=timeout)
        elapsed_ms = max(1, int((time.monotonic() - start) * 1000))
        return True, elapsed_ms, f"代理可用 ({parsed.masked_url} · {elapsed_ms}ms)"
    except ProxyConnectionError as exc:
        elapsed_ms = max(1, int((time.monotonic() - start) * 1000))
        return False, elapsed_ms, str(exc)
    except Exception as exc:
        elapsed_ms = max(1, int((time.monotonic() - start) * 1000))
        return False, elapsed_ms, f"代理校验失败 ({parsed.masked_url}): {exc}"
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def ensure_proxy_ready(
    proxy_url: str,
    *,
    timeout: float = 8.0,
    probe_host: str = DEFAULT_PROBE_HOST,
    probe_port: int = DEFAULT_PROBE_PORT,
) -> ParsedProxy | None:
    """Validate and preflight-check an account proxy; raises ProxyConnectionError on any failure."""
    parsed = parse_proxy_url(proxy_url)
    if parsed is None:
        return None
    ok, _ms, detail = verify_proxy_connectivity(
        proxy_url,
        timeout=timeout,
        probe_host=probe_host,
        probe_port=probe_port,
    )
    if not ok:
        raise ProxyConnectionError(f"独立代理不可用，已严格中止任务防止泄露真实 IP：{detail}")
    return parsed


def _pump_bidirectional(a: socket.socket, b: socket.socket, idle_timeout: float = 120.0) -> None:
    """Relay bytes between two sockets until either side closes."""
    a.settimeout(idle_timeout)
    b.settimeout(idle_timeout)

    def _pipe(src: socket.socket, dst: socket.socket) -> None:
        try:
            while True:
                data = src.recv(16384)
                if not data:
                    break
                dst.sendall(data)
        except OSError:
            pass
        finally:
            try:
                dst.shutdown(socket.SHUT_WR)
            except OSError:
                pass

    t1 = threading.Thread(target=_pipe, args=(a, b), daemon=True)
    t2 = threading.Thread(target=_pipe, args=(b, a), daemon=True)
    t1.start()
    t2.start()
    t1.join()
    t2.join()


class _RelayTCPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address, handler_cls, upstream: ParsedProxy, logger: logging.Logger):
        self.upstream = upstream
        self.logger = logger
        super().__init__(server_address, handler_cls)


class _RelayRequestHandler(socketserver.BaseRequestHandler):
    """Handles local HTTP proxy & CONNECT requests from Edge and forwards to upstream proxy."""

    def handle(self) -> None:
        client: socket.socket = self.request
        upstream_cfg: ParsedProxy = self.server.upstream  # type: ignore[attr-defined]
        upstream_sock: socket.socket | None = None
        try:
            client.settimeout(15.0)
            header_bytes, leftover = _read_http_headers(client)
            lines = header_bytes.split(b"\r\n")
            if not lines:
                return
            req_line = lines[0].decode("latin-1", errors="replace")
            parts = req_line.split(" ")
            if len(parts) < 3:
                return
            method, target, http_ver = parts[0].upper(), parts[1], parts[2]

            if method == "CONNECT":
                dest_host, dest_port = self._parse_host_port(target, 443)
                try:
                    upstream_sock = open_proxy_tunnel(upstream_cfg, dest_host, dest_port, timeout=15.0)
                except ProxyConnectionError as exc:
                    msg = f"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nX-Proxy-Error: {str(exc)[:120]}\r\n\r\n"
                    try:
                        client.sendall(msg.encode("latin-1", errors="replace"))
                    except OSError:
                        pass
                    return
                client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                if leftover:
                    upstream_sock.sendall(leftover)
                _pump_bidirectional(client, upstream_sock)
                return

            # Plain HTTP request forwarding
            if upstream_cfg.is_socks5:
                parsed_target = urllib.parse.urlsplit(target)
                dest_host = parsed_target.hostname or ""
                dest_port = parsed_target.port or 80
                if not dest_host:
                    return
                path = parsed_target.path or "/"
                if parsed_target.query:
                    path = f"{path}?{parsed_target.query}"
                upstream_sock = open_socks5_tunnel(upstream_cfg, dest_host, dest_port, timeout=15.0)
                rebuilt = [f"{method} {path} {http_ver}".encode("latin-1")]
                for hline in lines[1:]:
                    if not hline:
                        continue
                    low = hline.lower()
                    if low.startswith(b"proxy-connection:") or low.startswith(b"proxy-authorization:"):
                        continue
                    rebuilt.append(hline)
                upstream_sock.sendall(b"\r\n".join(rebuilt) + b"\r\n\r\n" + leftover)
                _pump_bidirectional(client, upstream_sock)
            else:
                upstream_sock = socket.create_connection((upstream_cfg.host, upstream_cfg.port), timeout=15.0)
                if upstream_cfg.scheme == "https":
                    ctx = ssl.create_default_context()
                    upstream_sock = ctx.wrap_socket(upstream_sock, server_hostname=upstream_cfg.host)
                rebuilt = [lines[0]]
                for hline in lines[1:]:
                    if not hline:
                        continue
                    if hline.lower().startswith(b"proxy-authorization:"):
                        continue
                    rebuilt.append(hline)
                if upstream_cfg.has_auth:
                    rebuilt.append(f"Proxy-Authorization: {upstream_cfg.basic_auth_header}".encode("ascii"))
                upstream_sock.sendall(b"\r\n".join(rebuilt) + b"\r\n\r\n" + leftover)
                _pump_bidirectional(client, upstream_sock)
        except OSError:
            pass
        finally:
            if upstream_sock is not None:
                try:
                    upstream_sock.close()
                except OSError:
                    pass

    @staticmethod
    def _parse_host_port(authority: str, default_port: int) -> tuple[str, int]:
        if authority.startswith("["):
            end_bracket = authority.find("]")
            host = authority[1:end_bracket] if end_bracket > 0 else authority
            rest = authority[end_bracket + 1 :] if end_bracket > 0 else ""
            port = int(rest[1:]) if rest.startswith(":") and rest[1:].isdigit() else default_port
            return host, port
        if ":" in authority:
            host, port_str = authority.rsplit(":", 1)
            if port_str.isdigit():
                return host, int(port_str)
        return authority, default_port


class LocalProxyRelay:
    """Loopback proxy relay so Edge can use authenticated HTTP/SOCKS5 proxies silently."""

    def __init__(self, upstream: ParsedProxy, logger: logging.Logger | None = None) -> None:
        self.upstream = upstream
        self.logger = logger or logging.getLogger("bing_rewards")
        self._server: _RelayTCPServer | None = None
        self._thread: threading.Thread | None = None
        self.port: int = 0

    @property
    def listen_url(self) -> str:
        return f"http://127.0.0.1:{self.port}" if self.port else ""

    def start(self) -> str:
        if self._server is not None:
            return self.listen_url
        server = _RelayTCPServer(("127.0.0.1", 0), _RelayRequestHandler, self.upstream, self.logger)
        self.port = int(server.server_address[1])
        self._server = server
        self._thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.25},
            name=f"ProxyRelay-{self.port}",
            daemon=True,
        )
        self._thread.start()
        return self.listen_url

    def stop(self) -> None:
        server = self._server
        self._server = None
        if server is not None:
            try:
                server.shutdown()
            except Exception:
                pass
            try:
                server.server_close()
            except Exception:
                pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        self._thread = None
        self.port = 0
