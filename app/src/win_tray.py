"""Zero-dependency Windows native system tray icon using ctypes (Shell_NotifyIconW)."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import logging
import struct
import sys
import threading
from typing import Callable

# 64-bit safe Win32 scalar aliases
LRESULT = ctypes.c_ssize_t
WPARAM = ctypes.c_size_t
LPARAM = ctypes.c_ssize_t
HICON = wintypes.HANDLE
HCURSOR = wintypes.HANDLE
HBRUSH = wintypes.HANDLE
HMENU = wintypes.HANDLE
HINSTANCE = wintypes.HANDLE
HWND = wintypes.HANDLE

WM_NULL = 0x0000
WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_TIMER = 0x0113
WM_USER = 0x0400
WM_TRAYICON = WM_USER + 20
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205
NIN_BALLOONUSERCLICK = WM_USER + 5
TRAY_RETRY_TIMER_ID = 1
TRAY_WINDOW_TITLE = "BingRewardsAssistantTrayHost"
ASFW_ANY = 0xFFFFFFFF

NIM_ADD = 0x00000000
NIM_MODIFY = 0x00000001
NIM_DELETE = 0x00000002

NIF_MESSAGE = 0x00000001
NIF_ICON = 0x00000002
NIF_TIP = 0x00000004
NIF_INFO = 0x00000010
NIIF_INFO = 0x00000001
NIIF_WARNING = 0x00000002

MF_STRING = 0x00000000
MF_SEPARATOR = 0x00000800
TPM_LEFTALIGN = 0x0000
TPM_RIGHTBUTTON = 0x0002
TPM_BOTTOMALIGN = 0x0020
TPM_RETURNCMD = 0x0100

IDI_APPLICATION = 32512

WNDPROC = ctypes.WINFUNCTYPE(LRESULT, HWND, wintypes.UINT, WPARAM, LPARAM)


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", HINSTANCE),
        ("hIcon", HICON),
        ("hCursor", HCURSOR),
        ("hbrBackground", HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", HICON),
    ]


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", HICON),
        ("szTip", wintypes.WCHAR * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256),
        ("uVersion", wintypes.UINT),
        ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", GUID),
        ("hBalloonIcon", HICON),
    ]


class POINT(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


_user32 = ctypes.windll.user32
_gdi32 = ctypes.windll.gdi32
_shell32 = ctypes.WinDLL("shell32", use_last_error=True)
_kernel32 = ctypes.windll.kernel32

_DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = ctypes.c_void_p(-4)
_dpi_awareness_mode: str | None = None


def enable_windows_dpi_awareness() -> str:
    """Enable native Windows High-DPI rendering before any Tk/Win32 window is created."""
    global _dpi_awareness_mode
    if _dpi_awareness_mode is not None:
        return _dpi_awareness_mode
    if sys.platform != "win32":
        _dpi_awareness_mode = "non-win32"
        return _dpi_awareness_mode

    # 1. Windows 10 1703+ / Windows 11: Per-Monitor V2 (sharp fonts, titlebar, dialogs on every display)
    try:
        set_ctx = _user32.SetProcessDpiAwarenessContext
        set_ctx.argtypes = [ctypes.c_void_p]
        set_ctx.restype = wintypes.BOOL
        if set_ctx(_DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2):
            _dpi_awareness_mode = "per_monitor_v2"
            return _dpi_awareness_mode
    except Exception:
        pass

    # 2. Windows 8.1+: shcore.SetProcessDpiAwareness (2=Per-Monitor, 1=System)
    try:
        shcore = ctypes.windll.shcore
        shcore.SetProcessDpiAwareness.argtypes = [ctypes.c_int]
        shcore.SetProcessDpiAwareness.restype = ctypes.c_long
        for level, name in ((2, "per_monitor"), (1, "system")):
            hr = int(shcore.SetProcessDpiAwareness(level))
            if hr == 0:
                _dpi_awareness_mode = name
                return _dpi_awareness_mode
            if (hr & 0xFFFFFFFF) == 0x80070005:  # E_ACCESSDENIED: already configured
                _dpi_awareness_mode = "already_set"
                return _dpi_awareness_mode
    except Exception:
        pass

    # 3. Legacy Vista/Win7 fallback
    try:
        _user32.SetProcessDPIAware.argtypes = []
        _user32.SetProcessDPIAware.restype = wintypes.BOOL
        if _user32.SetProcessDPIAware():
            _dpi_awareness_mode = "legacy_system"
            return _dpi_awareness_mode
    except Exception:
        pass

    _dpi_awareness_mode = "unaware"
    return _dpi_awareness_mode


def get_window_dpi(tk_root=None) -> int:
    """Return the effective Windows DPI for the given Tk window (or system), clamped to [96, 384]."""
    if sys.platform != "win32":
        return 96
    dpi = 0
    if tk_root is not None:
        try:
            tk_root.update_idletasks()
            hwnd = _user32.GetParent(tk_root.winfo_id()) or tk_root.winfo_id()
            if hwnd:
                get_win_dpi = _user32.GetDpiForWindow
                get_win_dpi.argtypes = [HWND]
                get_win_dpi.restype = wintypes.UINT
                dpi = int(get_win_dpi(hwnd))
        except Exception:
            dpi = 0
    if dpi <= 0:
        try:
            get_sys_dpi = _user32.GetDpiForSystem
            get_sys_dpi.argtypes = []
            get_sys_dpi.restype = wintypes.UINT
            dpi = int(get_sys_dpi())
        except Exception:
            dpi = 0
    if dpi <= 0:
        try:
            hdc = _user32.GetDC(None)
            if hdc:
                try:
                    dpi = int(_gdi32.GetDeviceCaps(hdc, 88))  # LOGPIXELSX
                finally:
                    _user32.ReleaseDC(None, hdc)
        except Exception:
            dpi = 0
    if dpi <= 0:
        return 96
    return max(96, min(384, dpi))

_user32.DefWindowProcW.argtypes = [HWND, wintypes.UINT, WPARAM, LPARAM]
_user32.DefWindowProcW.restype = LRESULT
_user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
_user32.RegisterClassExW.restype = wintypes.ATOM
_user32.CreateWindowExW.argtypes = [
    wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    HWND, HMENU, HINSTANCE, wintypes.LPVOID,
]
_user32.CreateWindowExW.restype = HWND
_user32.DestroyWindow.argtypes = [HWND]
_user32.DestroyWindow.restype = wintypes.BOOL
_user32.PostMessageW.argtypes = [HWND, wintypes.UINT, WPARAM, LPARAM]
_user32.PostMessageW.restype = wintypes.BOOL
_user32.PostQuitMessage.argtypes = [ctypes.c_int]
_user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), HWND, wintypes.UINT, wintypes.UINT]
_user32.GetMessageW.restype = wintypes.BOOL
_user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
_user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
_user32.DispatchMessageW.restype = LRESULT
_user32.CreatePopupMenu.restype = HMENU
_user32.AppendMenuW.argtypes = [HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
_user32.AppendMenuW.restype = wintypes.BOOL
_user32.DestroyMenu.argtypes = [HMENU]
_user32.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
_user32.SetForegroundWindow.argtypes = [HWND]
_user32.TrackPopupMenu.argtypes = [
    HMENU, wintypes.UINT, ctypes.c_int, ctypes.c_int,
    ctypes.c_int, HWND, wintypes.LPVOID,
]
_user32.TrackPopupMenu.restype = wintypes.BOOL
_user32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
_user32.RegisterWindowMessageW.restype = wintypes.UINT
_user32.SetTimer.argtypes = [HWND, WPARAM, wintypes.UINT, wintypes.LPVOID]
_user32.SetTimer.restype = WPARAM
_user32.KillTimer.argtypes = [HWND, WPARAM]
_user32.KillTimer.restype = wintypes.BOOL
_user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
_user32.FindWindowW.restype = HWND
_user32.AllowSetForegroundWindow.argtypes = [wintypes.DWORD]
_user32.AllowSetForegroundWindow.restype = wintypes.BOOL
_user32.SendMessageW.argtypes = [HWND, wintypes.UINT, WPARAM, LPARAM]
_user32.SendMessageW.restype = LRESULT
_user32.GetParent.argtypes = [HWND]
_user32.GetParent.restype = HWND
_user32.CreateIconFromResourceEx.argtypes = [
    ctypes.c_char_p, wintypes.DWORD, wintypes.BOOL,
    wintypes.DWORD, ctypes.c_int, ctypes.c_int, wintypes.UINT,
]
_user32.CreateIconFromResourceEx.restype = HICON
_user32.DestroyIcon.argtypes = [HICON]
_user32.LoadIconW.argtypes = [HINSTANCE, wintypes.LPCWSTR]
_user32.LoadIconW.restype = HICON
_user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
_user32.GetAsyncKeyState.restype = ctypes.c_short
_user32.GetSystemMetrics.argtypes = [ctypes.c_int]
_user32.GetSystemMetrics.restype = ctypes.c_int
_kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
_kernel32.GetModuleHandleW.restype = HINSTANCE
_shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
_shell32.Shell_NotifyIconW.restype = wintypes.BOOL

WM_TASKBARCREATED = _user32.RegisterWindowMessageW("TaskbarCreated")
WM_SHOW_EXISTING_APP = _user32.RegisterWindowMessageW("BingRewardsAssistantShowMain")


def wake_existing_instance() -> bool:
    """Ask an already-running tray host window to reveal and focus the main GUI."""
    hwnd = _user32.FindWindowW(None, TRAY_WINDOW_TITLE)
    if not hwnd:
        return False
    _user32.AllowSetForegroundWindow(ASFW_ANY)
    return bool(_user32.PostMessageW(hwnd, WM_SHOW_EXISTING_APP, 0, 0))


def is_primary_mouse_button_down() -> bool:
    """Return True if the user's primary mouse button is currently held down (e.g. border drag)."""
    try:
        vk = 0x02 if _user32.GetSystemMetrics(23) else 0x01  # SM_SWAPBUTTON -> VK_RBUTTON : VK_LBUTTON
        return bool(_user32.GetAsyncKeyState(vk) & 0x8000)
    except Exception:
        return False


def build_tray_icon_dib(size: int = 32) -> bytes:
    """Build a 32x32 32-bit BGRA Windows icon resource in pure Python stdlib."""
    # BITMAPINFOHEADER (40 bytes): biHeight = size * 2 (XOR + AND)
    header = struct.pack(
        "<IiiHHIIiiII",
        40,
        size,
        size * 2,
        1,
        32,
        0,
        size * size * 4,
        0,
        0,
        0,
        0,
    )
    pixels = bytearray()
    # Bottom-up rows (y = size-1 down to 0)
    for y in range(size - 1, -1, -1):
        for x in range(size):
            # Rounded square mask (radius 6)
            dx = max(0, 6 - x, x - (size - 7))
            dy = max(0, 6 - y, y - (size - 7))
            inside_bg = (2 <= x <= size - 3) and (2 <= y <= size - 3) and (dx * dx + dy * dy <= 36)
            if not inside_bg:
                pixels.extend((0, 0, 0, 0))
                continue

            # Gold reward accent circle at top-right (center 22, 10, r=3.6)
            if (x - 22) ** 2 + (y - 10) ** 2 <= 13:
                pixels.extend((45, 200, 255, 255))  # BGRA gold
                continue

            # Crisp white stylized "B" / ribbon glyph
            is_stem = (9 <= x <= 13) and (7 <= y <= 24)
            is_lower_diag = (13 <= x <= 23) and (15 <= y <= 24) and (abs((y - 23) + (x - 13) * 0.65) <= 2.3)
            is_mid_bar = (13 <= x <= 21) and (14 <= y <= 17)
            if is_stem or is_lower_diag or is_mid_bar:
                pixels.extend((255, 255, 255, 255))
            else:
                pixels.extend((212, 120, 0, 255))  # BGRA Bing blue (#0078D4)

    # AND mask: 1 bit per pixel, padded to 32-bit rows (32px -> 4 bytes/row * 32 = 128 bytes)
    and_mask = bytes(((size + 31) // 32) * 4 * size)
    return header + bytes(pixels) + and_mask


def create_native_hicon() -> HICON:
    """Create a Win32 HICON from programmatic DIB data, falling back to default app icon."""
    try:
        dib = build_tray_icon_dib(32)
        hicon = _user32.CreateIconFromResourceEx(dib, len(dib), True, 0x00030000, 32, 32, 0)
        if hicon:
            return hicon
    except Exception:
        pass
    return _user32.LoadIconW(None, ctypes.cast(IDI_APPLICATION, wintypes.LPCWSTR))


def apply_tk_window_icon(tk_root) -> int | None:
    """Apply the native Rewards HICON to a Tkinter root window's titlebar/taskbar."""
    try:
        tk_root.update_idletasks()
        hwnd = _user32.GetParent(tk_root.winfo_id()) or tk_root.winfo_id()
        hicon = create_native_hicon()
        if hwnd and hicon:
            _user32.SendMessageW(hwnd, 0x0080, 0, hicon)  # WM_SETICON ICON_SMALL
            _user32.SendMessageW(hwnd, 0x0080, 1, hicon)  # WM_SETICON ICON_BIG
            return int(hicon)
    except Exception:
        pass
    return None


def destroy_hicon(hicon: int | None) -> None:
    """Release a Win32 HICON handle safely."""
    if not hicon:
        return
    try:
        _user32.DestroyIcon(hicon)
    except Exception:
        pass


_DWMWA_CLOAK = 13
_GCLP_HBRBACKGROUND = -10
_COLOR_BTNFACE = 15
_GWL_EXSTYLE = -20
_WS_EX_LAYERED = 0x00080000


def _tk_top_hwnd(tk_root) -> int:
    """Return the native outer Win32 HWND for a Tk root window."""
    if sys.platform != "win32":
        return 0
    try:
        tk_root.update_idletasks()
        hwnd = _user32.GetParent(tk_root.winfo_id()) or tk_root.winfo_id()
        return int(hwnd or 0)
    except Exception:
        return 0


def set_tk_window_cloaked(tk_root, cloaked: bool) -> bool:
    """Hide or reveal a Tk window via DWMWA_CLOAK without setting WS_EX_LAYERED.

    Using Tk's ``-alpha 0.0`` leaves ``WS_EX_LAYERED`` permanently attached on
    Windows, causing DWM to flash black blocks whenever the window is later
    restored from the taskbar. ``DWMWA_CLOAK`` avoids layered redirection while
    allowing full first-frame painting before presentation.
    """
    if sys.platform != "win32":
        return False
    hwnd = _tk_top_hwnd(tk_root)
    if not hwnd:
        return False
    try:
        dwmapi = ctypes.windll.dwmapi
        dwmapi.DwmSetWindowAttribute.argtypes = [
            HWND,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long
        flag = wintypes.BOOL(1 if cloaked else 0)
        hr = int(
            dwmapi.DwmSetWindowAttribute(
                HWND(hwnd),
                wintypes.DWORD(_DWMWA_CLOAK),
                ctypes.byref(flag),
                wintypes.DWORD(ctypes.sizeof(flag)),
            )
        )
        return hr == 0
    except Exception:
        return False


def apply_tk_window_backdrop_brush(tk_root) -> bool:
    """Assign system BTNFACE background brush to the Tk top-level window class.

    Tk 8.6 registers its Windows window class with ``hbrBackground = NULL``,
    which leaves DWM surfaces black during taskbar restore before child widgets
    finish painting. Setting ``COLOR_BTNFACE`` ensures unpainted areas match
    the light native window background instead of flashing black blocks.
    """
    if sys.platform != "win32":
        return False
    hwnd = _tk_top_hwnd(tk_root)
    if not hwnd:
        return False
    try:
        is64 = ctypes.sizeof(ctypes.c_void_p) == 8
        set_cls = _user32.SetClassLongPtrW if is64 else _user32.SetClassLongW
        set_cls.argtypes = [HWND, ctypes.c_int, ctypes.c_size_t]
        set_cls.restype = ctypes.c_size_t
        _user32.GetSysColorBrush.argtypes = [ctypes.c_int]
        _user32.GetSysColorBrush.restype = ctypes.c_size_t
        brush = _user32.GetSysColorBrush(_COLOR_BTNFACE)
        if not brush:
            return False
        set_cls(HWND(hwnd), _GCLP_HBRBACKGROUND, brush)
        # Also ensure child Tk container matches BTNFACE brush
        inner_hwnd = int(tk_root.winfo_id() or 0)
        if inner_hwnd and inner_hwnd != hwnd:
            set_cls(HWND(inner_hwnd), _GCLP_HBRBACKGROUND, brush)
        return True
    except Exception:
        return False


def has_tk_window_layered_style(tk_root) -> bool:
    """Inspect whether the Tk top-level HWND has WS_EX_LAYERED attached (for diagnostics/tests)."""
    if sys.platform != "win32":
        return False
    hwnd = _tk_top_hwnd(tk_root)
    if not hwnd:
        return False
    try:
        _user32.GetWindowLongW.argtypes = [HWND, ctypes.c_int]
        _user32.GetWindowLongW.restype = ctypes.c_long
        ex = int(_user32.GetWindowLongW(HWND(hwnd), _GWL_EXSTYLE))
        return bool(ex & _WS_EX_LAYERED)
    except Exception:
        return False


class WindowsTrayIcon:
    """Native Windows system tray icon with menu, double/left click restore, and notifications."""

    _CMD_SHOW = 1001
    _CMD_START = 1002
    _CMD_PAUSE = 1003
    _CMD_EXIT = 1004

    def __init__(
        self,
        title: str,
        on_show: Callable[[], None],
        on_start: Callable[[], None],
        on_pause: Callable[[], None],
        on_exit: Callable[[], None],
        logger: logging.Logger | None = None,
        on_balloon_click: Callable[[], None] | None = None,
    ) -> None:
        self._title = title[:127]
        self._on_show = on_show
        self._on_start = on_start
        self._on_pause = on_pause
        self._on_exit = on_exit
        self._logger = logger
        self._on_balloon_click = on_balloon_click

        self._hwnd: HWND | None = None
        self._hicon: HICON | None = None
        self._wndproc_ref = WNDPROC(self._wndproc)
        self._ready = threading.Event()
        self._lock = threading.Lock()
        self._stopped = False
        self._icon_added = False
        self._add_retry_count = 0
        self._thread: threading.Thread | None = None

    def is_registered(self) -> bool:
        """Return True if the system tray icon is currently registered and visible."""
        with self._lock:
            return bool(self._icon_added and not self._stopped)

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run_loop, name="WinNativeTray", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=3.0)

    def set_tooltip(self, text: str) -> None:
        with self._lock:
            self._title = text[:127]
            if self._hwnd and self._icon_added and not self._stopped:
                nid = self._make_nid(NIF_TIP)
                nid.szTip = self._title
                _shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))

    def notify(self, message: str, title: str = "Bing Rewards 助手", *, urgent: bool = False) -> None:
        with self._lock:
            if self._hwnd and self._icon_added and not self._stopped:
                nid = self._make_nid(NIF_INFO)
                nid.szInfo = message[:255]
                nid.szInfoTitle = title[:63]
                nid.dwInfoFlags = NIIF_WARNING if urgent else NIIF_INFO
                _shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))

    def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        if self._hwnd:
            try:
                _user32.KillTimer(self._hwnd, TRAY_RETRY_TIMER_ID)
            except Exception:
                pass
            try:
                nid = self._make_nid(0)
                _shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
            except Exception:
                pass
            try:
                _user32.PostMessageW(self._hwnd, WM_CLOSE, 0, 0)
            except Exception:
                pass

    def _ensure_tray_icon(self) -> bool:
        if not self._hwnd or self._stopped:
            return False
        nid = self._make_nid(NIF_MESSAGE | NIF_ICON | NIF_TIP)
        nid.uCallbackMessage = WM_TRAYICON
        nid.hIcon = self._hicon
        nid.szTip = self._title
        op = NIM_MODIFY if self._icon_added else NIM_ADD
        ctypes.set_last_error(0)
        ok = bool(_shell32.Shell_NotifyIconW(op, ctypes.byref(nid)))
        err = ctypes.get_last_error()
        if not ok and op == NIM_MODIFY:
            ctypes.set_last_error(0)
            ok = bool(_shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid)))
            err = ctypes.get_last_error()
        if ok:
            was_added = self._icon_added
            self._icon_added = True
            self._add_retry_count = 0
            _user32.KillTimer(self._hwnd, TRAY_RETRY_TIMER_ID)
            if not was_added and self._logger is not None:
                self._logger.debug("系统托盘图标注册成功 (hwnd=%s, hicon=%s)。", self._hwnd, self._hicon)
            return True
        if self._add_retry_count == 0 and self._logger is not None:
            self._logger.warning("系统托盘图标注册失败 (Win32 err=%s)，将自动重试。", err)
        if self._add_retry_count < 30:
            self._add_retry_count += 1
            _user32.SetTimer(self._hwnd, TRAY_RETRY_TIMER_ID, 2000, None)
        return False

    def _make_nid(self, flags: int) -> NOTIFYICONDATAW:
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = self._hwnd
        nid.uID = 1
        nid.uFlags = flags
        return nid

    def _show_popup_menu(self) -> None:
        hmenu = _user32.CreatePopupMenu()
        if not hmenu:
            return
        try:
            _user32.AppendMenuW(hmenu, MF_STRING, self._CMD_SHOW, "显示主窗口")
            _user32.AppendMenuW(hmenu, MF_STRING, self._CMD_START, "立即开始任务")
            _user32.AppendMenuW(hmenu, MF_STRING, self._CMD_PAUSE, "暂停 / 继续")
            _user32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
            _user32.AppendMenuW(hmenu, MF_STRING, self._CMD_EXIT, "彻底退出")

            pt = POINT()
            _user32.GetCursorPos(ctypes.byref(pt))
            _user32.SetForegroundWindow(self._hwnd)
            cmd = _user32.TrackPopupMenu(
                hmenu,
                TPM_LEFTALIGN | TPM_BOTTOMALIGN | TPM_RIGHTBUTTON | TPM_RETURNCMD,
                pt.x,
                pt.y,
                0,
                self._hwnd,
                None,
            )
            _user32.PostMessageW(self._hwnd, WM_NULL, 0, 0)

            if cmd == self._CMD_SHOW:
                self._on_show()
            elif cmd == self._CMD_START:
                self._on_start()
            elif cmd == self._CMD_PAUSE:
                self._on_pause()
            elif cmd == self._CMD_EXIT:
                self._on_exit()
        finally:
            _user32.DestroyMenu(hmenu)

    def _wndproc(self, hwnd: HWND, msg: int, wparam: int, lparam: int) -> int:
        if WM_TASKBARCREATED and msg == WM_TASKBARCREATED:
            # Re-register tray icon after Explorer login shell finishes loading or restarts
            if self._logger is not None:
                self._logger.debug("收到 TaskbarCreated 广播，重新注册系统托盘图标。")
            self._icon_added = False
            self._add_retry_count = 0
            self._ensure_tray_icon()
            return 0
        if WM_SHOW_EXISTING_APP and msg == WM_SHOW_EXISTING_APP:
            if self._logger is not None:
                self._logger.debug("收到重复启动唤起信号，恢复主窗口显示。")
            self._on_show()
            return 0
        if msg == WM_TIMER and wparam == TRAY_RETRY_TIMER_ID:
            self._ensure_tray_icon()
            return 0
        if msg == WM_TRAYICON:
            event = lparam & 0xFFFF
            if event == NIN_BALLOONUSERCLICK:
                if self._on_balloon_click is not None:
                    self._on_balloon_click()
                else:
                    self._on_show()
                return 0
            if event in (WM_LBUTTONUP, WM_LBUTTONDBLCLK):
                self._on_show()
                return 0
            if event == WM_RBUTTONUP:
                self._show_popup_menu()
                return 0
        elif msg == WM_CLOSE:
            _user32.DestroyWindow(hwnd)
            return 0
        elif msg == WM_DESTROY:
            _user32.PostQuitMessage(0)
            return 0
        return _user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _run_loop(self) -> None:
        hinst = _kernel32.GetModuleHandleW(None)
        class_name = f"BingRewardsTrayWnd_{id(self)}"

        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = hinst
        wc.lpszClassName = class_name
        _user32.RegisterClassExW(ctypes.byref(wc))

        self._hwnd = _user32.CreateWindowExW(
            0, class_name, TRAY_WINDOW_TITLE, 0, 0, 0, 0, 0, None, None, hinst, None
        )
        if not self._hwnd:
            if self._logger is not None:
                self._logger.warning("创建系统托盘宿主窗口失败，托盘图标不可用。")
            self._ready.set()
            return
        self._hicon = create_native_hicon()

        self._ensure_tray_icon()
        self._ready.set()

        msg = wintypes.MSG()
        while _user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            _user32.TranslateMessage(ctypes.byref(msg))
            _user32.DispatchMessageW(ctypes.byref(msg))

        if self._hicon:
            try:
                _user32.DestroyIcon(self._hicon)
            except Exception:
                pass
            self._hicon = None
