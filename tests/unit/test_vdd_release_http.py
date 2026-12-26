"""HTTP revoke_vdd failure details and restore_failed retry semantics."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from windows_mcp_isolated.config import Settings
from windows_mcp_isolated.controller.session import IsolationSession
from windows_mcp_isolated.preview.server import PreviewServer


def _post(preview: PreviewServer, payload: dict) -> tuple[int, dict]:
    request = urllib.request.Request(
        f"http://127.0.0.1:{preview.port}/api/control",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "X-Preview-Token": preview.token},
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=3.0) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def test_revoke_vdd_http_returns_409_with_restore_details_and_retry(tmp_path: Path) -> None:
    settings = Settings(preview=True, monitor=False, runtime_dir=tmp_path / "runtime", vdd_mode="prefer")
    session = IsolationSession(settings)
    preview = PreviewServer(session, settings)
    preview.start()
    failure = {
        "status": "partial",
        "ok": False,
        "session_ids": ["vdd1"],
        "failed_sessions": ["vdd1"],
        "restores": [
            {
                "session_id": "vdd1",
                "ok": False,
                "restored": False,
                "restore_status": "failed:verify_failed",
                "restore_reason": "verify_failed",
                "failed_windows": [555],
            }
        ],
    }
    calls: list[object] = []

    def failing_revoke(session_id=None):
        calls.append(session_id)
        return failure

    session.virtual_desktop.revoke = failing_revoke  # type: ignore[method-assign]
    try:
        status, body = _post(preview, {"action": "revoke_vdd", "source": "user_click"})
        assert status == 409
        assert body["ok"] is False
        assert body["code"] == "VDD_RESTORE_FAILED"
        assert body["details"]["failed_sessions"] == ["vdd1"]
        assert body["details"]["restores"][0]["failed_windows"] == [555]
        assert calls == [None]

        session.virtual_desktop.revoke = lambda session_id=None: {
            "status": "revoked",
            "ok": True,
            "session_ids": ["vdd1"],
            "failed_sessions": [],
            "restores": [{"session_id": "vdd1", "ok": True, "restored": True}],
        }  # type: ignore[method-assign]
        status, body = _post(preview, {"action": "revoke_vdd", "session_id": "vdd1", "source": "user_click"})
        assert status == 200 and body["ok"] is True
        assert body["result"]["status"] == "revoked"
    finally:
        preview.stop()
        session.stop()