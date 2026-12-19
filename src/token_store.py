"""Windows DPAPI encrypted storage for Microsoft Mobile OAuth tokens."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import json
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from .paths import TOKEN_PATH, ensure_directories

CRYPTPROTECT_UI_FORBIDDEN = 0x01


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


_P_DATA_BLOB = ctypes.POINTER(_DATA_BLOB)


def _setup_dpapi_win32():
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    crypt32.CryptProtectData.argtypes = [
        _P_DATA_BLOB,
        wintypes.LPCWSTR,
        _P_DATA_BLOB,
        wintypes.LPVOID,
        wintypes.LPVOID,
        wintypes.DWORD,
        _P_DATA_BLOB,
    ]
    crypt32.CryptProtectData.restype = wintypes.BOOL
    crypt32.CryptUnprotectData.argtypes = [
        _P_DATA_BLOB,
        ctypes.POINTER(wintypes.LPWSTR),
        _P_DATA_BLOB,
        wintypes.LPVOID,
        wintypes.LPVOID,
        wintypes.DWORD,
        _P_DATA_BLOB,
    ]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    kernel32.LocalFree.restype = wintypes.HLOCAL
    return crypt32, kernel32


def _dpapi_protect(plaintext: bytes) -> bytes:
    """Encrypt bytes using Windows DPAPI bound to current user account."""
    if not plaintext:
        return b""
    crypt32, kernel32 = _setup_dpapi_win32()

    in_buf = ctypes.create_string_buffer(plaintext, len(plaintext))
    in_blob = _DATA_BLOB(len(plaintext), in_buf)
    out_blob = _DATA_BLOB()

    ok = crypt32.CryptProtectData(
        ctypes.byref(in_blob),
        "BingRewardsOAuthToken",
        None,
        None,
        None,
        CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    )
    if not ok:
        raise OSError("Windows DPAPI CryptProtectData failed")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def _dpapi_unprotect(ciphertext: bytes) -> bytes:
    """Decrypt bytes previously protected by Windows DPAPI."""
    if not ciphertext:
        return b""
    crypt32, kernel32 = _setup_dpapi_win32()

    in_buf = ctypes.create_string_buffer(ciphertext, len(ciphertext))
    in_blob = _DATA_BLOB(len(ciphertext), in_buf)
    out_blob = _DATA_BLOB()

    ok = crypt32.CryptUnprotectData(
        ctypes.byref(in_blob),
        None,
        None,
        None,
        None,
        CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    )
    if not ok:
        raise OSError("Windows DPAPI CryptUnprotectData failed")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


@dataclass
class OAuthTokenData:
    """Stored Microsoft Mobile Rewards OAuth token payload."""

    access_token: str
    refresh_token: str
    expires_at: float
    token_type: str = "Bearer"
    scope: str = ""
    updated_at: float = 0.0

    def is_access_valid(self, buffer_seconds: int = 120) -> bool:
        return bool(self.access_token) and time.time() < (self.expires_at - buffer_seconds)


class TokenStore:
    """Encrypted persistence for OAuthTokenData using Windows DPAPI."""

    def __init__(self, path: Path = TOKEN_PATH) -> None:
        self.path = path

    def exists(self) -> bool:
        return self.path.is_file()

    def is_valid_stored(self) -> bool:
        """Return True only if the encrypted token file exists, decrypts cleanly, and has a refresh token."""
        token = self.load()
        return bool(token and token.refresh_token)

    def save(self, token: OAuthTokenData) -> None:
        ensure_directories()
        token.updated_at = time.time()
        raw = json.dumps(asdict(token), ensure_ascii=False).encode("utf-8")
        encrypted = _dpapi_protect(raw)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_bytes(encrypted)

    def load(self) -> OAuthTokenData | None:
        if not self.path.is_file():
            return None
        try:
            encrypted = self.path.read_bytes()
            raw = _dpapi_unprotect(encrypted)
            data = json.loads(raw.decode("utf-8"))
            return OAuthTokenData(
                access_token=str(data.get("access_token", "")),
                refresh_token=str(data.get("refresh_token", "")),
                expires_at=float(data.get("expires_at", 0.0)),
                token_type=str(data.get("token_type", "Bearer")),
                scope=str(data.get("scope", "")),
                updated_at=float(data.get("updated_at", 0.0)),
            )
        except Exception:
            return None

    def clear(self) -> None:
        if self.path.exists():
            try:
                self.path.unlink()
            except OSError:
                pass
