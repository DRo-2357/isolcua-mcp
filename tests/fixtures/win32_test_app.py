"""Small classic Win32 test window with standard controls (pure ctypes).

Used by integration tests inside the hidden desktop:
- STATIC label (id 100)
- EDIT single-line (id 101)
- BUTTON "Click Me" (id 102) -> sets label to "Button clicked"
- LISTBOX (id 103) -> gets "clicked" appended when button is clicked
- EDIT multi-line (id 104)
- STATIC double-click counter (id 106) -> "dbl=N"
- STATIC edit state (id 107) -> "sel=<start>,<end> len=<len>" for id 104

Extra switches for render-pipeline tests:
- ``--hwnd-file PATH`` writes the top-level HWND (decimal) once the window exists.
- ``--hang`` stops pumping messages after the window is shown, so PrintWindow /
  SendMessage block forever (used to verify capture hang isolation).
- ``--events-file PATH`` appends one JSON object per line for received input
  messages (mouse, keyboard), BN_CLICKED commands from id 102, and edit
  selection/length changes for id 104.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import threading
import time
from ctypes import wintypes

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
comctl32 = ctypes.WinDLL("comctl32", use_last_error=True)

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
WM_TIMER = 0x0113
BN_CLICKED = 0
LB_ADDSTRING = 0x0180
SW_SHOW = 5
SW_SHOWNORMAL = 1
COLOR_WINDOW = 5

# Input messages recorded to --events-file.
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
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_CHAR = 0x0102
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105

MOUSE_MESSAGES = {
    WM_MOUSEMOVE: "WM_MOUSEMOVE",
    WM_LBUTTONDOWN: "WM_LBUTTONDOWN",
    WM_LBUTTONUP: "WM_LBUTTONUP",
    WM_LBUTTONDBLCLK: "WM_LBUTTONDBLCLK",
    WM_RBUTTONDOWN: "WM_RBUTTONDOWN",
    WM_RBUTTONUP: "WM_RBUTTONUP",
    WM_RBUTTONDBLCLK: "WM_RBUTTONDBLCLK",
    WM_MBUTTONDOWN: "WM_MBUTTONDOWN",
    WM_MBUTTONUP: "WM_MBUTTONUP",
    WM_MBUTTONDBLCLK: "WM_MBUTTONDBLCLK",
}
KEY_MESSAGES = {
    WM_KEYDOWN: "WM_KEYDOWN",
    WM_KEYUP: "WM_KEYUP",
    WM_CHAR: "WM_CHAR",
    WM_SYSKEYDOWN: "WM_SYSKEYDOWN",
    WM_SYSKEYUP: "WM_SYSKEYUP",
}
KEY_UP_MESSAGES = {WM_KEYUP, WM_SYSKEYUP}

VK_SHIFT = 0x10
VK_CONTROL = 0x11
VK_MENU = 0x12

EM_GETSEL = 0x00B0
WM_GETTEXTLENGTH = 0x000E
EDIT_STATE_TIMER_ID = 1
EDIT_STATE_TIMER_MS = 100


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
SUBCLASSPROC = ctypes.WINFUNCTYPE(
    ctypes.c_ssize_t,
    wintypes.HWND,
    wintypes.UINT,
    wintypes.WPARAM,
    wintypes.LPARAM,
    ctypes.c_size_t,
    ctypes.c_size_t,
)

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
user32.GetKeyState.argtypes = [ctypes.c_int]
user32.GetKeyState.restype = ctypes.c_short
user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
user32.GetAsyncKeyState.restype = ctypes.c_short
user32.GetKeyboardState.argtypes = [ctypes.c_void_p]
user32.GetKeyboardState.restype = wintypes.BOOL
user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetActiveWindow.restype = wintypes.HWND
user32.GetFocus.restype = wintypes.HWND
user32.GetDlgCtrlID.argtypes = [wintypes.HWND]
user32.GetDlgCtrlID.restype = ctypes.c_int
user32.GetParent.argtypes = [wintypes.HWND]
user32.GetParent.restype = wintypes.HWND
user32.SetTimer.argtypes = [wintypes.HWND, ctypes.c_size_t, wintypes.UINT, ctypes.c_void_p]
user32.SetTimer.restype = ctypes.c_size_t
comctl32.SetWindowSubclass.argtypes = [wintypes.HWND, SUBCLASSPROC, ctypes.c_size_t, ctypes.c_size_t]
comctl32.SetWindowSubclass.restype = wintypes.BOOL
comctl32.DefSubclassProc.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
comctl32.DefSubclassProc.restype = ctypes.c_ssize_t
kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HINSTANCE

handles: dict[str, int] = {}


def _signed_word(value: int) -> int:
    word = value & 0xFFFF
    return word - 0x10000 if word & 0x8000 else word


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--title", default="WMIS Test Window")
    parser.add_argument("--x", type=int, default=120)
    parser.add_argument("--y", type=int, default=120)
    parser.add_argument("--width", type=int, default=620)
    parser.add_argument("--height", type=int, default=420)
    parser.add_argument("--hwnd-file", default="")
    parser.add_argument("--events-file", default="", help="Append received input/command/edit-state events as JSON lines.")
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

    events_lock = threading.Lock()
    events_handle = None
    if args.events_file:
        try:
            events_handle = open(args.events_file, "a", encoding="utf-8", buffering=1)
        except OSError:
            events_handle = None

    def emit(event: dict) -> None:
        if events_handle is None:
            return
        event.setdefault("ts", time.time())
        line = json.dumps(event, ensure_ascii=False)
        with events_lock:
            try:
                events_handle.write(line + "\n")
                events_handle.flush()
            except OSError:
                pass

    dbl_count = 0
    edit_state_prev: list[int | None] = [None]
    subclass_callbacks: list[object] = []

    def control_id_of(hwnd: int) -> int | None:
        if not user32.GetParent(hwnd):
            return None
        return int(user32.GetDlgCtrlID(hwnd))

    def update_edit_state(record: bool) -> None:
        multiline = handles.get("multiline")
        if not multiline:
            return
        start = wintypes.DWORD(0)
        end = wintypes.DWORD(0)
        user32.SendMessageW(
            multiline,
            EM_GETSEL,
            ctypes.cast(ctypes.pointer(start), ctypes.c_void_p).value or 0,
            ctypes.cast(ctypes.pointer(end), ctypes.c_void_p).value or 0,
        )
        length = int(user32.SendMessageW(multiline, WM_GETTEXTLENGTH, 0, 0))
        state = [int(start.value), int(end.value), length]
        if state == edit_state_prev[0]:
            return
        edit_state_prev[0] = state
        status_label = handles.get("edit_state")
        if status_label:
            user32.SetWindowTextW(status_label, f"sel={state[0]},{state[1]} len={state[2]}")
        if record:
            emit(
                {
                    "type": "edit_state",
                    "hwnd": int(multiline),
                    "control_id": 104,
                    "sel_start": state[0],
                    "sel_end": state[1],
                    "len": state[2],
                }
            )

    def make_subclass_proc():
        def subclass_proc(hwnd, msg, wparam, lparam, _uid, _refdata):
            try:
                if msg in MOUSE_MESSAGES:
                    nonlocal dbl_count
                    msg_id = int(msg)
                    wparam_i = int(wparam)
                    lparam_i = int(lparam)
                    event = {
                        "type": "mouse",
                        "msg": MOUSE_MESSAGES[msg_id],
                        "msg_id": msg_id,
                        "wparam": wparam_i,
                        "lparam": lparam_i,
                        "x": _signed_word(lparam_i & 0xFFFF),
                        "y": _signed_word((lparam_i >> 16) & 0xFFFF),
                        "ts": time.time(),
                        "hwnd": int(hwnd),
                    }
                    control_id = control_id_of(int(hwnd))
                    if control_id is not None:
                        event["control_id"] = control_id
                    if msg_id == WM_LBUTTONDBLCLK:
                        dbl_count += 1
                        event["dbl_count"] = dbl_count
                        dbl_label = handles.get("dbl_label")
                        if dbl_label:
                            user32.SetWindowTextW(dbl_label, f"dbl={dbl_count}")
                    emit(event)
                elif msg in KEY_MESSAGES:
                    msg_id = int(msg)
                    lparam_i = int(lparam)
                    wparam_i = int(wparam)
                    keyboard_state = (ctypes.c_byte * 256)()
                    try:
                        got_state = bool(user32.GetKeyboardState(ctypes.byref(keyboard_state)))
                    except Exception:
                        got_state = False
                    event = {
                        "type": "key",
                        "msg": KEY_MESSAGES[msg_id],
                        "msg_id": msg_id,
                        "vk": wparam_i,
                        "lparam": lparam_i,
                        "scan": (lparam_i >> 16) & 0xFF,
                        "extended": bool((lparam_i >> 24) & 1),
                        "repeat": lparam_i & 0xFFFF,
                        "is_up": msg_id in KEY_UP_MESSAGES,
                        "modifiers": {
                            "control": bool(user32.GetKeyState(VK_CONTROL) & 0x8000),
                            "shift": bool(user32.GetKeyState(VK_SHIFT) & 0x8000),
                            "alt": bool(user32.GetKeyState(VK_MENU) & 0x8000),
                        },
                        "async_modifiers": {
                            "control": bool(user32.GetAsyncKeyState(VK_CONTROL) & 0x8000),
                            "shift": bool(user32.GetAsyncKeyState(VK_SHIFT) & 0x8000),
                            "alt": bool(user32.GetAsyncKeyState(VK_MENU) & 0x8000),
                        },
                        "keyboard_state": {
                            "available": got_state,
                            "control": bool(int(keyboard_state[VK_CONTROL]) & 0x80),
                            "shift": bool(int(keyboard_state[VK_SHIFT]) & 0x80),
                            "alt": bool(int(keyboard_state[VK_MENU]) & 0x80),
                        },
                        "foreground_hwnd": int(user32.GetForegroundWindow() or 0),
                        "active_hwnd": int(user32.GetActiveWindow() or 0),
                        "focus_hwnd": int(user32.GetFocus() or 0),
                        "ts": time.time(),
                        "hwnd": int(hwnd),
                    }
                    control_id = control_id_of(int(hwnd))
                    if control_id is not None:
                        event["control_id"] = control_id
                    emit(event)
            except Exception:
                pass
            return comctl32.DefSubclassProc(hwnd, msg, wparam, lparam)

        return SUBCLASSPROC(subclass_proc)

    subclass_proc = make_subclass_proc()
    subclass_callbacks.append(subclass_proc)

    def subclass(hwnd_value: int, uid: int) -> None:
        comctl32.SetWindowSubclass(hwnd_value, subclass_proc, uid, 0)

    def wndproc(hwnd, msg, wparam, lparam):
        if msg == WM_CREATE:
            return 0
        if msg == WM_TIMER:
            if int(wparam) == EDIT_STATE_TIMER_ID:
                try:
                    update_edit_state(record=True)
                except Exception:
                    pass
                return 0
        if msg == WM_COMMAND:
            control_id = int(wparam) & 0xFFFF
            notification = (int(wparam) >> 16) & 0xFFFF
            if notification == BN_CLICKED and control_id == 102:
                emit({"type": "command", "control_id": control_id, "notification": notification, "ts": time.time()})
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
                        subclass(int(popup), 900 + len(handles))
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
    handles["top"] = int(hwnd)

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
    handles["dbl_label"] = child("STATIC", "dbl=0", 0, 400, 100, 200, 20, 106)
    handles["edit_state"] = child("STATIC", "sel=0,0 len=0", 0, 400, 125, 200, 20, 107)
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

    for index, key in enumerate(("label", "edit", "button", "listbox", "multiline", "dbl_label", "edit_state", "overlay")):
        child_hwnd = handles.get(key)
        if child_hwnd:
            subclass(child_hwnd, 100 + index)
    subclass(int(hwnd), 1)

    edit_state_prev[0] = [0, 0, 0]
    user32.SetTimer(hwnd, EDIT_STATE_TIMER_ID, EDIT_STATE_TIMER_MS, None)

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
    if events_handle is not None:
        try:
            events_handle.close()
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
