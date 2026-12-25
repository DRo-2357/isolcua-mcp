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

    def attach_window(self, window_id, **kwargs):
        self.calls.append(("attach", window_id, kwargs))
        return {"status": "approved", "attached": True, "session_id": "vdd1", "window_id": window_id}

    def window_action(self, session_id, action, window_id):
        self.calls.append(("window_action", session_id, action, window_id))
        return {"ok": True, "action": action, "window_id": window_id}

    def detach_window(self, window_id, session_id=None):
        self.calls.append(("detach", window_id, session_id))
        return {"status": "detached"}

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

    def click(self, sid, x, y, *, button="left", clicks=1):
        self.calls.append(("click", sid, x, y, button, clicks))
        return {"ok": True, "method": "win32_post_message", "verified": "unverified", "session_id": sid, "screen_point": [x, y]}

    def describe_click_result(self, result):
        return f"vdd click {result['session_id']} {result['screen_point']}"

    def type_text(self, sid, x, y, text, **kwargs):
        self.calls.append(("type", sid, x, y, text, kwargs))
        return {"ok": True, "verified": "readback", "method": "wm_settext"}

    def scroll(self, sid, x, y, **kwargs):
        self.calls.append(("scroll", sid, x, y, kwargs))
        return {"ok": True}


def test_virtual_desktop_and_vdd_target_tools_routing(monkeypatch: pytest.MonkeyPatch) -> None:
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
    for module in (vdd_tools, snapshot_tools, input_tools):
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
            assert ("click", "vdd1", 10, 20, "left", 1) in fake.calls
            await client.call_tool("Click", {"target": "vdd", "label": 7})
            assert ("resolve_label", "vdd1", 7) in fake.calls
            assert ("click", "vdd1", 11, 22, "left", 1) in fake.calls
            await client.call_tool("Type", {"target": "vdd", "loc": [10, 20], "text": "hi"})
            assert any(c[0] == "type" and c[4] == "hi" for c in fake.calls)
            await client.call_tool("Scroll", {"target": "vdd", "loc": [10, 20], "direction": "down"})
            assert any(c[0] == "scroll" for c in fake.calls)
            await client.call_tool("Move", {"target": "vdd", "loc": [33, 44]})
            assert ("click", "vdd1", 33, 44, "left", 0) in fake.calls

    asyncio.run(scenario())
