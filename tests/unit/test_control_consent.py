"""Unit tests for the Windows-MCP-style consent control model.

User owns control by default; AI requests it; approval is immediate or automatic when the
consent countdown ends (unless denied or the user is active on the desktop). Once granted,
AI control is indefinite until the user takes it back.
"""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from windows_mcp_isolated.config import Settings
from windows_mcp_isolated.controller.session import IsolationSession
from windows_mcp_isolated.errors import (
    CONTROL_PENDING,
    CONTROL_REQUEST_NOT_FOUND,
    CONTROL_REQUIRED,
    WMISError,
)
from windows_mcp_isolated.models import SessionState


def _running_session(**overrides: object) -> IsolationSession:
    settings = Settings(preview=False, **overrides)
    session = IsolationSession(settings)
    session.gate.set(SessionState.RUNNING)
    return session


def test_initial_control_belongs_to_user_and_request_waits_for_approval() -> None:
    session = _running_session(control_consent_countdown_seconds=30.0)
    status = session.status()
    assert status["control_owner"] == "user"
    assert status["control"]["state"] == "user"
    assert status["control"]["pending_request"] is None

    requested = session.request_control("open a browser")
    pending = requested["control"]["pending_request"]
    assert pending is not None
    assert pending["reason"] == "open a browser"
    assert pending["auto_approve"] is True
    assert 0 < pending["remaining_seconds"] <= 30
    assert requested["control_owner"] == "user"
    assert requested["control"]["state"] == "pending"
    assert "lease_seconds" not in requested["control"] and "lease_expires_at" not in requested["control"]

    with pytest.raises(WMISError) as info:
        session.request("session.info")
    assert info.value.code == CONTROL_PENDING

    approved = session.approve_control(pending["id"])
    assert approved["control_owner"] == "ai"
    assert approved["control"]["pending_request"] is None
    assert approved["control"]["last_end_reason"] is None


def test_granted_ai_control_has_no_time_limit() -> None:
    session = _running_session(control_consent_countdown_seconds=0.15)
    requested = session.request_control("long task")
    session.approve_control(requested["control"]["pending_request"]["id"])
    assert session.status()["control_owner"] == "ai"
    time.sleep(0.3)
    status = session.status()
    assert status["control_owner"] == "ai"
    assert status["control"]["pending_request"] is None
    with pytest.raises(WMISError) as info:
        session.request("session.info")
    # Passed the control gate; only the intentionally absent worker fails.
    assert info.value.code != CONTROL_REQUIRED


def test_consent_countdown_auto_grants_when_user_is_idle() -> None:
    session = _running_session(control_consent_countdown_seconds=0.15)
    requested = session.request_control("continue after countdown")
    assert requested["control_owner"] == "user"
    time.sleep(0.3)
    status = session.status()
    assert status["control_owner"] == "ai"
    assert status["control"]["pending_request"] is None
    assert status["control"]["last_end_reason"] == "request_timeout_grant"
    # No time limit: still AI after further waiting.
    time.sleep(0.15)
    assert session.status()["control_owner"] == "ai"


def test_consent_countdown_does_not_auto_grant_when_user_uses_desktop() -> None:
    session = _running_session(control_consent_countdown_seconds=0.15)
    session.request_control("would like control")
    session._control_request["user_active"] = True
    time.sleep(0.3)
    status = session.status()
    assert status["control_owner"] == "user"
    assert status["control"]["pending_request"] is None
    assert status["control"]["last_end_reason"] == "request_expired_user_active"
    with pytest.raises(WMISError) as info:
        session.request("session.info")
    assert info.value.code == CONTROL_REQUIRED


def test_wrong_request_id_and_deny() -> None:
    session = _running_session(control_consent_countdown_seconds=30.0)
    requested = session.request_control("need control")
    request_id = requested["control"]["pending_request"]["id"]
    with pytest.raises(WMISError) as info:
        session.approve_control(request_id + 999)
    assert info.value.code == CONTROL_REQUEST_NOT_FOUND

    denied = session.deny_control(request_id)
    assert denied["control_owner"] == "user"
    assert denied["control"]["pending_request"] is None
    assert denied["control"]["last_end_reason"] == "request_denied"
    with pytest.raises(WMISError) as info:
        session.approve_control()
    assert info.value.code == CONTROL_REQUEST_NOT_FOUND


def test_takeover_ends_indefinite_control_and_ai_can_request_again() -> None:
    session = _running_session(control_consent_countdown_seconds=30.0)
    requested = session.request_control("automation")
    session.approve_control(requested["control"]["pending_request"]["id"])
    assert session.status()["control_owner"] == "ai"

    taken = session.takeover()
    assert taken["state"] == "running"
    assert taken["control_owner"] == "user"
    assert taken["control"]["last_end_reason"] == "takeover"
    with pytest.raises(WMISError) as info:
        session.request("session.info")
    assert info.value.code == CONTROL_REQUIRED

    # Releasing user input does NOT hand control back to the AI automatically.
    released = session.release_control()
    assert released["control_owner"] == "user"
    with pytest.raises(WMISError) as info:
        session.request("session.info")
    assert info.value.code == CONTROL_REQUIRED

    reapplied = session.request_control("continue automation")
    assert reapplied["control"]["pending_request"] is not None
    approved = session.approve_control(reapplied["control"]["pending_request"]["id"])
    assert approved["control_owner"] == "ai"

    # Requesting again while already in control is a no-op, not a new prompt.
    again = session.request_control("already mine")
    assert again["control_owner"] == "ai" and again["control"]["pending_request"] is None


def test_preview_resolution_tiers_are_validated() -> None:
    session = _running_session()
    assert session.preview_resolution == "1080p"
    assert session._preview_box_locked() == (1920, 1080)
    assert session.set_preview_resolution("720p")["settings"]["preview_resolution"] == "720p"
    assert session._preview_box_locked() == (1280, 720)
    assert session.set_preview_resolution("480p")["settings"]["preview_resolution"] == "480p"
    assert session._preview_box_locked() == (854, 480)
    with pytest.raises(WMISError):
        session.set_preview_resolution("4k")


def test_passive_hover_does_not_cancel_auto_approval_but_real_input_does() -> None:
    session = _running_session(control_consent_countdown_seconds=30.0)

    class _FakeRpc:
        def request(self, method, params, timeout=None, mutating=False):
            assert method == "preview.input"
            return {"ok": True}

    session.request_control("please")
    session._worker = SimpleNamespace(
        rpc=_FakeRpc(), pid=1, desktop_name="test", session_id="test", hello={}, job_warning=None, started_at=time.monotonic()
    )  # type: ignore[assignment]
    # Hovering over the preview is not using the desktop and must not block auto-approval.
    session.preview_input({"action": "pointer", "event": "move", "nx": 0.5, "ny": 0.5})
    assert session._control_request is not None
    assert session._control_request["user_active"] is False
    # A real click/input during the countdown means the user is using the desktop.
    session.preview_input({"action": "pointer", "event": "down", "nx": 0.5, "ny": 0.5})
    assert session._control_request["user_active"] is True
    session._reset_control_locked()
