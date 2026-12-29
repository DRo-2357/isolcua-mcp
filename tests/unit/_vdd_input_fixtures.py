"""Shared fake Win32 backend + manager fixture for VDD input unit tests."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_virtual_desktop_manager import _Rect, _approve_and_wait, _setup_manager  # noqa: E402

from windows_mcp_isolated.controller import virtual_desktop_manager as vdm  # noqa: E402


class FakeInput:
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
    WM_GETTEXT = 0x000D
    WM_GETTEXTLENGTH = 0x000E
    WM_SETTEXT = 0x000C
    EM_GETSEL = 0x00B0
    EM_SETSEL = 0x00B1
    EM_REPLACESEL = 0x00C2
    WM_PASTE = 0x0302
    MK_LBUTTON = 0x0001

    def __init__(self) -> None:
        self.posts: list[tuple[int, int, int, int]] = []
        self.send_calls: list[tuple[int, int, int]] = []
        self.sent_strings: list[str] = []
        self.noset_calls: list[int] = []
        self.top_windows: list[int] = [555]
        self.children: dict[int, list[int]] = {555: [604, 600, 601, 602, 603]}
        self.windows: dict[int, dict] = {
            555: {"pid": 4242, "class": "Chrome_WidgetWin_1", "title": "App", "parent": 0, "rect": _Rect(1920, 0, 3840, 1080), "exstyle": 0, "visible": True},
            600: {"pid": 4242, "class": "Edit", "title": "", "parent": 555, "rect": _Rect(2000, 100, 2400, 140), "exstyle": 0, "visible": True, "content": "hello", "sel": (5, 5)},
            601: {"pid": 4242, "class": "RichEditD2DPT", "title": "", "parent": 555, "rect": _Rect(2000, 200, 2400, 300), "exstyle": 0, "visible": True, "content": "", "sel": (0, 0)},
            602: {"pid": 4242, "class": "CustomCanvas", "title": "", "parent": 555, "rect": _Rect(2000, 400, 2400, 500), "exstyle": 0, "visible": True},
            603: {"pid": 4242, "class": "Button", "title": "Go", "parent": 555, "rect": _Rect(2000, 600, 2100, 650), "exstyle": 0, "visible": True},
            604: {"pid": 4242, "class": "Intermediate D3D Window", "title": "", "parent": 555, "rect": _Rect(2000, 100, 2400, 140), "exstyle": 0x20, "visible": True},
        }
        self.roots: dict[int, int] = {555: 555, 600: 600, 601: 601, 602: 602, 603: 603, 604: 604}
        self.fail_replace = False
        self.system_paste_text = ""
        self.closed_windows: set[int] = set()
        self.mid_drag_hook = None
        self.move_count = 0
        # Thread-state keyboard engine state.
        self.foreground = 0
        self.last_input_age = 10_000_000
        self.current_thread_id = 1
        self.thread_ids: dict[int, int] = {hwnd: 7000 for hwnd in self.windows}
        self.thread_ids[556] = 7001
        self.keyboard_state = bytes(256)
        self.focus_state: dict[int, dict[str, int]] = {}
        self.attach_calls: list[tuple[bool, int, int]] = []
        self.set_keyboard_calls: list[bytes] = []
        self.set_focus_calls: list[int] = []
        self.set_active_calls: list[int] = []
        self.sent_key_messages: list[tuple[int, int, int, int, bytes]] = []
        self.key_send_count = 0
        self.fail_attach = False
        self.fail_set_state = False
        self.fail_key_send_after: int | None = None
        self.thread_state_ctrl_a_selects = True
        self.fail_clear_focus = False
        self.fail_set_focus = False

    def install(self, monkeypatch) -> None:
        api = vdm.api
        for name in dir(self):
            if name in {"install"} or name.startswith("_"):
                continue
            value = getattr(self, name)
            if not callable(value):
                continue
            if name in {
                "WM_MOUSEMOVE",
                "WM_LBUTTONDOWN",
                "WM_LBUTTONUP",
                "WM_LBUTTONDBLCLK",
                "WM_RBUTTONDOWN",
                "WM_RBUTTONUP",
                "WM_RBUTTONDBLCLK",
                "WM_MBUTTONDOWN",
                "WM_MBUTTONUP",
                "WM_MBUTTONDBLCLK",
                "WM_KEYDOWN",
                "WM_KEYUP",
                "WM_CHAR",
                "WM_GETTEXT",
                "WM_GETTEXTLENGTH",
                "WM_SETTEXT",
                "EM_GETSEL",
                "EM_SETSEL",
                "EM_REPLACESEL",
                "WM_PASTE",
                "MK_LBUTTON",
            }:
                continue
            monkeypatch.setattr(api, name, value)
        monkeypatch.setattr(api, "WM_GETTEXT", self.WM_GETTEXT)
        monkeypatch.setattr(api, "WM_GETTEXTLENGTH", self.WM_GETTEXTLENGTH)
        monkeypatch.setattr(api, "WM_SETTEXT", self.WM_SETTEXT)
        monkeypatch.setattr(api, "EM_GETSEL", self.EM_GETSEL)
        monkeypatch.setattr(api, "EM_SETSEL", self.EM_SETSEL)
        monkeypatch.setattr(api, "EM_REPLACESEL", self.EM_REPLACESEL)
        monkeypatch.setattr(api, "WM_PASTE", self.WM_PASTE)
        monkeypatch.setattr(api, "WM_CHAR", self.WM_CHAR)
        monkeypatch.setattr(api, "WM_KEYDOWN", self.WM_KEYDOWN)
        monkeypatch.setattr(api, "WM_KEYUP", self.WM_KEYUP)
        monkeypatch.setattr(api, "set_control_text", self.set_control_text)
        monkeypatch.setattr(api, "get_edit_selection", self.get_edit_selection)
        monkeypatch.setattr(api, "send_message_string", self.send_message_string)
        monkeypatch.setattr(api, "send_message_timeout", self.send_message_timeout)
        monkeypatch.setattr(api, "map_virtual_key", self.map_virtual_key)
        monkeypatch.setattr(api, "post_message", self.post_message)
        monkeypatch.setattr(api, "enum_windows", self.enum_windows)
        monkeypatch.setattr(api, "is_window", self.is_window)
        monkeypatch.setattr(api, "is_window_visible", self.is_window_visible)
        monkeypatch.setattr(api, "is_window_cloaked", self.is_window_cloaked)
        monkeypatch.setattr(api, "is_iconic", self.is_iconic)
        monkeypatch.setattr(api, "get_window_pid", self.get_window_pid)
        monkeypatch.setattr(api, "get_class_name", self.get_class_name)
        monkeypatch.setattr(api, "get_window_text", self.get_window_text)
        monkeypatch.setattr(api, "get_window_rect", self.get_window_rect)
        monkeypatch.setattr(api, "get_window_style", self.get_window_style)
        monkeypatch.setattr(api, "get_ancestor", self.get_ancestor)
        monkeypatch.setattr(api, "get_window_owner", self.get_window_owner)
        monkeypatch.setattr(api, "get_parent", self.get_parent)
        monkeypatch.setattr(api, "enum_child_windows", self.enum_child_windows)
        monkeypatch.setattr(api, "is_window_enabled", self.is_window_enabled)
        monkeypatch.setattr(api, "get_client_rect", self.get_client_rect)
        monkeypatch.setattr(api, "client_to_screen", self.client_to_screen)
        monkeypatch.setattr(api, "screen_to_client", self.screen_to_client)
        monkeypatch.setattr(api, "send_message_timeout", self.send_message_timeout)
        monkeypatch.setattr(api, "send_message_string", self.send_message_string)

    # --- window queries -------------------------------------------------
    def enum_windows(self):
        return list(self.top_windows)

    def is_window(self, hwnd):
        return int(hwnd) not in self.closed_windows and int(hwnd) in self.windows

    def is_window_visible(self, hwnd):
        return bool(self.windows[int(hwnd)].get("visible", True))

    def is_window_cloaked(self, hwnd):
        return False

    def is_iconic(self, hwnd):
        return False

    def is_window_enabled(self, hwnd):
        return True

    def get_window_pid(self, hwnd):
        return int(self.windows[int(hwnd)]["pid"])

    def get_class_name(self, hwnd):
        return str(self.windows[int(hwnd)]["class"])

    def get_window_text(self, hwnd):
        return str(self.windows[int(hwnd)].get("title", ""))

    def get_window_rect(self, hwnd):
        return self.windows[int(hwnd)]["rect"]

    def get_window_style(self, hwnd):
        return int(self.windows[int(hwnd)].get("exstyle", 0))

    def get_window_owner(self, hwnd):
        return 0

    def get_parent(self, hwnd):
        return int(self.windows[int(hwnd)].get("parent", 0))

    def enum_child_windows(self, hwnd):
        return list(self.children.get(int(hwnd), []))

    def get_ancestor(self, hwnd, flags=0):
        return int(self.roots.get(int(hwnd), int(hwnd)))

    def get_client_rect(self, hwnd):
        rect = self.windows[int(hwnd)]["rect"]
        return _Rect(0, 0, rect.width(), rect.height())

    def client_to_screen(self, hwnd, x, y):
        rect = self.windows[int(hwnd)]["rect"]
        return (rect.left + int(x), rect.top + int(y))

    def screen_to_client(self, hwnd, x, y):
        rect = self.windows[int(hwnd)]["rect"]
        return (int(x) - rect.left, int(y) - rect.top)

    # --- thread keyboard state / focus model ---------------------------
    def get_current_thread_id(self):
        return int(self.current_thread_id)

    def get_window_thread_id(self, hwnd):
        return int(self.thread_ids.get(int(hwnd), 7000))

    def attach_thread_input(self, attach, id_attach, id_attach_to):
        attach_b = bool(attach)
        self.attach_calls.append((attach_b, int(id_attach), int(id_attach_to)))
        if attach_b and self.fail_attach:
            return False
        return True

    def get_keyboard_state(self):
        return bytes(self.keyboard_state)

    def set_keyboard_state(self, state):
        raw = bytes(state)
        self.set_keyboard_calls.append(raw)
        if self.fail_set_state:
            return False
        self.keyboard_state = raw
        return True

    def get_thread_gui_info(self, thread_id):
        state = self.focus_state.get(int(thread_id), {"active_hwnd": 0, "focus_hwnd": 0})
        return {
            "ok": True,
            "flags": 0,
            "active_hwnd": int(state.get("active_hwnd", 0)),
            "focus_hwnd": int(state.get("focus_hwnd", 0)),
        }

    def set_focus(self, hwnd):
        target = int(hwnd)
        self.set_focus_calls.append(target)
        if target == 0:
            if self.fail_clear_focus:
                return False
            for state in self.focus_state.values():
                state["focus_hwnd"] = 0
            return True
        if self.fail_set_focus:
            return False
        tid = self.get_window_thread_id(target)
        state = self.focus_state.setdefault(tid, {"active_hwnd": 0, "focus_hwnd": 0})
        state["focus_hwnd"] = target
        state["active_hwnd"] = target
        return True

    def set_active_window(self, hwnd):
        target = int(hwnd)
        self.set_active_calls.append(target)
        if target == 0:
            for state in self.focus_state.values():
                state["active_hwnd"] = 0
            return True
        tid = self.get_window_thread_id(target)
        state = self.focus_state.setdefault(tid, {"active_hwnd": 0, "focus_hwnd": 0})
        state["active_hwnd"] = target
        return True

    def get_foreground_window(self):
        return int(self.foreground)

    def get_last_input_age_ms(self):
        return int(self.last_input_age)

    # --- messages / edit model -----------------------------------------
    def map_virtual_key(self, vk, map_type=0):
        table = {0x41: 0x1E, 0x53: 0x1F, 0x43: 0x2E, 0x56: 0x2F, 0x0D: 0x1C, 0x1B: 0x01, 0x25: 0x4B, 0x26: 0x48, 0x27: 0x4D, 0x28: 0x50, 0x70 + 4: 0x3F, 0x10: 0x2A, 0x11: 0x1D, 0x12: 0x38}
        return table.get(int(vk), int(vk) & 0x7F)

    def _win(self, hwnd):
        return self.windows[int(hwnd)]

    def _has_text(self, hwnd):
        return "content" in self.windows.get(int(hwnd), {})

    @staticmethod
    def _u16len(value: str) -> int:
        return len(str(value).encode("utf-16-le", errors="surrogatepass")) // 2

    def _insert_display(self, hwnd, text: str) -> None:
        win = self._win(hwnd)
        display = str(text).replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r\n")
        content = win.get("content", "")
        default = self._u16len(content)
        s, e = win.get("sel", (default, default))
        win["content"] = content[:s] + display + content[e:]
        new_pos = s + self._u16len(display)
        win["sel"] = (new_pos, new_pos)

    def post_message(self, hwnd, msg, wparam=0, lparam=0):
        self.posts.append((int(hwnd), int(msg), int(wparam), int(lparam)))
        if msg == self.WM_MOUSEMOVE:
            self.move_count += 1
            if callable(self.mid_drag_hook):
                self.mid_drag_hook(self.move_count)
        if msg == self.WM_CHAR and self._has_text(hwnd):
            unit = int(wparam) & 0xFFFF
            if unit == 0x0D:
                self._insert_display(hwnd, "\n")
            elif unit >= 0x20:
                try:
                    ch = bytes([unit & 0xFF, unit >> 8]).decode("utf-16-le", errors="surrogatepass")
                except Exception:
                    ch = ""
                if ch:
                    self._insert_display(hwnd, ch)
        if msg == self.WM_KEYDOWN and self._has_text(hwnd) and int(wparam) == 0x0D:
            self._insert_display(hwnd, "\n")
        return True

    def send_message_string(self, hwnd, msg, wparam, text, timeout_ms=1000):
        self.send_calls.append((int(hwnd), int(msg), int(wparam)))
        self.sent_strings.append(str(text))
        if msg == self.EM_REPLACESEL and self._has_text(hwnd):
            if not self.fail_replace:
                self._insert_display(hwnd, str(text))
            return 1
        return None

    def send_message_timeout(self, hwnd, msg, wparam=0, lparam=0, timeout_ms=1000):
        self.send_calls.append((int(hwnd), int(msg), int(wparam)))
        if msg in (self.WM_KEYDOWN, self.WM_KEYUP):
            self.sent_key_messages.append((int(hwnd), int(msg), int(wparam), int(lparam), bytes(self.keyboard_state)))
            self.key_send_count += 1
            if self.fail_key_send_after is not None and self.key_send_count > self.fail_key_send_after:
                return None
            win = self.windows.get(int(hwnd))
            if (
                msg == self.WM_KEYDOWN
                and int(wparam) == ord("A")
                and (self.keyboard_state[0x11] & 0x80)
                and self.thread_state_ctrl_a_selects
                and win is not None
                and "content" in win
            ):
                win["sel"] = (0, self._u16len(win.get("content", "")))
            return 0
        win = self.windows.get(int(hwnd))
        if msg == self.EM_SETSEL and win is not None:
            content = win.get("content", "")
            start = int(wparam)
            end = int(lparam)
            if end == -1:
                end = self._u16len(content)
            win["sel"] = (start, end)
            return 0
        if msg == self.EM_GETSEL and win is not None:
            return 0
        if msg == self.WM_GETTEXTLENGTH and win is not None:
            return self._u16len(win.get("content", ""))
        if msg == self.WM_GETTEXT and win is not None:
            return len(win.get("content", ""))
        if msg == self.WM_PASTE and win is not None:
            if self.system_paste_text is None:
                return None
            if self._has_text(hwnd):
                self._insert_display(hwnd, self.system_paste_text)
            return 1
        if msg == 0x0302:  # WM_PASTE caught when API WM_PASTE attr not patched
            if self.system_paste_text is None:
                return None
            if self._has_text(hwnd):
                self._insert_display(hwnd, self.system_paste_text)
            return 1
        return 0

    def get_edit_selection(self, hwnd, timeout_ms=800):
        win = self.windows.get(int(hwnd))
        if win is None or "sel" not in win:
            return None
        return (int(win["sel"][0]), int(win["sel"][1]))

    def get_control_text(self, hwnd, timeout_ms=800):
        win = self.windows.get(int(hwnd))
        if win is None or "content" not in win:
            return None
        return str(win["content"])

    def set_control_text(self, hwnd, text, timeout_ms=1000):
        self.noset_calls.append(int(hwnd))
        raise AssertionError("WM_SETTEXT must never be used for VDD direct typing")


def make_world(tmp_path, monkeypatch):
    manager, moved, restored_calls, display = _setup_manager(tmp_path, monkeypatch)
    requested = manager.request_virtual_desktop(scope="interact", window_id="win-22b")
    approved = _approve_and_wait(manager, requested["request"]["id"])
    sid = approved["session"]["session_id"]
    fake = FakeInput()
    fake.install(monkeypatch)
    # `_setup_manager` patched some API names after the module object; re-apply our overrides.
    for name in ("post_message", "enum_windows", "is_window", "is_window_visible", "is_window_cloaked", "is_iconic", "get_window_pid", "get_class_name", "get_window_text", "get_window_rect", "get_window_style", "get_ancestor", "get_window_owner", "get_parent", "enum_child_windows", "get_client_rect", "client_to_screen", "screen_to_client"):
        monkeypatch.setattr(vdm.api, name, getattr(fake, name))
    return manager, sid, fake
