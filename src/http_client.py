"""Zero-dependency HTTP client built on Python standard library urllib."""

from __future__ import annotations

import gzip
import http.client
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

TRANSIENT_HTTP_EXCEPTIONS = (
    TimeoutError,
    OSError,
    urllib.error.URLError,
    http.client.HTTPException,
)


@dataclass
class HttpResponse:
    """Minimal HTTP response object compatible with JSON/text workflows."""

    status_code: int
    text: str
    headers: dict[str, str]

    def json(self) -> Any:
        return json.loads(self.text)


def http_request(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    data: dict[str, Any] | bytes | None = None,
    json_body: Any | None = None,
    timeout: float = 15.0,
    bypass_proxy: bool = True,
    retries: int = 0,
    retry_delay: float = 1.5,
) -> HttpResponse:
    """Execute an HTTP request using stdlib urllib with optional proxy bypass and transient retries."""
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

    opener = (
        urllib.request.build_opener(urllib.request.ProxyHandler({}))
        if bypass_proxy
        else urllib.request.build_opener()
    )

    max_attempts = max(0, int(retries)) + 1
    for attempt in range(max_attempts):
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
                if resp_headers.get("content-encoding", "").lower() == "gzip":
                    raw = gzip.decompress(raw)
                text = raw.decode("utf-8", errors="replace")
                return HttpResponse(status_code=int(resp.status), text=text, headers=resp_headers)
        except urllib.error.HTTPError as err:
            raw = b""
            try:
                raw = err.read()
                if (err.headers.get("Content-Encoding") or "").lower() == "gzip":
                    raw = gzip.decompress(raw)
            except Exception:
                pass
            resp_headers = {k.lower(): v for k, v in (err.headers.items() if err.headers else [])}
            return HttpResponse(
                status_code=int(err.code),
                text=raw.decode("utf-8", errors="replace"),
                headers=resp_headers,
            )
        except TRANSIENT_HTTP_EXCEPTIONS:
            if attempt + 1 >= max_attempts:
                raise
            time.sleep(retry_delay * (attempt + 1))

    raise RuntimeError("Unreachable HTTP retry state")
