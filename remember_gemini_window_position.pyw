#!/usr/bin/env python3
"""Remember and automatically restore the desktop Google Gemini window position,
size, and maximized state on Windows.

Runs as a lightweight event-driven background script using only the Python
standard library and Win32 API via ctypes (SetWinEventHook + message loop).

Usage:
    pythonw remember_gemini_window_position.pyw
    python  remember_gemini_window_position.pyw --debug
    python  remember_gemini_window_position.pyw --reset
"""

from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
import time
from typing import Callable, Optional


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

MUTEX_NAME = r"Local\RememberGeminiWindowPosition_Singleton_v1"
STATE_DIR_NAME = "remember-gemini-window"
STATE_FILE_NAME = "window_state.json"

DEBOUNCE_MS = 300
RESTORE_VERIFY_DELAYS_MS = (150, 400)
POST_APPLY_SUPPRESS_SEC = 0.25
POSITION_TOLERANCE_PX = 2
MIN_VALID_WINDOW_WIDTH = 100
MIN_VALID_WINDOW_HEIGHT = 80

# Win32 Errors
ERROR_ALREADY_EXISTS = 183
ERROR_INSUFFICIENT_BUFFER = 122

# Process access rights
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

# WinEvent constants
WINEVENT_OUTOFCONTEXT = 0x0000
WINEVENT_SKIPOWNPROCESS = 0x0002

EVENT_SYSTEM_MOVESIZESTART = 0x000A
EVENT_SYSTEM_MOVESIZEEND = 0x000B
EVENT_OBJECT_DESTROY = 0x8001
EVENT_OBJECT_SHOW = 0x8002
EVENT_OBJECT_HIDE = 0x8003
EVENT_OBJECT_LOCATIONCHANGE = 0x800B

OBJID_WINDOW = 0
CHILDID_SELF = 0

# Window messages
WM_QUIT = 0x0012
WM_TIMER = 0x0113
PM_NOREMOVE = 0x0000

# Window styles / ancestor / owner
GWL_STYLE = -16
GWL_EXSTYLE = -20
GA_ROOT = 2
GW_OWNER = 4

WS_CHILD = 0x40000000
WS_CAPTION = 0x00C00000
WS_THICKFRAME = 0x00040000
WS_MINIMIZEBOX = 0x00020000
WS_MAXIMIZEBOX = 0x00010000
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000

# ShowWindow / WINDOWPLACEMENT constants
SW_SHOWNORMAL = 1
SW_SHOWMINIMIZED = 2
SW_SHOWMAXIMIZED = 3
WPF_RESTORETOMAXIMIZED = 0x0002

# Monitor constants
MONITOR_DEFAULTTONULL = 0x00000000
MONITOR_DEFAULTTOPRIMARY = 0x00000001
MONITOR_DEFAULTTONEAREST = 0x00000002

# DPI awareness constants
DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = ctypes.c_void_p(-4)
PROCESS_PER_MONITOR_DPI_AWARE = 2

# Console control events
CTRL_C_EVENT = 0
CTRL_BREAK_EVENT = 1
CTRL_CLOSE_EVENT = 2


# ---------------------------------------------------------------------------
# Win32 Structures & Function Signatures
# ---------------------------------------------------------------------------

LONG_PTR = ctypes.c_ssize_t
ULONG_PTR = ctypes.c_size_t
WPARAM = ctypes.c_size_t
LPARAM = ctypes.c_ssize_t
LRESULT = ctypes.c_ssize_t
HWINEVENTHOOK = wintypes.HANDLE


class POINT(ctypes.Structure):
    _fields_ = [
        ("x", wintypes.LONG),
        ("y", wintypes.LONG),
    ]


class RECT(ctypes.Structure):
    _fields_ = [
        ("left", wintypes.LONG),
        ("top", wintypes.LONG),
        ("right", wintypes.LONG),
        ("bottom", wintypes.LONG),
    ]


class MSG(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("message", wintypes.UINT),
        ("wParam", WPARAM),
        ("lParam", LPARAM),
        ("time", wintypes.DWORD),
        ("pt", POINT),
        ("lPrivate", wintypes.DWORD),
    ]


class WINDOWPLACEMENT(ctypes.Structure):
    _fields_ = [
        ("length", wintypes.UINT),
        ("flags", wintypes.UINT),
        ("showCmd", wintypes.UINT),
        ("ptMinPosition", POINT),
        ("ptMaxPosition", POINT),
        ("rcNormalPosition", RECT),
    ]


class MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", RECT),
        ("rcWork", RECT),
        ("dwFlags", wintypes.DWORD),
    ]


WINEVENTPROC = ctypes.WINFUNCTYPE(
    None,
    HWINEVENTHOOK,
    wintypes.DWORD,
    wintypes.HWND,
    wintypes.LONG,
    wintypes.LONG,
    wintypes.DWORD,
    wintypes.DWORD,
)

WNDENUMPROC = ctypes.WINFUNCTYPE(
    wintypes.BOOL,
    wintypes.HWND,
    LPARAM,
)

PHANDLER_ROUTINE = ctypes.WINFUNCTYPE(
    wintypes.BOOL,
    wintypes.DWORD,
)

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
user32 = ctypes.WinDLL("user32", use_last_error=True)

# kernel32 signatures
kernel32.GetCurrentThreadId.argtypes = []
kernel32.GetCurrentThreadId.restype = wintypes.DWORD

kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = wintypes.HANDLE

kernel32.QueryFullProcessImageNameW.argtypes = [
    wintypes.HANDLE,
    wintypes.DWORD,
    wintypes.LPWSTR,
    ctypes.POINTER(wintypes.DWORD),
]
kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL

kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL

kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
kernel32.CreateMutexW.restype = wintypes.HANDLE

kernel32.ReleaseMutex.argtypes = [wintypes.HANDLE]
kernel32.ReleaseMutex.restype = wintypes.BOOL

kernel32.SetConsoleCtrlHandler.argtypes = [PHANDLER_ROUTINE, wintypes.BOOL]
kernel32.SetConsoleCtrlHandler.restype = wintypes.BOOL

# user32 signatures
if hasattr(user32, "SetProcessDpiAwarenessContext"):
    user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
    user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL

user32.SetProcessDPIAware.argtypes = []
user32.SetProcessDPIAware.restype = wintypes.BOOL

user32.SetWinEventHook.argtypes = [
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.HMODULE,
    WINEVENTPROC,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.DWORD,
]
user32.SetWinEventHook.restype = HWINEVENTHOOK

user32.UnhookWinEvent.argtypes = [HWINEVENTHOOK]
user32.UnhookWinEvent.restype = wintypes.BOOL

user32.PeekMessageW.argtypes = [
    ctypes.POINTER(MSG),
    wintypes.HWND,
    wintypes.UINT,
    wintypes.UINT,
    wintypes.UINT,
]
user32.PeekMessageW.restype = wintypes.BOOL

user32.GetMessageW.argtypes = [
    ctypes.POINTER(MSG),
    wintypes.HWND,
    wintypes.UINT,
    wintypes.UINT,
]
user32.GetMessageW.restype = ctypes.c_int

user32.TranslateMessage.argtypes = [ctypes.POINTER(MSG)]
user32.TranslateMessage.restype = wintypes.BOOL

user32.DispatchMessageW.argtypes = [ctypes.POINTER(MSG)]
user32.DispatchMessageW.restype = LRESULT

user32.PostThreadMessageW.argtypes = [
    wintypes.DWORD,
    wintypes.UINT,
    WPARAM,
    LPARAM,
]
user32.PostThreadMessageW.restype = wintypes.BOOL

user32.SetTimer.argtypes = [
    wintypes.HWND,
    ULONG_PTR,
    wintypes.UINT,
    ctypes.c_void_p,
]
user32.SetTimer.restype = ULONG_PTR

user32.KillTimer.argtypes = [wintypes.HWND, ULONG_PTR]
user32.KillTimer.restype = wintypes.BOOL

user32.EnumWindows.argtypes = [WNDENUMPROC, LPARAM]
user32.EnumWindows.restype = wintypes.BOOL

user32.IsWindow.argtypes = [wintypes.HWND]
user32.IsWindow.restype = wintypes.BOOL

user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.IsWindowVisible.restype = wintypes.BOOL

user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
user32.GetAncestor.restype = wintypes.HWND

user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
user32.GetWindow.restype = wintypes.HWND

if hasattr(user32, "GetWindowLongPtrW"):
    _get_window_long_ptr = user32.GetWindowLongPtrW
    _get_window_long_ptr.argtypes = [wintypes.HWND, ctypes.c_int]
    _get_window_long_ptr.restype = LONG_PTR
else:
    _get_window_long_ptr = user32.GetWindowLongW
    _get_window_long_ptr.argtypes = [wintypes.HWND, ctypes.c_int]
    _get_window_long_ptr.restype = wintypes.LONG

user32.GetWindowThreadProcessId.argtypes = [
    wintypes.HWND,
    ctypes.POINTER(wintypes.DWORD),
]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD

user32.GetWindowPlacement.argtypes = [
    wintypes.HWND,
    ctypes.POINTER(WINDOWPLACEMENT),
]
user32.GetWindowPlacement.restype = wintypes.BOOL

user32.SetWindowPlacement.argtypes = [
    wintypes.HWND,
    ctypes.POINTER(WINDOWPLACEMENT),
]
user32.SetWindowPlacement.restype = wintypes.BOOL

user32.MonitorFromRect.argtypes = [ctypes.POINTER(RECT), wintypes.DWORD]
user32.MonitorFromRect.restype = wintypes.HMONITOR

user32.MonitorFromPoint.argtypes = [POINT, wintypes.DWORD]
user32.MonitorFromPoint.restype = wintypes.HMONITOR

user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
user32.MonitorFromWindow.restype = wintypes.HMONITOR

user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(MONITORINFO)]
user32.GetMonitorInfoW.restype = wintypes.BOOL

user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
user32.GetWindowTextLengthW.restype = ctypes.c_int

user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowTextW.restype = ctypes.c_int

user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetClassNameW.restype = ctypes.c_int


# ---------------------------------------------------------------------------
# Logging Utility (safe under pythonw.exe where sys.stdout may be None)
# ---------------------------------------------------------------------------

def safe_print(message: str) -> None:
    """Print to stdout if available (no-op under pythonw.exe without console)."""
    stream = sys.stdout
    if stream is None:
        return
    try:
        stream.write(message + "\n")
        stream.flush()
    except (OSError, ValueError):
        pass


class DebugLogger:
    def __init__(self, enabled: bool) -> None:
        self.enabled = enabled

    def log(self, message: str) -> None:
        if not self.enabled:
            return
        ts = time.strftime("%H:%M:%S")
        ms = int((time.time() % 1.0) * 1000)
        safe_print(f"[{ts}.{ms:03d}] {message}")


# ---------------------------------------------------------------------------
# DPI Awareness & Win32 Inspection Helpers
# ---------------------------------------------------------------------------

def enable_dpi_awareness(logger: DebugLogger) -> str:
    """Enable Per-Monitor V2 DPI awareness with graceful fallbacks."""
    if hasattr(user32, "SetProcessDpiAwarenessContext"):
        if user32.SetProcessDpiAwarenessContext(
            DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
        ):
            logger.log("DPI awareness set: PER_MONITOR_AWARE_V2")
            return "PER_MONITOR_AWARE_V2"

    try:
        shcore = ctypes.WinDLL("shcore", use_last_error=True)
        shcore.SetProcessDpiAwareness.argtypes = [ctypes.c_int]
        shcore.SetProcessDpiAwareness.restype = ctypes.c_long
        hr = shcore.SetProcessDpiAwareness(PROCESS_PER_MONITOR_DPI_AWARE)
        # S_OK (0) or E_ACCESSDENIED (0x80070005, already set)
        if hr == 0:
            logger.log("DPI awareness set: PROCESS_PER_MONITOR_DPI_AWARE (fallback)")
            return "PROCESS_PER_MONITOR_DPI_AWARE"
    except OSError:
        pass

    if user32.SetProcessDPIAware():
        logger.log("DPI awareness set: System DPI Aware (fallback)")
        return "SYSTEM_DPI_AWARE"

    logger.log("DPI awareness fallback failed (continuing with default)")
    return "DEFAULT"


def get_state_file_path() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        base = Path(local_app_data)
    else:
        base = Path.home() / "AppData" / "Local"
    return base / STATE_DIR_NAME / STATE_FILE_NAME


def get_process_image_path(pid: int) -> Optional[str]:
    """Query full executable path for a PID using PROCESS_QUERY_LIMITED_INFORMATION."""
    if pid <= 0:
        return None
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        buf_size = 512
        while buf_size <= 32768:
            buf = ctypes.create_unicode_buffer(buf_size)
            size = wintypes.DWORD(buf_size)
            if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return buf.value
            err = ctypes.get_last_error()
            if err != ERROR_INSUFFICIENT_BUFFER:
                return None
            buf_size *= 2
        return None
    finally:
        kernel32.CloseHandle(handle)


def is_gemini_exe_path(path: Optional[str]) -> bool:
    """Return True iff path points to desktop Google Gemini (gemini.exe under \\google\\gemini\\)."""
    if not path:
        return False
    normalized = path.replace("/", "\\").lower()
    if os.path.basename(normalized) != "gemini.exe":
        return False
    return "\\google\\gemini\\" in normalized


def get_window_debug_info(hwnd: int) -> str:
    cls_buf = ctypes.create_unicode_buffer(128)
    user32.GetClassNameW(hwnd, cls_buf, len(cls_buf))
    title_len = user32.GetWindowTextLengthW(hwnd)
    title = ""
    if title_len > 0:
        title_buf = ctypes.create_unicode_buffer(min(title_len + 1, 256))
        user32.GetWindowTextW(hwnd, title_buf, len(title_buf))
        title = title_buf.value
    return f"hwnd=0x{hwnd:X} class={cls_buf.value!r} title={title!r}"


def is_target_window(
    hwnd: int,
    *,
    require_visible: bool = True,
    logger: Optional[DebugLogger] = None,
) -> bool:
    """Identify the main top-level desktop Google Gemini window.

    Does not rely on taskbar button presence, so it continues to work when
    another tool (e.g., no-gemini-blink) removes the window via ITaskbarList::DeleteTab.
    """
    if not hwnd or not user32.IsWindow(hwnd):
        return False

    if require_visible and not user32.IsWindowVisible(hwnd):
        return False

    # Must be a top-level window without child flag or owner window.
    if user32.GetAncestor(hwnd, GA_ROOT) != hwnd:
        return False

    style = _get_window_long_ptr(hwnd, GWL_STYLE)
    if style & WS_CHILD:
        return False

    if user32.GetWindow(hwnd, GW_OWNER):
        return False

    ex_style = _get_window_long_ptr(hwnd, GWL_EXSTYLE)
    if ex_style & WS_EX_TOOLWINDOW:
        return False
    if ex_style & WS_EX_NOACTIVATE:
        return False

    # Must be a normal/frameless resizable or maximizable app window (not a popup/tooltip).
    if not (style & (WS_CAPTION | WS_THICKFRAME | WS_MINIMIZEBOX | WS_MAXIMIZEBOX)):
        return False

    # Verify process executable path.
    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    exe_path = get_process_image_path(pid.value)
    if not is_gemini_exe_path(exe_path):
        return False

    # Exclude 0x0 or tiny helper windows by inspecting normal placement rect.
    wp = WINDOWPLACEMENT()
    wp.length = ctypes.sizeof(WINDOWPLACEMENT)
    if not user32.GetWindowPlacement(hwnd, ctypes.byref(wp)):
        return False

    rc = wp.rcNormalPosition
    width = rc.right - rc.left
    height = rc.bottom - rc.top
    if width < MIN_VALID_WINDOW_WIDTH or height < MIN_VALID_WINDOW_HEIGHT:
        if logger is not None:
            logger.log(
                f"Skip small Gemini window ({width}x{height}): {get_window_debug_info(hwnd)}"
            )
        return False

    return True


# ---------------------------------------------------------------------------
# Placement Read / Clamp / Apply
# ---------------------------------------------------------------------------

def _get_monitor_work_rect(hmon: wintypes.HMONITOR) -> Optional[RECT]:
    if not hmon:
        return None
    mi = MONITORINFO()
    mi.cbSize = ctypes.sizeof(MONITORINFO)
    if not user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
        return None
    return mi.rcWork


def get_primary_work_offset() -> tuple[int, int]:
    """Return (left, top) of the primary monitor work area.

    WINDOWPLACEMENT.rcNormalPosition uses workspace coordinates relative to
    the primary monitor's work area origin, whereas MonitorFromRect / MONITORINFO
    use virtual screen coordinates.
    """
    hmon = user32.MonitorFromPoint(POINT(0, 0), MONITOR_DEFAULTTOPRIMARY)
    work = _get_monitor_work_rect(hmon)
    if work is None:
        return (0, 0)
    return (int(work.left), int(work.top))


def clamp_state_to_work_area(state: dict) -> dict:
    """Ensure the saved normal rect is reachable on a connected monitor's work area."""
    off_x, off_y = get_primary_work_offset()
    left = int(state["left"])
    top = int(state["top"])
    width = max(MIN_VALID_WINDOW_WIDTH, int(state["width"]))
    height = max(MIN_VALID_WINDOW_HEIGHT, int(state["height"]))
    maximized = bool(state["maximized"])

    # Convert workspace coordinates -> virtual screen coordinates
    screen_rect = RECT(
        left + off_x,
        top + off_y,
        left + width + off_x,
        top + height + off_y,
    )

    hmon = user32.MonitorFromRect(ctypes.byref(screen_rect), MONITOR_DEFAULTTONULL)
    work = _get_monitor_work_rect(hmon) if hmon else None

    if work is not None:
        inter_w = min(screen_rect.right, work.right) - max(screen_rect.left, work.left)
        inter_h = min(screen_rect.bottom, work.bottom) - max(screen_rect.top, work.top)
        min_vis_w = min(width, 100)
        min_vis_h = min(height, 60)
        # Allow ~16px top margin for invisible DWM window borders.
        titlebar_reachable = (
            screen_rect.top >= work.top - 16
            and screen_rect.top <= work.bottom - 40
        )
        if inter_w >= min_vis_w and inter_h >= min_vis_h and titlebar_reachable:
            return {
                "left": left,
                "top": top,
                "width": width,
                "height": height,
                "maximized": maximized,
            }

    # Off-screen or unreachable: clamp inside nearest (or primary) monitor's work area.
    hmon = user32.MonitorFromRect(ctypes.byref(screen_rect), MONITOR_DEFAULTTONEAREST)
    work = _get_monitor_work_rect(hmon)
    if work is None:
        hmon = user32.MonitorFromPoint(POINT(0, 0), MONITOR_DEFAULTTOPRIMARY)
        work = _get_monitor_work_rect(hmon)
    if work is None:
        return {
            "left": left,
            "top": top,
            "width": width,
            "height": height,
            "maximized": maximized,
        }

    work_w = max(MIN_VALID_WINDOW_WIDTH, int(work.right - work.left))
    work_h = max(MIN_VALID_WINDOW_HEIGHT, int(work.bottom - work.top))
    clamped_w = min(width, work_w)
    clamped_h = min(height, work_h)

    max_left = int(work.right) - clamped_w
    max_top = int(work.bottom) - clamped_h
    clamped_screen_left = max(int(work.left), min(int(screen_rect.left), max_left))
    clamped_screen_top = max(int(work.top), min(int(screen_rect.top), max_top))

    # Convert back to workspace coordinates
    return {
        "left": clamped_screen_left - off_x,
        "top": clamped_screen_top - off_y,
        "width": clamped_w,
        "height": clamped_h,
        "maximized": maximized,
    }


def read_window_state(
    hwnd: int,
    previous_state: Optional[dict] = None,
) -> Optional[dict]:
    """Read normal rect and maximized flag via GetWindowPlacement.

    While minimized (SW_SHOWMINIMIZED), preserves normal rect and never records
    a minimized showCmd (retaining prior maximized state or WPF_RESTORETOMAXIMIZED).
    """
    if not hwnd or not user32.IsWindow(hwnd):
        return None

    wp = WINDOWPLACEMENT()
    wp.length = ctypes.sizeof(WINDOWPLACEMENT)
    if not user32.GetWindowPlacement(hwnd, ctypes.byref(wp)):
        return None

    rc = wp.rcNormalPosition
    width = int(rc.right - rc.left)
    height = int(rc.bottom - rc.top)
    if width < MIN_VALID_WINDOW_WIDTH or height < MIN_VALID_WINDOW_HEIGHT:
        return None

    if wp.showCmd == SW_SHOWMINIMIZED:
        if previous_state is not None:
            maximized = bool(previous_state.get("maximized", False))
        else:
            maximized = bool(wp.flags & WPF_RESTORETOMAXIMIZED)
    else:
        maximized = wp.showCmd == SW_SHOWMAXIMIZED

    return {
        "left": int(rc.left),
        "top": int(rc.top),
        "width": width,
        "height": height,
        "maximized": maximized,
    }


def placements_match(
    a: dict,
    b: dict,
    tolerance: int = POSITION_TOLERANCE_PX,
) -> bool:
    return (
        bool(a["maximized"]) == bool(b["maximized"])
        and abs(int(a["left"]) - int(b["left"])) <= tolerance
        and abs(int(a["top"]) - int(b["top"])) <= tolerance
        and abs(int(a["width"]) - int(b["width"])) <= tolerance
        and abs(int(a["height"]) - int(b["height"])) <= tolerance
    )


def apply_window_state(hwnd: int, state: dict) -> bool:
    """Apply saved normal rect and maximized/normal showCmd via SetWindowPlacement."""
    if not hwnd or not user32.IsWindow(hwnd):
        return False

    wp = WINDOWPLACEMENT()
    wp.length = ctypes.sizeof(WINDOWPLACEMENT)
    if not user32.GetWindowPlacement(hwnd, ctypes.byref(wp)):
        return False

    target_rect = RECT(
        int(state["left"]),
        int(state["top"]),
        int(state["left"]) + int(state["width"]),
        int(state["top"]) + int(state["height"]),
    )
    want_maximized = bool(state["maximized"])

    # If the window is already maximized on a different monitor than target_rect,
    # unmaximize first so Windows moves it to the target monitor before maximizing.
    if want_maximized and wp.showCmd == SW_SHOWMAXIMIZED:
        off_x, off_y = get_primary_work_offset()
        target_screen_rect = RECT(
            target_rect.left + off_x,
            target_rect.top + off_y,
            target_rect.right + off_x,
            target_rect.bottom + off_y,
        )
        target_mon = user32.MonitorFromRect(
            ctypes.byref(target_screen_rect), MONITOR_DEFAULTTONEAREST
        )
        current_mon = user32.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST)
        if target_mon and current_mon and target_mon != current_mon:
            wp.flags = 0
            wp.rcNormalPosition = target_rect
            wp.showCmd = SW_SHOWNORMAL
            user32.SetWindowPlacement(hwnd, ctypes.byref(wp))

    wp.length = ctypes.sizeof(WINDOWPLACEMENT)
    wp.flags = 0
    wp.rcNormalPosition = target_rect
    wp.showCmd = SW_SHOWMAXIMIZED if want_maximized else SW_SHOWNORMAL
    return bool(user32.SetWindowPlacement(hwnd, ctypes.byref(wp)))


# ---------------------------------------------------------------------------
# Persistent JSON State Store
# ---------------------------------------------------------------------------

def validate_state_dict(data: object) -> Optional[dict]:
    if not isinstance(data, dict):
        return None
    try:
        left = int(data["left"])
        top = int(data["top"])
        width = int(data["width"])
        height = int(data["height"])
        maximized = bool(data["maximized"])
    except (KeyError, TypeError, ValueError):
        return None
    if width < MIN_VALID_WINDOW_WIDTH or height < MIN_VALID_WINDOW_HEIGHT:
        return None
    return {
        "left": left,
        "top": top,
        "width": width,
        "height": height,
        "maximized": maximized,
    }


class StateStore:
    def __init__(self, path: Path, logger: DebugLogger) -> None:
        self.path = path
        self.logger = logger
        self.state: Optional[dict] = None
        self._last_saved: Optional[dict] = None

    def load(self) -> Optional[dict]:
        if not self.path.exists():
            self.logger.log(f"State file not found: {self.path}")
            self.state = None
            self._last_saved = None
            return None
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            self.logger.log(f"Failed to read state file ({exc}); ignoring.")
            self.state = None
            self._last_saved = None
            return None

        validated = validate_state_dict(raw)
        if validated is None:
            self.logger.log("State file contained invalid data; ignoring.")
            self.state = None
            self._last_saved = None
            return None

        self.state = dict(validated)
        self._last_saved = dict(validated)
        self.logger.log(f"Loaded state from {self.path}: {self.state}")
        return self.state

    def save(self, new_state: dict, reason: str = "") -> bool:
        validated = validate_state_dict(new_state)
        if validated is None:
            return False

        self.state = dict(validated)
        if self._last_saved == validated:
            self.logger.log(f"State unchanged ({reason}); skipped disk write.")
            return False

        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                prefix=".window_state_",
                suffix=".tmp",
                dir=str(self.path.parent),
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(validated, fh, indent=2)
                    fh.write("\n")
                os.replace(tmp_name, self.path)
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
        except OSError as exc:
            self.logger.log(f"Failed to save state file: {exc}")
            return False

        self._last_saved = dict(validated)
        suffix = f" ({reason})" if reason else ""
        self.logger.log(f"Saved state{suffix}: {validated}")
        return True

    def reset(self) -> bool:
        if not self.path.exists():
            return False
        self.path.unlink()
        self.state = None
        self._last_saved = None
        return True


# ---------------------------------------------------------------------------
# Single-Instance Mutex
# ---------------------------------------------------------------------------

class SingleInstanceMutex:
    def __init__(self, name: str) -> None:
        self.name = name
        self.handle: Optional[int] = None
        self.owned = False

    def acquire(self) -> bool:
        handle = kernel32.CreateMutexW(None, True, self.name)
        if not handle:
            return False
        err = ctypes.get_last_error()
        if err == ERROR_ALREADY_EXISTS:
            kernel32.CloseHandle(handle)
            return False
        self.handle = handle
        self.owned = True
        return True

    def release(self) -> None:
        if self.handle:
            if self.owned:
                kernel32.ReleaseMutex(self.handle)
                self.owned = False
            kernel32.CloseHandle(self.handle)
            self.handle = None


# ---------------------------------------------------------------------------
# Event-Driven Window Tracker
# ---------------------------------------------------------------------------

@dataclass
class RestoreSession:
    expected: dict
    timer_ids: list[int] = field(default_factory=list)


class GeminiWindowTracker:
    def __init__(self, store: StateStore, logger: DebugLogger) -> None:
        self.store = store
        self.logger = logger

        self.main_thread_id: int = kernel32.GetCurrentThreadId()
        self._stopping = False

        # Tracked HWNDs
        self.tracked_hwnds: set[int] = set()
        self.visible_hwnds: set[int] = set()
        self.in_movesize: set[int] = set()

        # Timers and restore state (all accessed strictly on the message-loop thread)
        self._timers: dict[int, Callable[[], None]] = {}
        self._debounce_timers: dict[int, int] = {}
        self._restore_sessions: dict[int, RestoreSession] = {}
        self._suppress_save_until: dict[int, float] = {}

        # Win32 hook handles & strong references to callbacks
        self._hooks: list[int] = []
        self._win_event_proc = WINEVENTPROC(self._on_win_event)
        self._console_ctrl_proc = PHANDLER_ROUTINE(self._on_console_ctrl)
        self._console_handler_installed = False

    # -- Timer management (single-threaded via WM_TIMER) --------------------

    def _schedule_timer(self, delay_ms: int, callback: Callable[[], None]) -> int:
        tid = user32.SetTimer(None, 0, max(1, int(delay_ms)), None)
        if tid:
            self._timers[int(tid)] = callback
        return int(tid)

    def _cancel_timer(self, timer_id: int) -> None:
        if not timer_id:
            return
        self._timers.pop(timer_id, None)
        user32.KillTimer(None, timer_id)

    def _cancel_all_timers(self) -> None:
        for tid in list(self._timers.keys()):
            self._cancel_timer(tid)
        self._debounce_timers.clear()
        self._restore_sessions.clear()

    # -- Restore session management -----------------------------------------

    def _cancel_restore_session(self, hwnd: int, reason: str = "") -> None:
        session = self._restore_sessions.pop(hwnd, None)
        if session is not None:
            for tid in session.timer_ids:
                self._cancel_timer(tid)
            if reason:
                self.logger.log(f"Cancelled restore session for 0x{hwnd:X} ({reason})")

    def _cancel_debounce(self, hwnd: int) -> bool:
        tid = self._debounce_timers.pop(hwnd, 0)
        if tid:
            self._cancel_timer(tid)
            return True
        return False

    def _start_restore(self, hwnd: int) -> None:
        if self.store.state is None:
            # No saved state yet; capture current window position once it settles.
            self._schedule_debounce_save(hwnd, reason="initial-show")
            return

        self._cancel_debounce(hwnd)
        self._cancel_restore_session(hwnd)

        expected = clamp_state_to_work_area(self.store.state)
        ok = apply_window_state(hwnd, expected)
        now = time.monotonic()
        self._suppress_save_until[hwnd] = now + POST_APPLY_SUPPRESS_SEC
        self.logger.log(
            f"Restore immediate hwnd=0x{hwnd:X} ok={ok} target={expected}"
        )

        session = RestoreSession(expected=expected)
        self._restore_sessions[hwnd] = session

        last_index = len(RESTORE_VERIFY_DELAYS_MS) - 1
        for idx, delay_ms in enumerate(RESTORE_VERIFY_DELAYS_MS):
            is_last = idx == last_index
            tid = self._schedule_timer(
                delay_ms,
                lambda h=hwnd, s=session, d=delay_ms, final=is_last: self._verify_restore(
                    h, s, d, final
                ),
            )
            if tid:
                session.timer_ids.append(tid)

    def _verify_restore(
        self,
        hwnd: int,
        session: RestoreSession,
        delay_ms: int,
        is_last: bool,
    ) -> None:
        # Abort if cancelled, user started moving/resizing, or window closed/hidden.
        if self._restore_sessions.get(hwnd) is not session:
            return
        if (
            hwnd in self.in_movesize
            or hwnd not in self.visible_hwnds
            or not user32.IsWindow(hwnd)
            or not user32.IsWindowVisible(hwnd)
        ):
            self._cancel_restore_session(hwnd, reason="window inactive/moving")
            return

        cur = read_window_state(hwnd, previous_state=session.expected)
        if cur is None:
            if is_last:
                self._restore_sessions.pop(hwnd, None)
            return

        if not placements_match(cur, session.expected):
            ok = apply_window_state(hwnd, session.expected)
            self._suppress_save_until[hwnd] = time.monotonic() + POST_APPLY_SUPPRESS_SEC
            self.logger.log(
                f"Restore verify +{delay_ms}ms drift detected on 0x{hwnd:X}: "
                f"cur={cur} -> re-apply ok={ok}"
            )
        else:
            self.logger.log(
                f"Restore verify +{delay_ms}ms matched on 0x{hwnd:X}"
            )

        if is_last:
            self._restore_sessions.pop(hwnd, None)
            self.logger.log(f"Restore session finished for 0x{hwnd:X}")

    # -- Saving management --------------------------------------------------

    def _save_hwnd_now(self, hwnd: int, reason: str) -> None:
        cur = read_window_state(hwnd, previous_state=self.store.state)
        if cur is None:
            return
        self.store.save(cur, reason=reason)

    def _schedule_debounce_save(self, hwnd: int, reason: str = "locationchange") -> None:
        self._cancel_debounce(hwnd)

        def _fire() -> None:
            self._debounce_timers.pop(hwnd, None)
            if (
                hwnd in self.in_movesize
                or hwnd in self._restore_sessions
                or hwnd not in self.visible_hwnds
                or time.monotonic() < self._suppress_save_until.get(hwnd, 0.0)
                or not user32.IsWindow(hwnd)
                or not user32.IsWindowVisible(hwnd)
            ):
                return
            self._save_hwnd_now(hwnd, reason=reason)

        tid = self._schedule_timer(DEBOUNCE_MS, _fire)
        if tid:
            self._debounce_timers[hwnd] = tid

    # -- Startup enumeration ------------------------------------------------

    def _scan_existing_windows(self) -> None:
        found: list[int] = []

        @WNDENUMPROC
        def _enum_cb(hwnd: int, _lparam: int) -> bool:
            if is_target_window(hwnd, require_visible=True, logger=self.logger):
                found.append(int(hwnd))
            return True

        user32.EnumWindows(_enum_cb, 0)

        for hwnd in found:
            self.tracked_hwnds.add(hwnd)
            self.visible_hwnds.add(hwnd)
            cur = read_window_state(hwnd, previous_state=self.store.state)
            self.logger.log(
                f"Existing Gemini window detected at startup: "
                f"{get_window_debug_info(hwnd)} state={cur}"
            )
            if self.store.state is None and cur is not None:
                # Record current position as initial state only when no saved state exists yet.
                self.store.save(cur, reason="startup-existing")

    # -- Stale HWND pruning -------------------------------------------------

    def _prune_dead_hwnds(self) -> None:
        dead = [h for h in self.tracked_hwnds if not user32.IsWindow(h)]
        for h in dead:
            self._cleanup_hwnd(h)

    def _cleanup_hwnd(self, hwnd: int) -> None:
        self._cancel_debounce(hwnd)
        self._cancel_restore_session(hwnd)
        self.tracked_hwnds.discard(hwnd)
        self.visible_hwnds.discard(hwnd)
        self.in_movesize.discard(hwnd)
        self._suppress_save_until.pop(hwnd, None)

    # -- WinEvent callback --------------------------------------------------

    def _on_win_event(
        self,
        _hook: int,
        event: int,
        hwnd: int,
        id_object: int,
        id_child: int,
        _event_thread: int,
        _event_time: int,
    ) -> None:
        if not hwnd:
            return
        hwnd = int(hwnd)

        # For object events, only handle the top-level window object itself.
        if event in (
            EVENT_OBJECT_SHOW,
            EVENT_OBJECT_HIDE,
            EVENT_OBJECT_DESTROY,
            EVENT_OBJECT_LOCATIONCHANGE,
        ):
            if id_object != OBJID_WINDOW or id_child != CHILDID_SELF:
                return

        if event == EVENT_OBJECT_SHOW:
            self._handle_show(hwnd)
        elif event == EVENT_OBJECT_HIDE:
            self._handle_hide(hwnd)
        elif event == EVENT_OBJECT_DESTROY:
            self._handle_destroy(hwnd)
        elif event == EVENT_SYSTEM_MOVESIZESTART:
            self._handle_movesize_start(hwnd)
        elif event == EVENT_SYSTEM_MOVESIZEEND:
            self._handle_movesize_end(hwnd)
        elif event == EVENT_OBJECT_LOCATIONCHANGE:
            self._handle_location_change(hwnd)

    def _handle_show(self, hwnd: int) -> None:
        # Ignore duplicate SHOW for an already visible tracked window.
        if hwnd in self.visible_hwnds:
            return
        if not is_target_window(hwnd, require_visible=True, logger=self.logger):
            return

        self._prune_dead_hwnds()
        self.tracked_hwnds.add(hwnd)
        self.visible_hwnds.add(hwnd)
        self.logger.log(f"EVENT_OBJECT_SHOW target: {get_window_debug_info(hwnd)}")
        self._start_restore(hwnd)

    def _handle_hide(self, hwnd: int) -> None:
        if hwnd not in self.tracked_hwnds:
            return
        self.logger.log(f"EVENT_OBJECT_HIDE target: hwnd=0x{hwnd:X}")

        had_pending_save = self._cancel_debounce(hwnd)
        was_restoring = hwnd in self._restore_sessions
        self._cancel_restore_session(hwnd, reason="window hidden")
        self.in_movesize.discard(hwnd)

        # Flush any pending user move/resize that had not finished debouncing yet.
        if (
            had_pending_save
            and not was_restoring
            and time.monotonic() >= self._suppress_save_until.get(hwnd, 0.0)
        ):
            self._save_hwnd_now(hwnd, reason="flush-before-hide")

        self.visible_hwnds.discard(hwnd)

    def _handle_destroy(self, hwnd: int) -> None:
        if hwnd not in self.tracked_hwnds:
            return
        self.logger.log(f"EVENT_OBJECT_DESTROY target: hwnd=0x{hwnd:X}")
        self._cleanup_hwnd(hwnd)

    def _handle_movesize_start(self, hwnd: int) -> None:
        if hwnd not in self.tracked_hwnds:
            return
        self.in_movesize.add(hwnd)
        self._cancel_debounce(hwnd)
        self._cancel_restore_session(hwnd, reason="user movesize start")
        self._suppress_save_until.pop(hwnd, None)
        self.logger.log(f"EVENT_SYSTEM_MOVESIZESTART target: hwnd=0x{hwnd:X}")

    def _handle_movesize_end(self, hwnd: int) -> None:
        if hwnd not in self.tracked_hwnds:
            if not is_target_window(hwnd, require_visible=True, logger=self.logger):
                return
            self.tracked_hwnds.add(hwnd)
            self.visible_hwnds.add(hwnd)

        self.in_movesize.discard(hwnd)
        self._cancel_debounce(hwnd)
        self._cancel_restore_session(hwnd, reason="user movesize end")
        self._suppress_save_until.pop(hwnd, None)
        self.logger.log(f"EVENT_SYSTEM_MOVESIZEEND target: hwnd=0x{hwnd:X}")
        self._save_hwnd_now(hwnd, reason="movesizeend")

    def _handle_location_change(self, hwnd: int) -> None:
        if hwnd not in self.tracked_hwnds or hwnd not in self.visible_hwnds:
            return
        if hwnd in self.in_movesize:
            return
        if hwnd in self._restore_sessions:
            return
        if time.monotonic() < self._suppress_save_until.get(hwnd, 0.0):
            return
        self._schedule_debounce_save(hwnd, reason="locationchange")

    # -- Hooks, Signal Handling, Message Loop -------------------------------

    def request_stop(self, reason: str = "") -> None:
        if self._stopping:
            return
        self._stopping = True
        if reason:
            self.logger.log(f"Shutdown requested ({reason})")
        user32.PostThreadMessageW(self.main_thread_id, WM_QUIT, 0, 0)

    def _on_console_ctrl(self, ctrl_type: int) -> bool:
        if ctrl_type in (CTRL_C_EVENT, CTRL_BREAK_EVENT, CTRL_CLOSE_EVENT):
            self.request_stop(f"console ctrl={ctrl_type}")
            return True
        return False

    def _on_sigint(self, _signum: int, _frame: object) -> None:
        self.request_stop("SIGINT")

    def _install_hooks(self) -> None:
        flags = WINEVENT_OUTOFCONTEXT | WINEVENT_SKIPOWNPROCESS
        ranges = (
            (EVENT_SYSTEM_MOVESIZESTART, EVENT_SYSTEM_MOVESIZEEND),
            (EVENT_OBJECT_DESTROY, EVENT_OBJECT_HIDE),
            (EVENT_OBJECT_LOCATIONCHANGE, EVENT_OBJECT_LOCATIONCHANGE),
        )
        for ev_min, ev_max in ranges:
            h = user32.SetWinEventHook(
                ev_min,
                ev_max,
                None,
                self._win_event_proc,
                0,
                0,
                flags,
            )
            if not h:
                err = ctypes.get_last_error()
                raise OSError(
                    f"SetWinEventHook(0x{ev_min:04X}..0x{ev_max:04X}) failed (err={err})"
                )
            self._hooks.append(int(h))
        self.logger.log(f"Installed {len(self._hooks)} WinEvent hooks")

    def _uninstall_hooks(self) -> None:
        for h in self._hooks:
            user32.UnhookWinEvent(h)
        if self._hooks:
            self.logger.log(f"Unhooked {len(self._hooks)} WinEvent hooks")
        self._hooks.clear()

    def run(self) -> None:
        # Ensure the thread message queue exists before registering Ctrl handlers.
        init_msg = MSG()
        user32.PeekMessageW(ctypes.byref(init_msg), None, 0, 0, PM_NOREMOVE)

        signal.signal(signal.SIGINT, self._on_sigint)
        if kernel32.SetConsoleCtrlHandler(self._console_ctrl_proc, True):
            self._console_handler_installed = True

        try:
            self._scan_existing_windows()
            self._install_hooks()
            self.logger.log("Entering Win32 message loop (Ctrl+C to exit)...")

            msg = MSG()
            while not self._stopping:
                ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret == 0:
                    break
                if ret == -1:
                    err = ctypes.get_last_error()
                    self.logger.log(f"GetMessageW error: {err}")
                    break

                if msg.message == WM_TIMER and not msg.hwnd:
                    timer_id = int(msg.wParam)
                    cb = self._timers.pop(timer_id, None)
                    user32.KillTimer(None, timer_id)
                    if cb is not None:
                        cb()
                    continue

                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            self._cancel_all_timers()
            self._uninstall_hooks()
            if self._console_handler_installed:
                kernel32.SetConsoleCtrlHandler(self._console_ctrl_proc, False)
                self._console_handler_installed = False


# ---------------------------------------------------------------------------
# Entry Point
# ---------------------------------------------------------------------------

def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Remember and automatically restore desktop Google Gemini "
            "window position, size, and maximized state."
        )
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Print detected events, saved coordinates, and restore actions to stdout.",
    )
    parser.add_argument(
        "--reset",
        action="store_true",
        help="Delete the saved window state JSON file and exit.",
    )
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    logger = DebugLogger(enabled=args.debug)
    state_path = get_state_file_path()
    store = StateStore(state_path, logger)

    if args.reset:
        deleted = store.reset()
        if deleted:
            safe_print(f"Deleted saved state: {state_path}")
        else:
            safe_print(f"No saved state found: {state_path}")
        return 0

    mutex = SingleInstanceMutex(MUTEX_NAME)
    if not mutex.acquire():
        logger.log("Another instance is already running (mutex exists). Exiting.")
        return 0

    try:
        enable_dpi_awareness(logger)
        store.load()
        tracker = GeminiWindowTracker(store, logger)
        tracker.run()
    finally:
        mutex.release()
        logger.log("Mutex released. Exited cleanly.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
