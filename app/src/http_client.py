"""Zero-dependency HTTP client built on Python standard library urllib."""

from __future__ import annotations

import gzip
import http.client
import json
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

from .exceptions import ProxyConnectionError
from .proxy_utils import ParsedProxy, open_proxy_tunnel, parse_proxy_url

TRANSIENT_HTTP_EXCEPTIONS = (
    TimeoutError,
    OSError,
    urllib.error.URLError,
    http.client.HTTPException,
)
RETRYABLE_HTTP_STATUS_CODES = (429, 500, 502, 503, 504)


def _safe_decompress_gzip(raw: bytes) -> bytes:
    if not raw:
        return raw
    try:
        return gzip.decompress(raw)
    except (OSError, EOFError):
        return raw


def _sleep_cancelable(seconds: float, stop_event: threading.Event | None) -> None:
    if seconds <= 0:
        return
    if stop_event is None:
        time.sleep(seconds)
    else:
        stop_event.wait(seconds)


@dataclass
class HttpResponse:
    """Minimal HTTP response object compatible with JSON/text workflows."""

    status_code: int
    text: str
    headers: dict[str, str]

    def json(self) -> Any:
        return json.loads(self.text)


def _build_proxy_opener(parsed_proxy: ParsedProxy) -> urllib.request.OpenerDirector:
    """Build a fail-closed urllib opener routing strictly through parsed_proxy (HTTP/HTTPS/SOCKS5)."""

    class _TunneledHTTPSConnection(http.client.HTTPSConnection):
        def connect(self) -> None:
            raw_sock = open_proxy_tunnel(parsed_proxy, self.host, int(self.port), timeout=self.timeout or 15.0)
            ctx = self._context if hasattr(self, "_context") and self._context is not None else ssl.create_default_context()
            self.sock = ctx.wrap_socket(raw_sock, server_hostname=self.host)

    class _TunneledHTTPSHandler(urllib.request.HTTPSHandler):
        def https_open(self, req: urllib.request.Request):
            return self.do_open(_TunneledHTTPSConnection, req, context=ssl.create_default_context())

    if parsed_proxy.is_socks5:
        class _Socks5HTTPConnection(http.client.HTTPConnection):
            def connect(self) -> None:
                self.sock = open_proxy_tunnel(
                    parsed_proxy, self.host, int(self.port), timeout=self.timeout or 15.0
                )

        class _Socks5HTTPHandler(urllib.request.HTTPHandler):
            def http_open(self, req: urllib.request.Request):
                return self.do_open(_Socks5HTTPConnection, req)

        return urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            _Socks5HTTPHandler(),
            _TunneledHTTPSHandler(),
        )

    # HTTP/HTTPS upstream proxy: plain HTTP via ProxyHandler (with auth), HTTPS via fail-closed CONNECT tunnel
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": parsed_proxy.raw_url}),
        _TunneledHTTPSHandler(),
    )


def http_request(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    data: dict[str, Any] | bytes | None = None,
    json_body: Any | None = None,
    timeout: float = 15.0,
    bypass_proxy: bool = True,
    proxy_url: str = "",
    retries: int = 0,
    retry_delay: float = 1.5,
    stop_event: threading.Event | None = None,
) -> HttpResponse:
    """Execute an HTTP request using stdlib urllib with optional per-account proxy, proxy bypass, and retries."""
    req_headers = {"Accept-Encoding": "gzip"}
    if headers:
        req_headers.update(headers)

    body_bytes: bytes | None = None
    if json_body is not None:
        body_bytes = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json; charset=UTF-8")
    elif isinstance(data, dict):
        body_bytes = urllib.parse.urlencode(data).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/x-www-form-urlencoded")
    elif isinstance(data, bytes):
        body_bytes = data

    parsed_proxy = parse_proxy_url(proxy_url) if str(proxy_url or "").strip() else None
    if parsed_proxy is not None:
        opener = _build_proxy_opener(parsed_proxy)
    else:
        opener = (
            urllib.request.build_opener(urllib.request.ProxyHandler({}))
            if bypass_proxy
            else urllib.request.build_opener()
        )

    max_attempts = max(0, int(retries)) + 1
    for attempt in range(max_attempts):
        if stop_event is not None and stop_event.is_set():
            raise TimeoutError("HTTP request cancelled")
        req = urllib.request.Request(
            url=url,
            data=body_bytes,
            headers=req_headers,
            method=method.upper(),
        )
        try:
            with opener.open(req, timeout=timeout) as resp:
                raw = resp.read()
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                if "gzip" in resp_headers.get("content-encoding", "").lower():
                    raw = _safe_decompress_gzip(raw)
                text = raw.decode("utf-8", errors="replace")
                return HttpResponse(status_code=int(resp.status), text=text, headers=resp_headers)
        except ProxyConnectionError:
            # Fail-closed: never silently fall back to direct when a dedicated proxy fails
            raise
        except urllib.error.HTTPError as err:
            raw = b""
            try:
                raw = err.read()
                if "gzip" in (err.headers.get("Content-Encoding") or "").lower():
                    raw = _safe_decompress_gzip(raw)
            except Exception:
                pass
            resp_headers = {k.lower(): v for k, v in (err.headers.items() if err.headers else [])}
            status_code = int(err.code)
            if status_code in RETRYABLE_HTTP_STATUS_CODES and attempt + 1 < max_attempts:
                retry_after = 0.0
                ra_val = resp_headers.get("retry-after", "").strip()
                if ra_val.isdigit():
                    retry_after = min(15.0, float(int(ra_val)))
                delay = max(retry_after, retry_delay * (attempt + 1))
                _sleep_cancelable(delay, stop_event)
                continue
            return HttpResponse(
                status_code=status_code,
                text=raw.decode("utf-8", errors="replace"),
                headers=resp_headers,
            )
        except TRANSIENT_HTTP_EXCEPTIONS:
            if attempt + 1 >= max_attempts:
                raise
            _sleep_cancelable(retry_delay * (attempt + 1), stop_event)

    raise RuntimeError("Unreachable HTTP retry state")
