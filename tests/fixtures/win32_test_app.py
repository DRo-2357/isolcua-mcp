"""Small classic Win32 test window with standard controls (pure ctypes).

Used by integration tests inside the hidden desktop:
- STATIC label (id 100)
- EDIT single-line (id 101)
- BUTTON "Click Me" (id 102) -> sets label to "Button clicked"
- LISTBOX (id 103) -> gets "clicked" appended when button is clicked
- EDIT multi-line (id 104)

Extra switches for render-pipeline tests:
- ``--hwnd-file PATH`` writes the top-level HWND (decimal) once the window exists.
- ``--hang`` stops pumping messages after the window is shown, so PrintWindow /
  SendMessage block forever (used to verify capture hang isolation).
"""

from __future__ import annotations

import argparse
import ctypes
import time
from ctypes import wintypes

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

WS_OVERLAPPEDWINDOW = 0x00CF0000
WS_POPUP = 0x80000000
WS_CHILD = 0x40000000
WS_VISIBLE = 0x10000000
WS_BORDER = 0x00800000
WS_TABSTOP = 0x00010000
WS_VSCROLL = 0x00200000
ES_AUTOHSCROLL = 0x0080
ES_MULTILINE = 0x0004
ES_AUTOVSCROLL = 0x0040
BS_PUSHBUTTON = 0x00000000
LBS_NOTIFY = 0x0001
WM_DESTROY = 0x0002
WM_COMMAND = 0x0111
WM_CREATE = 0x0001
WM_CLOSE = 0x0010
WM_SETTEXT = 0x000C
WM_SIZE = 0x0005
BN_CLICKED = 0
LB_ADDSTRING = 0x0180
SW_SHOW = 5
SW_SHOWNORMAL = 1
COLOR_WINDOW = 5


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("style", wintypes.UINT),
        ("lpfnWndProc", ctypes.c_void_p),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", wintypes.HICON),
    ]


class MSG(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("message", wintypes.UINT),
        ("wParam", wintypes.WPARAM),
        ("lParam", wintypes.LPARAM),
        ("time", wintypes.DWORD),
        ("pt_x", wintypes.LONG),
        ("pt_y", wintypes.LONG),
    ]


WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.DefWindowProcW.restype = ctypes.c_ssize_t
user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
user32.RegisterClassExW.restype = wintypes.ATOM
user32.CreateWindowExW.argtypes = [
    wintypes.DWORD,
    wintypes.LPCWSTR,
    wintypes.LPCWSTR,
    wintypes.DWORD,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.HWND,
    wintypes.HMENU,
    wintypes.HINSTANCE,
    wintypes.LPVOID,
]
user32.CreateWindowExW.restype = wintypes.HWND
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.UpdateWindow.argtypes = [wintypes.HWND]
user32.GetMessageW.argtypes = [ctypes.POINTER(MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
user32.GetMessageW.restype = ctypes.c_int
user32.TranslateMessage.argtypes = [ctypes.POINTER(MSG)]
user32.DispatchMessageW.argtypes = [ctypes.POINTER(MSG)]
user32.DispatchMessageW.restype = ctypes.c_ssize_t
user32.SetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPCWSTR]
user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.SendMessageW.restype = ctypes.c_ssize_t
user32.PostQuitMessage.argtypes = [ctypes.c_int]
user32.DestroyWindow.argtypes = [wintypes.HWND]
user32.SetFocus.argtypes = [wintypes.HWND]
user32.SetFocus.restype = wintypes.HWND
kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HINSTANCE

handles: dict[str, int] = {}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--title", default="WMIS Test Window")
    parser.add_argument("--x", type=int, default=120)
    parser.add_argument("--y", type=int, default=120)
    parser.add_argument("--width", type=int, default=620)
    parser.add_argument("--height", type=int, default=420)
    parser.add_argument("--hwnd-file", default="")
    parser.add_argument("--hang", action="store_true", help="Stop pumping messages after the window is shown.")
    parser.add_argument("--popup-on-click", action="store_true", help="Open a second top-level window after the button is clicked.")
    parser.add_argument(
        "--transparent-overlay",
        action="store_true",
        help="Add a WS_EX_TRANSPARENT child covering the client (like Chromium's Intermediate D3D Window).",
    )
    args = parser.parse_args()
    try:
        user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        pass

    hinstance = kernel32.GetModuleHandleW(None)

    def wndproc(hwnd, msg, wparam, lparam):
        if msg == WM_CREATE:
            return 0
        if msg == WM_COMMAND:
            control_id = int(wparam) & 0xFFFF
            notification = (int(wparam) >> 16) & 0xFFFF
            if notification == BN_CLICKED and control_id == 102:
                user32.SetWindowTextW(handles.get("label", 0), "Button clicked")
                user32.SendMessageW(handles.get("listbox", 0), LB_ADDSTRING, 0, ctypes.cast(ctypes.c_wchar_p("clicked"), ctypes.c_void_p).value or 0)
                if args.popup_on_click and not handles.get("popup"):
                    popup = user32.CreateWindowExW(
                        0x08000000 | 0x00000080,  # WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW
                        "WmisTestWindowClass",
                        "WMIS Popup",
                        WS_POPUP,
                        320,
                        320,
                        360,
                        200,
                        None,
                        None,
                        hinstance,
                        None,
                    )
                    if popup:
                        handles["popup"] = int(popup)
                        user32.ShowWindow(popup, 4)  # SW_SHOWNOACTIVATE
                        user32.UpdateWindow(popup)
            return 0
        if msg == WM_CLOSE:
            user32.DestroyWindow(hwnd)
            return 0
        if msg == WM_DESTROY:
            user32.PostQuitMessage(0)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    proc = WNDPROC(wndproc)
    wc = WNDCLASSEXW()
    wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
    wc.style = 0
    wc.lpfnWndProc = ctypes.cast(proc, ctypes.c_void_p)
    wc.hInstance = hinstance
    wc.hbrBackground = wintypes.HBRUSH(COLOR_WINDOW + 1)
    wc.lpszClassName = "WmisTestWindowClass"
    atom = user32.RegisterClassExW(ctypes.byref(wc))
    if not atom:
        raise ctypes.WinError(ctypes.get_last_error())

    hwnd = user32.CreateWindowExW(
        0,
        "WmisTestWindowClass",
        args.title,
        WS_OVERLAPPEDWINDOW,
        args.x,
        args.y,
        args.width,
        args.height,
        None,
        None,
        hinstance,
        None,
    )
    if not hwnd:
        raise ctypes.WinError(ctypes.get_last_error())

    def child(cls: str, text: str, style: int, x: int, y: int, w: int, h: int, cid: int) -> int:
        handle = user32.CreateWindowExW(
            0,
            cls,
            text,
            WS_CHILD | WS_VISIBLE | style,
            x,
            y,
            w,
            h,
            hwnd,
            wintypes.HMENU(cid),
            hinstance,
            None,
        )
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        return int(handle)

    handles["label"] = child("STATIC", "Ready", 0, 20, 20, 250, 24, 100)
    handles["edit"] = child("EDIT", "", WS_BORDER | WS_TABSTOP | ES_AUTOHSCROLL, 20, 55, 360, 28, 101)
    handles["button"] = child("BUTTON", "Click Me", BS_PUSHBUTTON | WS_BORDER | WS_TABSTOP, 400, 54, 110, 30, 102)
    handles["listbox"] = child("LISTBOX", "", WS_BORDER | WS_VSCROLL | LBS_NOTIFY | WS_TABSTOP, 20, 100, 360, 150, 103)
    handles["multiline"] = child(
        "EDIT",
        "",
        WS_BORDER | WS_TABSTOP | ES_MULTILINE | ES_AUTOVSCROLL | WS_VSCROLL,
        20,
        265,
        490,
        100,
        104,
    )
    if args.transparent_overlay:
        overlay = user32.CreateWindowExW(
            0x00000020,  # WS_EX_TRANSPARENT
            "STATIC",
            "",
            WS_CHILD | WS_VISIBLE,
            0,
            0,
            620,
            420,
            hwnd,
            wintypes.HMENU(105),
            hinstance,
            None,
        )
        if not overlay:
            raise ctypes.WinError(ctypes.get_last_error())
        handles["overlay"] = int(overlay)
    user32.ShowWindow(hwnd, SW_SHOW)
    user32.UpdateWindow(hwnd)

    if args.hwnd_file:
        try:
            with open(args.hwnd_file, "w", encoding="utf-8") as handle:
                handle.write(str(int(hwnd)))
        except OSError:
            pass

    if args.hang:
        # Never pump messages again: PrintWindow / SendMessage to this window block forever.
        while True:
            time.sleep(3600)

    msg = MSG()
    while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
        user32.TranslateMessage(ctypes.byref(msg))
        user32.DispatchMessageW(ctypes.byref(msg))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
