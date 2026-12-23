"""Zero-dependency Chrome DevTools Protocol (CDP) client over stdlib RFC6455 WebSocket."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import struct
import threading
import time
import urllib.parse
from typing import Any

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class CDPError(RuntimeError):
    """Raised when CDP communication or command execution fails."""


class LocalWebSocket:
    """Minimal, RFC6455-compliant blocking WebSocket client for localhost CDP."""

    def __init__(self, ws_url: str, timeout: float = 20.0) -> None:
        parsed = urllib.parse.urlparse(ws_url)
        if parsed.scheme != "ws":
            raise CDPError(f"Unsupported WebSocket scheme: {parsed.scheme}")
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 80
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        self._sock = socket.create_connection((host, port), timeout=timeout)
        self._sock.settimeout(timeout)
        self._buf = bytearray()
        self._closed = False
        self._handshake(host, port, path)

    def _handshake(self, host: str, port: int, path: str) -> None:
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        expected_accept = base64.b64encode(
            hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()
        ).decode("ascii")

        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self._sock.sendall(req.encode("ascii"))

        header_end = -1
        while header_end < 0:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise CDPError("WebSocket closed during handshake")
            self._buf.extend(chunk)
            header_end = self._buf.find(b"\r\n\r\n")

        raw_headers = bytes(self._buf[:header_end]).decode("latin-1")
        del self._buf[: header_end + 4]

        lines = raw_headers.split("\r\n")
        if not lines or "101" not in lines[0]:
            raise CDPError(f"WebSocket handshake failed: {lines[0] if lines else 'empty'}")

        accept_ok = False
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                if k.strip().lower() == "sec-websocket-accept" and v.strip() == expected_accept:
                    accept_ok = True
                    break
        if not accept_ok:
            raise CDPError("Invalid Sec-WebSocket-Accept header")

    def _read_exact(self, n: int, deadline: float | None = None) -> bytes:
        while len(self._buf) < n:
            if deadline is not None:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError("WebSocket read timed out")
                self._sock.settimeout(rem)
            try:
                chunk = self._sock.recv(max(4096, n - len(self._buf)))
            except (TimeoutError, socket.timeout) as exc:
                raise TimeoutError("WebSocket read timed out") from exc
            if not chunk:
                self._closed = True
                raise CDPError("WebSocket connection closed by peer")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _send_frame(self, opcode: int, payload: bytes, *, allow_closing: bool = False) -> None:
        if self._closed and not allow_closing:
            raise CDPError("WebSocket is closed")
        header = bytearray()
        header.append(0x80 | (opcode & 0x0F))
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))

        mask = os.urandom(4)
        header.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def send_text(self, text: str) -> None:
        self._send_frame(0x1, text.encode("utf-8"))

    def recv_text(self, timeout: float = 20.0) -> str:
        deadline = time.monotonic() + max(0.01, timeout)
        fragments: list[bytes] = []
        in_frame = False
        try:
            while True:
                b1, b2 = self._read_exact(2, deadline=deadline)
                in_frame = True
                fin = bool(b1 & 0x80)
                opcode = b1 & 0x0F
                masked = bool(b2 & 0x80)
                length = b2 & 0x7F

                if length == 126:
                    length = struct.unpack("!H", self._read_exact(2, deadline=deadline))[0]
                elif length == 127:
                    length = struct.unpack("!Q", self._read_exact(8, deadline=deadline))[0]

                mask_key = self._read_exact(4, deadline=deadline) if masked else b""
                payload = self._read_exact(length, deadline=deadline)
                in_frame = False
                if masked:
                    payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))

                if opcode == 0x8:  # CLOSE
                    self._closed = True
                    raise CDPError("WebSocket closed by browser")
                if opcode == 0x9:  # PING -> PONG
                    self._send_frame(0xA, payload)
                    continue
                if opcode == 0xA:  # PONG
                    continue

                fragments.append(payload)
                if fin:
                    return b"".join(fragments).decode("utf-8", errors="replace")
        except TimeoutError:
            if in_frame or fragments:
                # Stream header/fragments partially consumed; mark closed to prevent frame desync
                self._closed = True
                try:
                    self._sock.close()
                except Exception:
                    pass
            raise

    def close(self) -> None:
        if self._closed:
            return
        try:
            self._send_frame(0x8, b"", allow_closing=True)
        except Exception:
            pass
        self._closed = True
        try:
            self._sock.close()
        except Exception:
            pass


class CDPPageClient:
    """Lightweight CDP session attached to a single Edge page target."""

    def __init__(self, ws_url: str, target_id: str, timeout: float = 20.0) -> None:
        self.ws_url = ws_url
        self.target_id = target_id
        self._ws = LocalWebSocket(ws_url, timeout=timeout)
        self._lock = threading.RLock()
        self._next_id = 1
        self._closed = False
        self._mouse_x: float = 320.0
        self._mouse_y: float = 240.0

    @property
    def is_closed(self) -> bool:
        return self._closed or self._ws._closed

    def send(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        timeout: float = 20.0,
    ) -> dict[str, Any]:
        with self._lock:
            if self.is_closed:
                raise CDPError("CDP session is closed")
            req_id = self._next_id
            self._next_id += 1
            payload = {"id": req_id, "method": method, "params": params or {}}
            self._ws.send_text(json.dumps(payload, ensure_ascii=False))

            deadline = time.monotonic() + timeout
            while True:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError(f"CDP command timed out: {method}")
                raw = self._ws.recv_text(timeout=rem)
                msg = json.loads(raw)
                if msg.get("id") == req_id:
                    if "error" in msg:
                        raise CDPError(f"CDP error in {method}: {msg['error']}")
                    return msg.get("result", {})

    def enable_domains(self) -> None:
        self.send("Page.enable")
        self.send("Network.enable")
        # Keep page focused logically even when Edge is minimized or Windows is locked (Win+L)
        try:
            self.send("Emulation.setFocusEmulationEnabled", {"enabled": True})
        except Exception:
            pass

    def navigate(self, url: str, wait_ready_timeout: float = 25.0) -> None:
        self.send("Page.navigate", {"url": url}, timeout=wait_ready_timeout)
        self.wait_dom_ready(timeout=wait_ready_timeout)

    def wait_dom_ready(self, timeout: float = 20.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                state = self.evaluate("document.readyState", timeout=5.0)
                if state in ("interactive", "complete"):
                    return
            except Exception:
                pass
            time.sleep(0.2)

    def evaluate(self, expression: str, *, await_promise: bool = False, timeout: float = 15.0) -> Any:
        res = self.send(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": await_promise,
            },
            timeout=timeout,
        )
        if "exceptionDetails" in res:
            raise CDPError(f"JS exception: {res['exceptionDetails']}")
        return res.get("result", {}).get("value")

    def get_url(self) -> str:
        try:
            return str(self.evaluate("window.location.href", timeout=5.0) or "")
        except Exception:
            return ""

    def get_title(self) -> str:
        try:
            return str(self.evaluate("document.title", timeout=5.0) or "")
        except Exception:
            return ""

    def get_cookies(self, urls: list[str] | None = None) -> list[dict[str, Any]]:
        params = {"urls": urls} if urls else {}
        res = self.send("Network.getCookies", params, timeout=10.0)
        cookies = res.get("cookies", [])
        return cookies if isinstance(cookies, list) else []

    def mouse_move(self, x: float, y: float, steps: int = 1) -> None:
        if steps <= 1:
            self.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
            self._mouse_x, self._mouse_y = x, y
            return
        sx, sy = self._mouse_x, self._mouse_y
        for i in range(1, steps + 1):
            t = i / steps
            cx = sx + (x - sx) * t
            cy = sy + (y - sy) * t
            self.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": cx, "y": cy})
            time.sleep(0.012)
        self._mouse_x, self._mouse_y = x, y

    def mouse_click(self, x: float, y: float) -> None:
        self.mouse_move(x, y, steps=4)
        self.send(
            "Input.dispatchMouseEvent",
            {"type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 1},
        )
        self.send(
            "Input.dispatchMouseEvent",
            {"type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1},
        )

    def mouse_wheel(self, x: float, y: float, delta_y: float) -> None:
        self.send(
            "Input.dispatchMouseEvent",
            {"type": "mouseWheel", "x": x, "y": y, "deltaX": 0, "deltaY": delta_y},
        )

    def insert_text(self, text: str) -> None:
        self.send("Input.insertText", {"text": text})

    def press_key(
        self,
        key: str,
        code: str,
        key_code: int,
        modifiers: int = 0,
        text: str = "",
    ) -> None:
        key_text = text or ("\r" if key == "Enter" else "")
        down_params: dict[str, Any] = {
            "type": "keyDown" if key_text else "rawKeyDown",
            "key": key,
            "code": code,
            "windowsVirtualKeyCode": key_code,
            "nativeVirtualKeyCode": key_code,
            "modifiers": modifiers,
        }
        if key_text:
            down_params["text"] = key_text
            down_params["unmodifiedText"] = key_text
        self.send("Input.dispatchKeyEvent", down_params)
        self.send(
            "Input.dispatchKeyEvent",
            {
                "type": "keyUp",
                "key": key,
                "code": code,
                "windowsVirtualKeyCode": key_code,
                "nativeVirtualKeyCode": key_code,
                "modifiers": modifiers,
            },
        )

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._ws.close()
