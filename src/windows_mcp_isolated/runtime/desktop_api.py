"""Win32 ctypes bindings and small helpers used by controller and worker.

Everything in this module is read-only/neutral with respect to the user's
desktop: it can create an isolated desktop and worker process, enumerate
windows of the calling thread's desktop, and render windows with PrintWindow.
No global cursor/keyboard injection or default-desktop screen capture is
implemented here.
"""

from __future__ import annotations

import ctypes
import os
from ctypes import wintypes
from typing import Any, Callable

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
ole32 = ctypes.WinDLL("ole32", use_last_error=True)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
DESKTOP_ALL_ACCESS = 0x000F01FF
CREATE_NO_WINDOW = 0x08000000
CREATE_UNICODE_ENVIRONMENT = 0x00000400
CREATE_SUSPENDED = 0x00000004
CREATE_NEW_PROCESS_GROUP = 0x00000200
STARTF_USESHOWWINDOW = 0x00000001

JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
JOB_OBJECT_LIMIT_BREAKAWAY_OK = 0x00000800
JobObjectExtendedLimitInformation = 9

PROCESS_TERMINATE = 0x0001
PROCESS_SET_QUOTA = 0x0100
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
SYNCHRONIZE = 0x00100000
INFINITE = 0xFFFFFFFF
WAIT_OBJECT_0 = 0
WAIT_TIMEOUT = 0x00000102

UOI_NAME = 2

GWL_STYLE = -16
GWL_EXSTYLE = -20
GA_ROOT = 2
GA_ROOTOWNER = 3
GW_OWNER = 4
WS_POPUP = 0x80000000

DWMWA_CLOAKED = 14

SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

CWP_SKIPINVISIBLE = 0x0001
CWP_SKIPDISABLED = 0x0002
CWP_SKIPTRANSPARENT = 0x0004

SMTO_BLOCK = 0x0001
SMTO_ABORTIFHUNG = 0x0002

WM_NULL = 0x0000
WM_SETTEXT = 0x000C
WM_GETTEXT = 0x000D
WM_GETTEXTLENGTH = 0x000E
WM_CLOSE = 0x0010
WM_CANCELMODE = 0x001F
WM_SETTINGCHANGE = 0x001A
WM_ACTIVATE = 0x0006
WM_SETFOCUS = 0x0007
WM_KILLFOCUS = 0x0008
WM_ENABLE = 0x000A
WM_PAINT = 0x000F
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_CHAR = 0x0102
WM_COMMAND = 0x0111
WM_SYSCOMMAND = 0x0112
WM_PASTE = 0x0302
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONDOWN = 0x0204
WM_RBUTTONUP = 0x0205
WM_RBUTTONDBLCLK = 0x0206
WM_MBUTTONDOWN = 0x0207
WM_MBUTTONUP = 0x0208
WM_MBUTTONDBLCLK = 0x0209
WM_MOUSEWHEEL = 0x020A
WM_MOUSEHWHEEL = 0x020E
WM_SETCURSOR = 0x0020
WM_HSCROLL = 0x0114
WM_VSCROLL = 0x0115

EM_REPLACESEL = 0x00C2
EM_GETSEL = 0x00B0
EM_SETSEL = 0x00B1
EM_SCROLLCARET = 0x00B7
EM_LINEINDEX = 0x00BB
EM_LINELENGTH = 0x00C1
EM_GETLINECOUNT = 0x00BA

MK_LBUTTON = 0x0001
MK_RBUTTON = 0x0002
MK_MBUTTON = 0x0010
WHEEL_DELTA = 120

SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040
SW_HIDE = 0
SW_SHOWNORMAL = 1
SW_SHOWNOACTIVATE = 4
SW_SHOW = 5
SW_RESTORE = 9
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
SW_MAXIMIZE = 3
SW_MINIMIZE = 6
HWND_TOP = 0

WM_NCHITTEST = 0x0084
HTNOWHERE = 0
HTCLIENT = 1
HTCAPTION = 2
HTSYSMENU = 3
HTGROWBOX = 4
HTMINBUTTON = 8
HTMAXBUTTON = 9
HTLEFT = 10
HTRIGHT = 11
HTTOP = 12
HTTOPLEFT = 13
HTTOPRIGHT = 14
HTBOTTOM = 15
HTBOTTOMLEFT = 16
HTBOTTOMRIGHT = 17
HTBORDER = 18
HTCLOSE = 20
SC_CLOSE = 0xF060
SC_MINIMIZE = 0xF020
SC_MAXIMIZE = 0xF030
SC_RESTORE = 0xF120

PW_CLIENTONLY = 0x00000001
PW_RENDERFULLCONTENT = 0x00000002
DIB_RGB_COLORS = 0

VK_RETURN = 0x0D
VK_BACK = 0x08
VK_TAB = 0x09
VK_ESCAPE = 0x1B
VK_SPACE = 0x20
VK_LEFT = 0x25
VK_UP = 0x26
VK_RIGHT = 0x27
VK_DOWN = 0x28
VK_HOME = 0x24
VK_END = 0x23
VK_DELETE = 0x2E
VK_INSERT = 0x2D
VK_PRIOR = 0x21
VK_NEXT = 0x22

# ---------------------------------------------------------------------------
# Structures
# ---------------------------------------------------------------------------
class STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("lpReserved", wintypes.LPWSTR),
        ("lpDesktop", wintypes.LPWSTR),
        ("lpTitle", wintypes.LPWSTR),
        ("dwX", wintypes.DWORD),
        ("dwY", wintypes.DWORD),
        ("dwXSize", wintypes.DWORD),
        ("dwYSize", wintypes.DWORD),
        ("dwXCountChars", wintypes.DWORD),
        ("dwYCountChars", wintypes.DWORD),
        ("dwFillAttribute", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("wShowWindow", wintypes.WORD),
        ("cbReserved2", wintypes.WORD),
        ("lpReserved2", ctypes.POINTER(wintypes.BYTE)),
        ("hStdInput", wintypes.HANDLE),
        ("hStdOutput", wintypes.HANDLE),
        ("hStdError", wintypes.HANDLE),
    ]


class PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", wintypes.HANDLE),
        ("hThread", wintypes.HANDLE),
        ("dwProcessId", wintypes.DWORD),
        ("dwThreadId", wintypes.DWORD),
    ]


class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class POINT(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


class RECT(ctypes.Structure):
    _fields_ = [
        ("left", wintypes.LONG),
        ("top", wintypes.LONG),
        ("right", wintypes.LONG),
        ("bottom", wintypes.LONG),
    ]

    def width(self) -> int:
        return int(self.right - self.left)

    def height(self) -> int:
        return int(self.bottom - self.top)

    def to_dict(self) -> dict[str, int]:
        return {
            "left": int(self.left),
            "top": int(self.top),
            "right": int(self.right),
            "bottom": int(self.bottom),
            "width": self.width(),
            "height": self.height(),
        }


class GUITHREADINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("hwndActive", wintypes.HWND),
        ("hwndFocus", wintypes.HWND),
        ("hwndCapture", wintypes.HWND),
        ("hwndMenuOwner", wintypes.HWND),
        ("hwndMoveSize", wintypes.HWND),
        ("hwndCaret", wintypes.HWND),
        ("rcCaret", wintypes.RECT),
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


class MONITORINFOEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", RECT),
        ("rcWork", RECT),
        ("dwFlags", wintypes.DWORD),
        ("szDevice", wintypes.WCHAR * 32),
    ]


class DISPLAY_DEVICEW(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("DeviceName", wintypes.WCHAR * 32),
        ("DeviceString", wintypes.WCHAR * 128),
        ("StateFlags", wintypes.DWORD),
        ("DeviceID", wintypes.WCHAR * 128),
        ("DeviceKey", wintypes.WCHAR * 128),
    ]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


# ---------------------------------------------------------------------------
# Function prototypes
# ---------------------------------------------------------------------------
kernel32.GetCurrentThreadId.restype = wintypes.DWORD
kernel32.GetCurrentProcessId.restype = wintypes.DWORD
kernel32.GetCurrentProcess.restype = wintypes.HANDLE
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL
kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
kernel32.CreateJobObjectW.restype = wintypes.HANDLE
kernel32.SetInformationJobObject.argtypes = [
    wintypes.HANDLE,
    ctypes.c_int,
    ctypes.c_void_p,
    wintypes.DWORD,
]
kernel32.SetInformationJobObject.restype = wintypes.BOOL
kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
kernel32.TerminateJobObject.restype = wintypes.BOOL
kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
kernel32.TerminateProcess.restype = wintypes.BOOL
kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
kernel32.WaitForSingleObject.restype = wintypes.DWORD
kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
kernel32.GetExitCodeProcess.restype = wintypes.BOOL
kernel32.CreateProcessW.argtypes = [
    wintypes.LPCWSTR,
    wintypes.LPWSTR,
    ctypes.c_void_p,
    ctypes.c_void_p,
    wintypes.BOOL,
    wintypes.DWORD,
    ctypes.c_void_p,
    wintypes.LPCWSTR,
    ctypes.POINTER(STARTUPINFOW),
    ctypes.POINTER(PROCESS_INFORMATION),
]
kernel32.CreateProcessW.restype = wintypes.BOOL
kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.QueryFullProcessImageNameW.argtypes = [
    wintypes.HANDLE,
    wintypes.DWORD,
    wintypes.LPWSTR,
    ctypes.POINTER(wintypes.DWORD),
]
kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
kernel32.LocalFree.argtypes = [ctypes.c_void_p]
kernel32.LocalFree.restype = ctypes.c_void_p

user32.CreateDesktopW.argtypes = [
    wintypes.LPCWSTR,
    wintypes.LPCWSTR,
    ctypes.c_void_p,
    wintypes.DWORD,
    wintypes.DWORD,
    ctypes.c_void_p,
]
user32.CreateDesktopW.restype = wintypes.HANDLE
user32.CloseDesktop.argtypes = [wintypes.HANDLE]
user32.CloseDesktop.restype = wintypes.BOOL
user32.OpenDesktopW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
user32.OpenDesktopW.restype = wintypes.HANDLE
user32.GetThreadDesktop.argtypes = [wintypes.DWORD]
user32.GetThreadDesktop.restype = wintypes.HANDLE
user32.SetThreadDesktop.argtypes = [wintypes.HANDLE]
user32.SetThreadDesktop.restype = wintypes.BOOL
user32.GetUserObjectInformationW.argtypes = [
    wintypes.HANDLE,
    ctypes.c_int,
    ctypes.c_void_p,
    wintypes.DWORD,
    ctypes.POINTER(wintypes.DWORD),
]
user32.GetUserObjectInformationW.restype = wintypes.BOOL
user32.GetProcessWindowStation.restype = wintypes.HANDLE

user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
user32.SetProcessDPIAware.restype = wintypes.BOOL
user32.IsProcessDPIAware.restype = wintypes.BOOL
user32.GetDpiForSystem.restype = wintypes.UINT
user32.GetDpiForWindow.argtypes = [wintypes.HWND]
user32.GetDpiForWindow.restype = wintypes.UINT
user32.GetSystemMetrics.argtypes = [ctypes.c_int]
user32.GetSystemMetrics.restype = ctypes.c_int

WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
user32.EnumWindows.restype = wintypes.BOOL
user32.EnumChildWindows.argtypes = [wintypes.HWND, WNDENUMPROC, wintypes.LPARAM]
user32.EnumChildWindows.restype = wintypes.BOOL
user32.IsWindow.argtypes = [wintypes.HWND]
user32.IsWindow.restype = wintypes.BOOL
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.IsWindowVisible.restype = wintypes.BOOL
user32.IsWindowEnabled.argtypes = [wintypes.HWND]
user32.IsWindowEnabled.restype = wintypes.BOOL
user32.IsIconic.argtypes = [wintypes.HWND]
user32.IsIconic.restype = wintypes.BOOL
user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
user32.GetWindowTextLengthW.restype = ctypes.c_int
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowTextW.restype = ctypes.c_int
user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetClassNameW.restype = ctypes.c_int
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(RECT)]
user32.GetWindowRect.restype = wintypes.BOOL
user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(RECT)]
user32.GetClientRect.restype = wintypes.BOOL
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
user32.GetWindow.restype = wintypes.HWND
user32.GetParent.argtypes = [wintypes.HWND]
user32.GetParent.restype = wintypes.HWND
user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
user32.GetAncestor.restype = wintypes.HWND
user32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
user32.ScreenToClient.argtypes = [wintypes.HWND, ctypes.POINTER(POINT)]
user32.ScreenToClient.restype = wintypes.BOOL
user32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(POINT)]
user32.ClientToScreen.restype = wintypes.BOOL
user32.MapWindowPoints.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.POINTER(POINT), wintypes.UINT]
user32.MapWindowPoints.restype = ctypes.c_int
user32.WindowFromPoint.argtypes = [POINT]
user32.WindowFromPoint.restype = wintypes.HWND
user32.ChildWindowFromPointEx.argtypes = [wintypes.HWND, POINT, wintypes.UINT]
user32.ChildWindowFromPointEx.restype = wintypes.HWND
user32.RealChildWindowFromPoint.argtypes = [wintypes.HWND, POINT]
user32.RealChildWindowFromPoint.restype = wintypes.HWND
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.PostMessageW.restype = wintypes.BOOL
user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.SendMessageW.restype = ctypes.c_ssize_t
user32.SendMessageTimeoutW.argtypes = [
    wintypes.HWND,
    wintypes.UINT,
    wintypes.WPARAM,
    wintypes.LPARAM,
    wintypes.UINT,
    wintypes.UINT,
    ctypes.POINTER(ctypes.c_size_t),
]
user32.SendMessageTimeoutW.restype = ctypes.c_ssize_t
user32.SetWindowPos.argtypes = [
    wintypes.HWND,
    wintypes.HWND,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.UINT,
]
user32.SetWindowPos.restype = wintypes.BOOL
user32.MoveWindow.argtypes = [
    wintypes.HWND,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.BOOL,
]
user32.MoveWindow.restype = wintypes.BOOL
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.ShowWindow.restype = wintypes.BOOL
user32.IsZoomed.argtypes = [wintypes.HWND]
user32.IsZoomed.restype = wintypes.BOOL
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.SetForegroundWindow.restype = wintypes.BOOL
user32.BringWindowToTop.argtypes = [wintypes.HWND]
user32.BringWindowToTop.restype = wintypes.BOOL
user32.GetDC.argtypes = [wintypes.HWND]
user32.GetDC.restype = wintypes.HDC
user32.GetWindowDC.argtypes = [wintypes.HWND]
user32.GetWindowDC.restype = wintypes.HDC
user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
user32.ReleaseDC.restype = ctypes.c_int
user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
user32.PrintWindow.restype = wintypes.BOOL
user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetDesktopWindow.restype = wintypes.HWND
user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
user32.AttachThreadInput.restype = wintypes.BOOL
user32.GetKeyboardState.argtypes = [ctypes.c_void_p]
user32.GetKeyboardState.restype = wintypes.BOOL
user32.SetKeyboardState.argtypes = [ctypes.c_void_p]
user32.SetKeyboardState.restype = wintypes.BOOL
user32.SetFocus.argtypes = [wintypes.HWND]
user32.SetFocus.restype = wintypes.HWND
user32.GetFocus.restype = wintypes.HWND
user32.GetActiveWindow.restype = wintypes.HWND
user32.SetActiveWindow.argtypes = [wintypes.HWND]
user32.SetActiveWindow.restype = wintypes.HWND
user32.GetGUIThreadInfo.argtypes = [wintypes.DWORD, ctypes.POINTER(GUITHREADINFO)]
user32.GetGUIThreadInfo.restype = wintypes.BOOL
user32.GetClipboardSequenceNumber.restype = wintypes.DWORD
user32.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
user32.GetCursorPos.restype = wintypes.BOOL
user32.GetWindowPlacement.argtypes = [wintypes.HWND, ctypes.POINTER(WINDOWPLACEMENT)]
user32.GetWindowPlacement.restype = wintypes.BOOL
user32.SetWindowPlacement.argtypes = [wintypes.HWND, ctypes.POINTER(WINDOWPLACEMENT)]
user32.SetWindowPlacement.restype = wintypes.BOOL
user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
user32.MonitorFromWindow.restype = wintypes.HANDLE
user32.MonitorFromPoint.argtypes = [POINT, wintypes.DWORD]
user32.MonitorFromPoint.restype = wintypes.HANDLE
MONITORENUMPROC = ctypes.WINFUNCTYPE(
    wintypes.BOOL,
    wintypes.HANDLE,
    wintypes.HDC,
    ctypes.POINTER(RECT),
    wintypes.LPARAM,
)
user32.EnumDisplayMonitors.argtypes = [wintypes.HDC, ctypes.POINTER(RECT), MONITORENUMPROC, wintypes.LPARAM]
user32.EnumDisplayMonitors.restype = wintypes.BOOL
user32.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.POINTER(MONITORINFOEXW)]
user32.GetMonitorInfoW.restype = wintypes.BOOL
user32.EnumDisplayDevicesW.argtypes = [
    wintypes.LPCWSTR,
    wintypes.DWORD,
    ctypes.POINTER(DISPLAY_DEVICEW),
    wintypes.DWORD,
]
user32.EnumDisplayDevicesW.restype = wintypes.BOOL
try:
    _shcore = ctypes.WinDLL("shcore", use_last_error=True)
    _shcore.GetDpiForMonitor.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.POINTER(wintypes.UINT), ctypes.POINTER(wintypes.UINT)]
    _shcore.GetDpiForMonitor.restype = ctypes.c_long
except Exception:  # pragma: no cover - shcore is present on supported Windows
    _shcore = None


class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]


user32.GetLastInputInfo.argtypes = [ctypes.POINTER(LASTINPUTINFO)]
user32.GetLastInputInfo.restype = wintypes.BOOL
kernel32.GetTickCount64.restype = ctypes.c_uint64

gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
gdi32.CreateCompatibleDC.restype = wintypes.HDC
gdi32.DeleteDC.argtypes = [wintypes.HDC]
gdi32.DeleteDC.restype = wintypes.BOOL
gdi32.CreateDIBSection.argtypes = [
    wintypes.HDC,
    ctypes.POINTER(BITMAPINFOHEADER),
    wintypes.UINT,
    ctypes.POINTER(ctypes.c_void_p),
    wintypes.HANDLE,
    wintypes.DWORD,
]
gdi32.CreateDIBSection.restype = wintypes.HBITMAP
gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
gdi32.SelectObject.restype = wintypes.HGDIOBJ
gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
gdi32.DeleteObject.restype = wintypes.BOOL

dwmapi.DwmGetWindowAttribute.argtypes = [
    wintypes.HWND,
    wintypes.DWORD,
    ctypes.c_void_p,
    wintypes.DWORD,
]
dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long

ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
ole32.CoInitializeEx.restype = ctypes.c_long
ole32.CoUninitialize.restype = None
ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
ole32.CoTaskMemFree.restype = None

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def win_error(prefix: str = "") -> OSError:
    code = ctypes.get_last_error()
    exc = ctypes.WinError(code)
    if prefix:
        return OSError(code, f"{prefix}: {exc.strerror}")
    return OSError(code, exc.strerror)


def hwnd_int(hwnd: Any) -> int:
    if hwnd is None:
        return 0
    return int(hwnd)


def set_dpi_awareness() -> bool:
    """Opt the process into per-monitor v2 DPI before any window interaction."""
    try:
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 == -4
        if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return True
    except Exception:
        pass
    try:
        return bool(user32.SetProcessDPIAware())
    except Exception:
        return False


def get_current_desktop_name() -> str:
    hdesk = user32.GetThreadDesktop(kernel32.GetCurrentThreadId())
    if not hdesk:
        return ""
    needed = wintypes.DWORD(0)
    buf = ctypes.create_unicode_buffer(256)
    if not user32.GetUserObjectInformationW(
        hdesk, UOI_NAME, buf, ctypes.sizeof(buf), ctypes.byref(needed)
    ):
        return ""
    return buf.value


def create_hidden_desktop(name: str) -> int:
    handle = user32.CreateDesktopW(name, None, None, 0, DESKTOP_ALL_ACCESS, None)
    if not handle:
        raise win_error(f"CreateDesktopW({name})")
    return int(handle)


def close_desktop(handle: int) -> None:
    if handle:
        user32.CloseDesktop(wintypes.HANDLE(handle))


def create_job_object(*, kill_on_close: bool = True) -> int:
    handle = kernel32.CreateJobObjectW(None, None)
    if not handle:
        raise win_error("CreateJobObjectW")
    info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE if kill_on_close else 0
    ok = kernel32.SetInformationJobObject(
        handle,
        JobObjectExtendedLimitInformation,
        ctypes.byref(info),
        ctypes.sizeof(info),
    )
    if not ok:
        err = win_error("SetInformationJobObject")
        kernel32.CloseHandle(handle)
        raise err
    return int(handle)


def assign_process_to_job(job_handle: int, process_handle: int) -> bool:
    return bool(kernel32.AssignProcessToJobObject(wintypes.HANDLE(job_handle), wintypes.HANDLE(process_handle)))


def terminate_process(process_handle: int, exit_code: int = 1) -> bool:
    if not process_handle:
        return False
    return bool(kernel32.TerminateProcess(wintypes.HANDLE(process_handle), exit_code))


def terminate_job(job_handle: int, exit_code: int = 1) -> bool:
    if not job_handle:
        return False
    return bool(kernel32.TerminateJobObject(wintypes.HANDLE(job_handle), exit_code))


def wait_process(process_handle: int, timeout_ms: int = INFINITE) -> int:
    return int(kernel32.WaitForSingleObject(wintypes.HANDLE(process_handle), timeout_ms))


def close_handle(handle: Any) -> None:
    if handle:
        try:
            kernel32.CloseHandle(wintypes.HANDLE(handle))
        except Exception:
            pass


def get_process_exit_code(process_handle: int) -> int | None:
    code = wintypes.DWORD(0)
    if kernel32.GetExitCodeProcess(wintypes.HANDLE(process_handle), ctypes.byref(code)):
        return int(code.value)
    return None


def _build_environment_block(env: dict[str, str]) -> ctypes.Array[ctypes.c_wchar]:
    items = sorted(env.items(), key=lambda kv: kv[0].upper())
    block = "\0".join(f"{key}={value}" for key, value in items) + "\0\0"
    return ctypes.create_unicode_buffer(block, len(block) + 1)


def create_process(
    command_line: str,
    *,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    desktop: str | None = None,
    flags: int = CREATE_NO_WINDOW | CREATE_UNICODE_ENVIRONMENT,
    show_hidden: bool = True,
) -> tuple[int, int, int, int]:
    """Create a process; returns (process_handle, thread_handle, pid, tid).

    Handles are raw integer values and must be closed by the caller.
    """
    startup = STARTUPINFOW()
    startup.cb = ctypes.sizeof(STARTUPINFOW)
    if desktop:
        startup.lpDesktop = desktop
    if show_hidden:
        startup.dwFlags |= STARTF_USESHOWWINDOW
        startup.wShowWindow = SW_HIDE
    proc_info = PROCESS_INFORMATION()
    cmd_buf = ctypes.create_unicode_buffer(command_line)
    env_block = _build_environment_block(env) if env is not None else None
    env_ptr = ctypes.cast(env_block, ctypes.c_void_p) if env_block is not None else None
    ok = kernel32.CreateProcessW(
        None,
        cmd_buf,
        None,
        None,
        False,
        flags,
        env_ptr,
        cwd,
        ctypes.byref(startup),
        ctypes.byref(proc_info),
    )
    if not ok:
        raise win_error("CreateProcessW")
    return (
        int(proc_info.hProcess),
        int(proc_info.hThread),
        int(proc_info.dwProcessId),
        int(proc_info.dwThreadId),
    )


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
kernel32.Process32FirstW.restype = wintypes.BOOL
kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
kernel32.Process32NextW.restype = wintypes.BOOL
TH32CS_SNAPPROCESS = 0x00000002
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value


def get_process_tree_pids(root_pid: int) -> set[int]:
    """Return root_pid and all descendant PIDs currently alive."""
    snapshot = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snapshot or int(snapshot) == INVALID_HANDLE_VALUE:
        return {int(root_pid)}
    children: dict[int, list[int]] = {}
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while ok:
            pid = int(entry.th32ProcessID)
            ppid = int(entry.th32ParentProcessID)
            children.setdefault(ppid, []).append(pid)
            ok = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        close_handle(snapshot)
    result: set[int] = set()
    stack = [int(root_pid)]
    while stack:
        current = stack.pop()
        if current in result:
            continue
        result.add(current)
        stack.extend(children.get(current, []))
    return result


def get_process_path(pid: int) -> str:
    if pid <= 0:
        return ""
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(32768)
        size = wintypes.DWORD(len(buf))
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return buf.value
        return ""
    finally:
        close_handle(handle)


def enum_windows() -> list[int]:
    """Enumerate top-level windows on the calling thread's desktop."""
    handles: list[int] = []

    def _callback(hwnd: Any, _lparam: Any) -> bool:
        handles.append(hwnd_int(hwnd))
        return True

    callback = WNDENUMPROC(_callback)
    user32.EnumWindows(callback, 0)
    return handles


def is_window(hwnd: int) -> bool:
    return bool(user32.IsWindow(wintypes.HWND(hwnd)))


def is_window_visible(hwnd: int) -> bool:
    return bool(user32.IsWindowVisible(wintypes.HWND(hwnd)))


def is_window_enabled(hwnd: int) -> bool:
    return bool(user32.IsWindowEnabled(wintypes.HWND(hwnd)))


def get_parent(hwnd: int) -> int:
    return hwnd_int(user32.GetParent(wintypes.HWND(hwnd)))


def enum_child_windows(hwnd: int) -> list[int]:
    """Enumerate child/descendant windows of ``hwnd`` (EnumChildWindows order)."""
    handles: list[int] = []

    def _callback(child: Any, _lparam: Any) -> bool:
        handles.append(hwnd_int(child))
        return True

    callback = WNDENUMPROC(_callback)
    user32.EnumChildWindows(wintypes.HWND(hwnd), callback, 0)
    return handles


def is_iconic(hwnd: int) -> bool:
    return bool(user32.IsIconic(wintypes.HWND(hwnd)))


def get_window_text(hwnd: int) -> str:
    length = user32.GetWindowTextLengthW(wintypes.HWND(hwnd))
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 2)
    user32.GetWindowTextW(wintypes.HWND(hwnd), buf, len(buf))
    return buf.value


def get_class_name(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(512)
    n = user32.GetClassNameW(wintypes.HWND(hwnd), buf, len(buf))
    return buf.value[:n] if n > 0 else ""


def get_window_rect(hwnd: int) -> RECT:
    rect = RECT()
    if not user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rect)):
        return RECT()
    return rect


def get_client_rect(hwnd: int) -> RECT:
    rect = RECT()
    if not user32.GetClientRect(wintypes.HWND(hwnd), ctypes.byref(rect)):
        return RECT()
    return rect


def get_window_placement(hwnd: int) -> dict[str, Any] | None:
    """Return the Win32 WINDOWPLACEMENT as a JSON-serializable dict."""
    placement = WINDOWPLACEMENT()
    placement.length = ctypes.sizeof(WINDOWPLACEMENT)
    if not user32.GetWindowPlacement(wintypes.HWND(hwnd), ctypes.byref(placement)):
        return None
    return {
        "flags": int(placement.flags),
        "showCmd": int(placement.showCmd),
        "ptMinPosition": {"x": int(placement.ptMinPosition.x), "y": int(placement.ptMinPosition.y)},
        "ptMaxPosition": {"x": int(placement.ptMaxPosition.x), "y": int(placement.ptMaxPosition.y)},
        "rcNormalPosition": RECT(
            placement.rcNormalPosition.left,
            placement.rcNormalPosition.top,
            placement.rcNormalPosition.right,
            placement.rcNormalPosition.bottom,
        ).to_dict(),
    }


def set_window_placement(hwnd: int, placement: dict[str, Any]) -> bool:
    """Restore a WINDOWPLACEMENT previously returned by :func:`get_window_placement`."""
    wp = WINDOWPLACEMENT()
    wp.length = ctypes.sizeof(WINDOWPLACEMENT)
    wp.flags = int(placement.get("flags", 0))
    wp.showCmd = int(placement.get("showCmd", 1))
    pt_min = placement.get("ptMinPosition") or {}
    pt_max = placement.get("ptMaxPosition") or {}
    wp.ptMinPosition.x = int(pt_min.get("x", 0))
    wp.ptMinPosition.y = int(pt_min.get("y", 0))
    wp.ptMaxPosition.x = int(pt_max.get("x", 0))
    wp.ptMaxPosition.y = int(pt_max.get("y", 0))
    rect = placement.get("rcNormalPosition") or {}
    wp.rcNormalPosition.left = int(rect.get("left", 0))
    wp.rcNormalPosition.top = int(rect.get("top", 0))
    wp.rcNormalPosition.right = int(rect.get("right", 0))
    wp.rcNormalPosition.bottom = int(rect.get("bottom", 0))
    return bool(user32.SetWindowPlacement(wintypes.HWND(hwnd), ctypes.byref(wp)))


def get_window_normal_rect(hwnd: int) -> RECT:
    """Normal (restored) rect; for minimized windows this is the restored geometry."""
    placement = get_window_placement(hwnd)
    if placement:
        rect = placement.get("rcNormalPosition") or {}
        if rect.get("width", 0) > 0 and rect.get("height", 0) > 0:
            return RECT(rect["left"], rect["top"], rect["right"], rect["bottom"])
    return get_window_rect(hwnd)


def _monitor_info(hmon: int) -> dict[str, Any] | None:
    info = MONITORINFOEXW()
    info.cbSize = ctypes.sizeof(MONITORINFOEXW)
    if not user32.GetMonitorInfoW(wintypes.HANDLE(hmon), ctypes.byref(info)):
        return None
    dpi = 96
    if _shcore is not None:
        try:
            dx = wintypes.UINT(96)
            dy = wintypes.UINT(96)
            if _shcore.GetDpiForMonitor(wintypes.HANDLE(hmon), 0, ctypes.byref(dx), ctypes.byref(dy)) == 0:
                dpi = int(dx.value)
        except Exception:
            pass
    return {
        "device": str(info.szDevice),
        "rect": RECT(
            info.rcMonitor.left,
            info.rcMonitor.top,
            info.rcMonitor.right,
            info.rcMonitor.bottom,
        ).to_dict(),
        "work_rect": RECT(
            info.rcWork.left,
            info.rcWork.top,
            info.rcWork.right,
            info.rcWork.bottom,
        ).to_dict(),
        "primary": bool(info.dwFlags & 0x1),
        "dpi": dpi,
    }


def get_display_monitors() -> list[dict[str, Any]]:
    """Enumerate active displays with device name, bounds, primary flag and DPI."""
    monitors: list[dict[str, Any]] = []

    def _callback(hmon: Any, _hdc: Any, _lprect: Any, _lparam: Any) -> bool:
        info = _monitor_info(hwnd_int(hmon))
        if info is not None:
            monitors.append(info)
        return True

    callback = MONITORENUMPROC(_callback)
    user32.EnumDisplayMonitors(None, None, callback, 0)
    return monitors


def get_display_devices() -> list[dict[str, Any]]:
    """Enumerate display adapters/devices via EnumDisplayDevicesW (read-only)."""
    devices: list[dict[str, Any]] = []
    for index in range(64):
        device = DISPLAY_DEVICEW()
        device.cb = ctypes.sizeof(DISPLAY_DEVICEW)
        if not user32.EnumDisplayDevicesW(None, index, ctypes.byref(device), 0):
            break
        flags = int(device.StateFlags)
        if not (flags & 0x1):  # DISPLAY_DEVICE_ACTIVE
            continue
        devices.append(
            {
                "index": index,
                "device_name": str(device.DeviceName),
                "device_string": str(device.DeviceString),
                "device_id": str(device.DeviceID),
                "device_key": str(device.DeviceKey),
                "state_flags": flags,
                "primary": bool(flags & 0x4),  # DISPLAY_DEVICE_PRIMARY_DEVICE
                "mirroring": bool(flags & 0x8),  # DISPLAY_DEVICE_MIRRORING_DRIVER
                "attached": bool(flags & 0x1),
            }
        )
    return devices


def monitor_from_window(hwnd: int) -> dict[str, Any] | None:
    """Return the monitor info for the display currently containing ``hwnd``."""
    hmon = user32.MonitorFromWindow(wintypes.HWND(hwnd), 2)  # MONITOR_DEFAULTTONEAREST
    if not hmon:
        return None
    return _monitor_info(hwnd_int(hmon))


def get_window_pid(hwnd: int) -> int:
    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
    return int(pid.value)


def get_window_thread_id(hwnd: int) -> int:
    """Return the GUI thread id that owns ``hwnd`` (0 on failure)."""
    try:
        return int(user32.GetWindowThreadProcessId(wintypes.HWND(int(hwnd)), None) or 0)
    except Exception:
        return 0


def get_current_thread_id() -> int:
    """Return the calling thread's Win32 thread id."""
    try:
        return int(kernel32.GetCurrentThreadId())
    except Exception:
        return 0


def attach_thread_input(attach: bool, id_attach: int, id_attach_to: int) -> bool:
    """Thin AttachThreadInput wrapper; never touches the physical foreground."""
    try:
        return bool(
            user32.AttachThreadInput(
                wintypes.DWORD(int(id_attach)),
                wintypes.DWORD(int(id_attach_to)),
                wintypes.BOOL(bool(attach)),
            )
        )
    except Exception:
        return False


def get_keyboard_state() -> bytes | None:
    """Return the calling thread's 256-byte keyboard state (requires attachment)."""
    try:
        buf = (ctypes.c_byte * 256)()
        if not user32.GetKeyboardState(ctypes.byref(buf)):
            return None
        return bytes((int(value) & 0xFF) for value in buf)
    except Exception:
        return None


def set_keyboard_state(state: bytes) -> bool:
    """Apply a 256-byte thread keyboard state to the attached input queue."""
    try:
        raw = bytes(state)
        if len(raw) != 256:
            return False
        buf = (ctypes.c_byte * 256)(*[value - 256 if value > 127 else value for value in raw])
        return bool(user32.SetKeyboardState(ctypes.byref(buf)))
    except Exception:
        return False


def get_thread_gui_info(thread_id: int) -> dict[str, Any]:
    """Read a thread's active/focus HWNDs without activating anything."""
    info = GUITHREADINFO()
    info.cbSize = ctypes.sizeof(GUITHREADINFO)
    try:
        ok = bool(user32.GetGUIThreadInfo(wintypes.DWORD(int(thread_id)), ctypes.byref(info)))
    except Exception:
        ok = False
    if not ok:
        return {"ok": False, "flags": 0, "active_hwnd": 0, "focus_hwnd": 0}
    return {
        "ok": True,
        "flags": int(info.flags),
        "active_hwnd": hwnd_int(info.hwndActive),
        "focus_hwnd": hwnd_int(info.hwndFocus),
    }


def set_focus(hwnd: int) -> bool:
    """SetFocus inside an attached thread input queue; confirms the resulting focus."""
    try:
        user32.SetFocus(wintypes.HWND(int(hwnd)))
        return hwnd_int(user32.GetFocus()) == int(hwnd)
    except Exception:
        return False


def set_active_window(hwnd: int) -> bool:
    """SetActiveWindow inside an attached thread input queue (never SetForegroundWindow)."""
    try:
        user32.SetActiveWindow(wintypes.HWND(int(hwnd)))
        return hwnd_int(user32.GetActiveWindow()) == int(hwnd)
    except Exception:
        return False


def is_window_cloaked(hwnd: int) -> bool:
    cloaked = wintypes.DWORD(0)
    try:
        hr = dwmapi.DwmGetWindowAttribute(
            wintypes.HWND(hwnd),
            DWMWA_CLOAKED,
            ctypes.byref(cloaked),
            ctypes.sizeof(cloaked),
        )
        return hr == 0 and bool(cloaked.value)
    except Exception:
        return False


def get_extended_frame_bounds(hwnd: int) -> RECT | None:
    """Visible frame bounds (DWM extended frame bounds), excluding invisible borders."""
    rect = RECT()
    try:
        hr = dwmapi.DwmGetWindowAttribute(
            wintypes.HWND(hwnd),
            9,  # DWMWA_EXTENDED_FRAME_BOUNDS
            ctypes.byref(rect),
            ctypes.sizeof(rect),
        )
        if hr == 0 and rect.width() > 0 and rect.height() > 0:
            return rect
    except Exception:
        pass
    return None


def get_window_style(hwnd: int) -> int:
    return int(user32.GetWindowLongPtrW(wintypes.HWND(hwnd), GWL_EXSTYLE))


def get_window_gwl_style(hwnd: int) -> int:
    return int(user32.GetWindowLongPtrW(wintypes.HWND(hwnd), GWL_STYLE)) & 0xFFFFFFFF


def get_window_owner(hwnd: int) -> int:
    return hwnd_int(user32.GetWindow(wintypes.HWND(hwnd), GW_OWNER))


def screen_to_client(hwnd: int, x: int, y: int) -> tuple[int, int]:
    point = POINT(x, y)
    if not user32.ScreenToClient(wintypes.HWND(hwnd), ctypes.byref(point)):
        return (x, y)
    return (int(point.x), int(point.y))


def client_to_screen(hwnd: int, x: int, y: int) -> tuple[int, int]:
    point = POINT(x, y)
    if not user32.ClientToScreen(wintypes.HWND(hwnd), ctypes.byref(point)):
        return (x, y)
    return (int(point.x), int(point.y))


def window_from_point(x: int, y: int) -> int:
    return hwnd_int(user32.WindowFromPoint(POINT(int(x), int(y))))


def child_window_from_point(hwnd: int, x: int, y: int, *, screen_coords: bool = False) -> int:
    if screen_coords:
        x, y = screen_to_client(hwnd, x, y)
    return hwnd_int(
        user32.ChildWindowFromPointEx(
            wintypes.HWND(hwnd),
            POINT(int(x), int(y)),
            CWP_SKIPINVISIBLE | CWP_SKIPDISABLED | CWP_SKIPTRANSPARENT,
        )
    )


def real_child_window_from_point(hwnd: int, x: int, y: int, *, screen_coords: bool = False) -> int:
    if screen_coords:
        x, y = screen_to_client(hwnd, x, y)
    return hwnd_int(user32.RealChildWindowFromPoint(wintypes.HWND(hwnd), POINT(int(x), int(y))))


def get_ancestor(hwnd: int, flags: int = GA_ROOT) -> int:
    return hwnd_int(user32.GetAncestor(wintypes.HWND(hwnd), flags))


def post_message(hwnd: int, msg: int, wparam: int = 0, lparam: int = 0) -> bool:
    return bool(user32.PostMessageW(wintypes.HWND(hwnd), msg, wintypes.WPARAM(wparam), wintypes.LPARAM(lparam)))


def send_message_timeout(
    hwnd: int,
    msg: int,
    wparam: int = 0,
    lparam: int = 0,
    timeout_ms: int = 1000,
) -> int | None:
    result = ctypes.c_size_t(0)
    ok = user32.SendMessageTimeoutW(
        wintypes.HWND(hwnd),
        msg,
        wintypes.WPARAM(wparam),
        wintypes.LPARAM(lparam),
        SMTO_ABORTIFHUNG | SMTO_BLOCK,
        timeout_ms,
        ctypes.byref(result),
    )
    if not ok:
        return None
    return int(result.value)


def get_control_text(hwnd: int, timeout_ms: int = 500) -> str | None:
    length = send_message_timeout(hwnd, WM_GETTEXTLENGTH, 0, 0, timeout_ms)
    if length is None:
        return None
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 2)
    ptr = ctypes.cast(buf, ctypes.c_void_p).value or 0
    result = send_message_timeout(hwnd, WM_GETTEXT, length + 1, ptr, timeout_ms)
    if result is None:
        return None
    return buf.value


def set_control_text(hwnd: int, text: str, timeout_ms: int = 1000) -> bool:
    buf = ctypes.create_unicode_buffer(str(text))
    ptr = ctypes.cast(buf, ctypes.c_void_p).value or 0
    result = send_message_timeout(hwnd, WM_SETTEXT, 0, ptr, timeout_ms)
    return result is not None


def send_message_string(hwnd: int, msg: int, wparam: int, text: str, timeout_ms: int = 1000) -> int | None:
    """SendMessageTimeoutW with a wide-string lParam (e.g. EM_REPLACESEL)."""
    buf = ctypes.create_unicode_buffer(str(text))
    ptr = ctypes.cast(buf, ctypes.c_void_p).value or 0
    return send_message_timeout(hwnd, msg, wparam, ptr, timeout_ms)


def get_edit_selection(hwnd: int, timeout_ms: int = 800) -> tuple[int, int] | None:
    """Return (start, end) selection of a standard EDIT/RichEdit control via EM_GETSEL."""
    start = wintypes.DWORD(0)
    end = wintypes.DWORD(0)
    result = ctypes.c_size_t(0)
    start_ptr = ctypes.cast(ctypes.byref(start), ctypes.c_void_p).value or 0
    end_ptr = ctypes.cast(ctypes.byref(end), ctypes.c_void_p).value or 0
    try:
        ok = user32.SendMessageTimeoutW(
            wintypes.HWND(hwnd),
            EM_GETSEL,
            wintypes.WPARAM(start_ptr),
            wintypes.LPARAM(end_ptr),
            SMTO_ABORTIFHUNG | SMTO_BLOCK,
            int(timeout_ms),
            ctypes.byref(result),
        )
    except Exception:
        return None
    if not ok:
        return None
    start_value, end_value = int(start.value), int(end.value)
    packed = int(result.value)
    if start_value == 0 and end_value == 0 and packed not in (0, 0xFFFFFFFF):
        start_value = packed & 0xFFFF
        end_value = (packed >> 16) & 0xFFFF
    return (start_value, end_value)


def map_virtual_key(vk: int, map_type: int = 0) -> int:
    try:
        return int(user32.MapVirtualKeyW(int(vk), int(map_type))) & 0xFFFF
    except Exception:
        return 0


def show_window(hwnd: int, cmd: int) -> bool:
    return bool(user32.ShowWindow(wintypes.HWND(hwnd), int(cmd)))


def show_window_no_activate(hwnd: int) -> bool:
    """SW_SHOWNOACTIVATE wrapper: never calls SetForegroundWindow/BringWindowToTop."""
    return show_window(hwnd, SW_SHOWNOACTIVATE)


def set_window_pos(
    hwnd: int,
    insert_after: int = 0,
    x: int = 0,
    y: int = 0,
    cx: int = 0,
    cy: int = 0,
    flags: int = SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE,
) -> bool:
    return bool(
        user32.SetWindowPos(
            wintypes.HWND(hwnd),
            wintypes.HWND(insert_after),
            x,
            y,
            cx,
            cy,
            flags,
        )
    )


def move_window(hwnd: int, x: int, y: int, width: int, height: int, repaint: bool = True) -> bool:
    return bool(user32.MoveWindow(wintypes.HWND(hwnd), x, y, width, height, repaint))


def window_hit_test(hwnd: int, x: int, y: int, timeout_ms: int = 150) -> int | None:
    """Ask a window what part of itself is at screen point (x, y) without moving the cursor."""
    lparam = ((int(y) & 0xFFFF) << 16) | (int(x) & 0xFFFF)
    result = send_message_timeout(hwnd, WM_NCHITTEST, 0, lparam, timeout_ms)
    if result is None:
        return None
    if result >= 0x80000000:
        # LRESULT is signed; map negative hit codes (e.g. HTTRANSPARENT = -1).
        return -1
    return int(result) & 0xFFFF


def is_zoomed(hwnd: int) -> bool:
    return bool(user32.IsZoomed(wintypes.HWND(hwnd)))


def minimize_window(hwnd: int) -> bool:
    return bool(user32.ShowWindow(wintypes.HWND(hwnd), SW_MINIMIZE))


def toggle_maximize_window(hwnd: int) -> bool:
    if is_zoomed(hwnd):
        return bool(user32.ShowWindow(wintypes.HWND(hwnd), SW_RESTORE))
    return bool(user32.ShowWindow(wintypes.HWND(hwnd), SW_MAXIMIZE))


def activate_window(hwnd: int) -> bool:
    """Restore (if minimized), raise and focus an already-running hidden-desktop window."""
    if not hwnd or not is_window(hwnd):
        return False
    if is_iconic(hwnd):
        user32.ShowWindow(wintypes.HWND(hwnd), SW_RESTORE)
    elif not is_window_visible(hwnd):
        user32.ShowWindow(wintypes.HWND(hwnd), SW_SHOW)
    user32.SetWindowPos(
        wintypes.HWND(hwnd),
        wintypes.HWND(HWND_TOP),
        0,
        0,
        0,
        0,
        SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW,
    )
    try:
        user32.SetForegroundWindow(wintypes.HWND(hwnd))
    except Exception:
        pass
    try:
        user32.BringWindowToTop(wintypes.HWND(hwnd))
    except Exception:
        pass
    return True


def set_window_rect(hwnd: int, x: int, y: int, width: int, height: int) -> bool:
    """Move/resize a window without changing z-order; used for interactive dragging in preview."""
    return bool(
        user32.SetWindowPos(
            wintypes.HWND(hwnd),
            0,
            int(x),
            int(y),
            int(width),
            int(height),
            SWP_NOZORDER | SWP_NOACTIVATE,
        )
    )


def get_virtual_screen_metrics() -> tuple[int, int, int, int]:
    return (
        int(user32.GetSystemMetrics(SM_XVIRTUALSCREEN)),
        int(user32.GetSystemMetrics(SM_YVIRTUALSCREEN)),
        int(user32.GetSystemMetrics(SM_CXVIRTUALSCREEN)),
        int(user32.GetSystemMetrics(SM_CYVIRTUALSCREEN)),
    )


def get_dpi_for_window(hwnd: int) -> int:
    try:
        dpi = int(user32.GetDpiForWindow(wintypes.HWND(hwnd)))
        if dpi > 0:
            return dpi
    except Exception:
        pass
    try:
        dpi = int(user32.GetDpiForSystem())
        if dpi > 0:
            return dpi
    except Exception:
        pass
    return 96


def capture_window_bitmap(hwnd: int, width: int, height: int, flags: int = PW_RENDERFULLCONTENT) -> bytes | None:
    """Render a single window into a top-down 32-bit BGRA buffer via PrintWindow."""
    if width <= 0 or height <= 0:
        return None
    hdc_ref = user32.GetDC(wintypes.HWND(hwnd))
    if not hdc_ref:
        hdc_ref = user32.GetDC(None)
    memdc = gdi32.CreateCompatibleDC(hdc_ref)
    if not memdc:
        if hdc_ref:
            user32.ReleaseDC(wintypes.HWND(hwnd), hdc_ref)
        return None
    hbitmap = None
    old = None
    try:
        bmi = BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.biWidth = width
        bmi.biHeight = -height  # top-down
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        bmi.biCompression = 0  # BI_RGB
        bits = ctypes.c_void_p()
        hbitmap = gdi32.CreateDIBSection(
            memdc,
            ctypes.byref(bmi),
            DIB_RGB_COLORS,
            ctypes.byref(bits),
            None,
            0,
        )
        if not hbitmap or not bits.value:
            return None
        old = gdi32.SelectObject(memdc, hbitmap)
        ok = user32.PrintWindow(wintypes.HWND(hwnd), memdc, flags)
        if not ok:
            # Retry with legacy flags (0) as some classic controls need it.
            if flags != 0:
                ok = user32.PrintWindow(wintypes.HWND(hwnd), memdc, 0)
        if not ok:
            return None
        return ctypes.string_at(bits.value, width * height * 4)
    finally:
        if old:
            gdi32.SelectObject(memdc, old)
        if hbitmap:
            gdi32.DeleteObject(hbitmap)
        gdi32.DeleteDC(memdc)
        if hdc_ref:
            user32.ReleaseDC(wintypes.HWND(hwnd), hdc_ref)


def get_cursor_pos() -> tuple[int, int]:
    point = POINT()
    if user32.GetCursorPos(ctypes.byref(point)):
        return int(point.x), int(point.y)
    return (-1, -1)


def get_foreground_window() -> int:
    return hwnd_int(user32.GetForegroundWindow())


def get_last_input_age_ms() -> int | None:
    """Milliseconds since the last physical mouse/keyboard input in this session."""
    info = LASTINPUTINFO()
    info.cbSize = ctypes.sizeof(LASTINPUTINFO)
    if not user32.GetLastInputInfo(ctypes.byref(info)):
        return None
    tick = int(kernel32.GetTickCount64()) & 0xFFFFFFFF
    elapsed = (tick - int(info.dwTime)) & 0xFFFFFFFF
    # dwTime wraps every 49.7 days; a value beyond a day is treated as "old".
    if elapsed > 86_400_000:
        return 86_400_000
    return elapsed


def get_clipboard_sequence_number() -> int:
    return int(user32.GetClipboardSequenceNumber())


def is_current_process_dpi_aware() -> bool:
    try:
        return bool(user32.IsProcessDPIAware())
    except Exception:
        return False
