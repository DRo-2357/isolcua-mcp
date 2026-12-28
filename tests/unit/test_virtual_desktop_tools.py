"""Tool-layer routing tests for VirtualDesktop and target='vdd' (fake managers)."""

from __future__ import annotations

import asyncio
import base64

import pytest
from fastmcp import Client

from windows_mcp_isolated.server import build_server


class _FakeVdd:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def resolve_session_id(self, session_id):
        self.calls.append(("resolve_session_id", session_id))
        return session_id or "vdd1"

    def request_virtual_desktop(self, **kwargs):
        self.calls.append(("request", kwargs))
        return {"status": "pending_user_approval", "request": {"id": 1, **kwargs}}

    def attach_window(self, window_id=None, **kwargs):
        self.calls.append(("attach", window_id, kwargs))
        return {"status": "approved", "attached": True, "session_id": "vdd1", "window_id": window_id, "windows": []}

    def window_action(self, session_id, action, window_id):
        self.calls.append(("window_action", session_id, action, window_id))
        return {"ok": True, "action": action, "window_id": window_id}

    def detach_window(self, window_id=None, session_id=None, **kwargs):
        self.calls.append(("detach", window_id, session_id, kwargs))
        return {"status": "detached", "windows": []}

    def release_session(self, session_id=None):
        self.calls.append(("release", session_id))
        return {"status": "released", "session_id": session_id or "vdd1"}

    def status_snapshot(self):
        return {"mode": "virtual-desktop", "sessions": [], "pending_request": None, "approval": None}

    def resolve_label(self, sid, label):
        self.calls.append(("resolve_label", sid, label))
        return {"x": 11, "y": 22, "session_id": sid}

    def screenshot(self, sid):
        self.calls.append(("screenshot", sid))
        return {"meta": {}, "data": b"\x89PNG\r\n\x1a\nfake", "text": f"vdd screenshot {sid}"}

    def snapshot(self, sid, *, use_annotation=True):
        self.calls.append(("snapshot", sid, use_annotation))
        return {"meta": {}, "data": b"\x89PNG\r\n\x1a\nfake", "text": f"vdd snapshot {sid}", "labels": {}}

    def click(self, sid, x, y, *, button="left", clicks=1, hold_ms=0):
        self.calls.append(("click", sid, x, y, button, clicks, hold_ms))
        return {"ok": True, "method": "win32_post_message", "verified": "unverified", "session_id": sid, "screen_point": [x, y], "button": button, "clicks": clicks, "hold_ms": hold_ms}

    def drag(self, sid, from_xy, to_xy, *, button="left", steps=0, duration_ms=None, hold_ms=0):
        self.calls.append(("drag", sid, from_xy, to_xy, button, steps, duration_ms, hold_ms))
        return {"ok": True, "method": "win32_post_message", "verified": "unverified", "session_id": sid, "from": list(from_xy or [0, 0]), "to": list(to_xy), "button": button, "steps": steps or 4, "limitations": ["posted"], "note": "drag note"}

    def describe_click_result(self, result):
        return f"vdd click {result['session_id']} {result['screen_point']}"

    def type_text(self, sid, x, y, text, **kwargs):
        self.calls.append(("type", sid, x, y, text, kwargs))
        return {"ok": True, "verified": "readback", "method": "wm_settext"}

    def scroll(self, sid, x, y, **kwargs):
        self.calls.append(("scroll", sid, x, y, kwargs))
        return {"ok": True}

    def key(self, sid, shortcut, **kwargs):
        self.calls.append(("key", sid, shortcut, kwargs))
        return {
            "ok": True,
            "method": kwargs.get("method", "auto") if kwargs.get("method") in {"posted", "thread_state"} else "posted",
            "input_model": "posted+thread_key_state" if kwargs.get("method") == "thread_state" else "posted",
            "keyboard_state_applied": kwargs.get("method") == "thread_state",
            "note": "key note",
            "limitations": ["posted key messages"],
            "pressed_keys": [],
        }

    def launch(self, **kwargs):
        self.calls.append(("launch", kwargs))
        return {"ok": True, "status": "launched", "windows": [{"hwnd": 1}], "flash_observed": False}

    def clipboard_get(self, sid):
        self.calls.append(("clipboard_get", sid))
        return {"ok": True, "text": "hello-private"}

    def clipboard_set(self, sid, text):
        self.calls.append(("clipboard_set", sid, text))
        return {"ok": True, "preview": text[:100], "length": len(text)}

    def clipboard_paste(self, sid, x=None, y=None, **kwargs):
        self.calls.append(("clipboard_paste", sid, x, y, kwargs))
        return {"ok": True, "method": "em_replacesel", "verified": "readback", "pasted_chars": 5, "note": "private note"}

    def paste_with_system_clipboard(self, sid, x=None, y=None, **kwargs):
        self.calls.append(("clipboard_paste_system", sid, x, y, kwargs))
        return {"ok": True, "restored": True, "method": "wm_paste", "verified": "readback", "pasted_chars": 5, "clipboard_mode": "system_temporary", "note": "system note"}


def test_virtual_desktop_and_vdd_target_tools_routing(monkeypatch: pytest.MonkeyPatch) -> None:
    from windows_mcp_isolated.tools import clipboard as clipboard_tools
    from windows_mcp_isolated.tools import input as input_tools
    from windows_mcp_isolated.tools import snapshot as snapshot_tools
    from windows_mcp_isolated.tools import virtual_desktop as vdd_tools

    fake = _FakeVdd()

    class _FakeSession:
        virtual_desktop = fake
        shared = None

        def notify_state(self):
            pass

        def record_action(self, *args, **kwargs):
            pass

        def ensure_started(self):
            raise AssertionError("vdd targets must not start the hidden desktop")

        def request(self, *args, **kwargs):
            raise AssertionError("vdd targets must not call the hidden worker")

        def capture_frame(self, *args, **kwargs):
            raise AssertionError("vdd targets must not capture the hidden desktop")

        def snapshot_cache(self):
            return None

    session = _FakeSession()
    for module in (vdd_tools, snapshot_tools, input_tools, clipboard_tools):
        monkeypatch.setattr(module, "get_session", lambda: session)

    async def scenario() -> None:
        async with Client(build_server()) as client:
            res = await client.call_tool("VirtualDesktop", {"action": "request", "scope": "interact", "reason": "r", "window_id": "win-1"})
            data = res.structured_content or {}
            assert data["status"] == "pending_user_approval"
            assert fake.calls[-1] == ("request", {"scope": "interact", "reason": "r", "window_id": "win-1"})
            attach_res = await client.call_tool("VirtualDesktop", {"action": "attach_window", "window_id": "win-2", "scope": "interact"})
            assert (attach_res.structured_content or {}).get("attached") is True
            assert fake.calls[-1][0] == "attach"
            await client.call_tool("VirtualDesktop", {"action": "minimize_window", "window_id": "win-2"})
            assert fake.calls[-1] == ("window_action", None, "minimize_window", "win-2")
            await client.call_tool("VirtualDesktop", {"action": "maximize_window", "window_id": "win-2", "session_id": "vdd2"})
            assert fake.calls[-1] == ("window_action", "vdd2", "maximize_window", "win-2")
            await client.call_tool("VirtualDesktop", {"action": "restore_window", "window_id": "win-2"})
            assert fake.calls[-1] == ("window_action", None, "restore_window", "win-2")
            await client.call_tool("VirtualDesktop", {"action": "close_window", "window_id": "win-2"})
            assert fake.calls[-1] == ("window_action", None, "close_window", "win-2")
            await client.call_tool("VirtualDesktop", {"action": "detach_window", "window_id": "win-2"})
            assert fake.calls[-1][0] == "detach"
            await client.call_tool("VirtualDesktop", {"action": "status"})
            await client.call_tool("VirtualDesktop", {"action": "release"})
            assert fake.calls[-1] == ("release", None)

            await client.call_tool("Screenshot", {"target": "vdd"})
            assert fake.calls[-1] == ("screenshot", "vdd1")
            await client.call_tool("Snapshot", {"target": "vdd:vdd2"})
            assert ("snapshot", "vdd2", True) in fake.calls
            await client.call_tool("Click", {"target": "vdd", "loc": [10, 20], "button": "left", "clicks": 1})
            assert ("click", "vdd1", 10, 20, "left", 1, 0) in fake.calls
            await client.call_tool("Click", {"target": "vdd", "loc": [10, 20], "button": "right", "clicks": 2, "hold_ms": 400})
            assert ("click", "vdd1", 10, 20, "right", 2, 400) in fake.calls
            await client.call_tool("Click", {"target": "vdd", "label": 7})
            assert ("resolve_label", "vdd1", 7) in fake.calls
            assert ("click", "vdd1", 11, 22, "left", 1, 0) in fake.calls
            await client.call_tool("Type", {"target": "vdd", "loc": [10, 20], "text": "hi"})
            assert any(c[0] == "type" and c[4] == "hi" for c in fake.calls)
            await client.call_tool("Type", {"target": "vdd", "label": 3, "text": "abcd", "mode": "char", "interval_ms": 5, "clear": True})
            type_call = [c for c in fake.calls if c[0] == "type"][-1]
            assert type_call[4] == "abcd" and type_call[5]["mode"] == "char" and type_call[5]["interval_ms"] == 5 and type_call[5]["clear"] is True
            await client.call_tool("Scroll", {"target": "vdd", "loc": [10, 20], "direction": "down"})
            assert any(c[0] == "scroll" for c in fake.calls)
            await client.call_tool("Move", {"target": "vdd", "loc": [33, 44]})
            assert ("click", "vdd1", 33, 44, "left", 0, 0) in fake.calls
            await client.call_tool("Move", {"target": "vdd", "loc": [60, 44], "from_loc": [33, 44], "drag": True, "button": "middle", "steps": 6, "hold_ms": 50})
            assert ("drag", "vdd1", (33, 44), (60, 44), "middle", 6, None, 50) in fake.calls
            await client.call_tool("Shortcut", {"shortcut": "ctrl+shift+s", "target": "vdd", "action": "down", "repeat": 2, "hold_ms": 0, "loc": [10, 20]})
            key_call = [c for c in fake.calls if c[0] == "key"][-1]
            assert key_call[1] == "vdd1" and key_call[2] == "ctrl+shift+s"
            assert key_call[3] == {"action": "down", "repeat": 2, "hold_ms": 0, "x": 10, "y": 20, "window_id": None, "method": "auto"}
            await client.call_tool("Shortcut", {"shortcut": "ctrl+f", "target": "vdd", "window_id": "win-2", "method": "thread_state"})
            key_call = [c for c in fake.calls if c[0] == "key"][-1]
            assert key_call[3] == {"action": "press", "repeat": 1, "hold_ms": 0, "x": None, "y": None, "window_id": "win-2", "method": "thread_state"}
            posted_res = await client.call_tool("Shortcut", {"shortcut": "ctrl+f", "target": "vdd", "method": "posted"})
            assert "method=posted" in str(posted_res.content)
            hint_res = await client.call_tool("Shortcut", {"shortcut": "ctrl+f", "target": "vdd", "method": "thread_state"})
            assert "posted+thread_key_state" in str(hint_res.content) and "keyboard_state_applied=True" in str(hint_res.content)
            await client.call_tool("Clipboard", {"target": "vdd", "mode": "set", "text": "multi\nline"})
            assert ("clipboard_set", "vdd1", "multi\nline") in fake.calls
            await client.call_tool("Clipboard", {"target": "vdd", "mode": "get"})
            assert ("clipboard_get", "vdd1") in fake.calls
            await client.call_tool("Clipboard", {"target": "vdd", "mode": "paste", "loc": [10, 20], "clear": True})
            assert ("clipboard_paste", "vdd1", 10, 20, {"clear": True, "caret_position": "idle"}) in fake.calls
            await client.call_tool("Clipboard", {"target": "vdd", "mode": "paste", "label": 5, "use_system_clipboard": True})
            assert ("clipboard_paste_system", "vdd1", 11, 22, {"clear": False, "caret_position": "idle"}) in fake.calls
            launch_res = await client.call_tool("VirtualDesktop", {"action": "launch", "executable": "C:\\Tools\\notepad.exe", "args": ["--demo"], "wait_timeout": 4.5})
            assert (launch_res.structured_content or {}).get("status") == "launched"
            assert ("launch", {"executable": "C:\\Tools\\notepad.exe", "name": None, "args": ["--demo"], "cwd": None, "folder_path": None, "wait_timeout": 4.5, "session_id": None}) in fake.calls
            await client.call_tool("VirtualDesktop", {"action": "launch", "folder_path": "C:\\Temp", "session_id": "vdd2"})
            assert ("launch", {"executable": None, "name": None, "args": None, "cwd": None, "folder_path": "C:\\Temp", "wait_timeout": 10.0, "session_id": "vdd2"}) in fake.calls

            # Batch window_ids routing (request / attach_window / detach_window), list or JSON string.
            batch_req = await client.call_tool(
                "VirtualDesktop",
                {"action": "request", "scope": "interact", "window_ids": ["win-1", "win-2"]},
            )
            assert (batch_req.structured_content or {}).get("status") == "pending_user_approval"
            assert fake.calls[-1] == ("request", {"scope": "interact", "reason": "", "window_id": None, "window_ids": ["win-1", "win-2"]})
            await client.call_tool(
                "VirtualDesktop",
                {"action": "attach_window", "window_ids": ["win-2", "win-3"], "scope": "interact"},
            )
            assert fake.calls[-1] == ("attach", None, {"window_ids": ["win-2", "win-3"], "scope": "interact", "reason": ""})
            await client.call_tool(
                "VirtualDesktop",
                {"action": "attach_window", "window_ids": "[\"win-2\"]"},
            )
            assert fake.calls[-1] == ("attach", None, {"window_ids": "[\"win-2\"]", "scope": "observe", "reason": ""})
            await client.call_tool(
                "VirtualDesktop",
                {"action": "detach_window", "window_ids": ["win-2", "win-3"], "session_id": "vdd1"},
            )
            assert fake.calls[-1] == ("detach", None, "vdd1", {"window_ids": ["win-2", "win-3"], "source": "ai"})
            await client.call_tool("VirtualDesktop", {"action": "detach_window", "window_id": "win-2"})
            assert fake.calls[-1] == ("detach", "win-2", None, {})

    asyncio.run(scenario())
