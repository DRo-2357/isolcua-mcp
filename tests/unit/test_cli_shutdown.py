"""Unit and loopback integration tests for ``isolcua-mcp shutdown`` (WP5)."""

from __future__ import annotations

import http.server
import json
import socket
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

import pytest
from click.testing import CliRunner

from windows_mcp_isolated import cli_control
from windows_mcp_isolated.__main__ import main
from windows_mcp_isolated.config import Settings
from windows_mcp_isolated.controller.session import IsolationSession
from windows_mcp_isolated.preview.server import PreviewServer, start_preview_server, stop_preview_server


def _fake_lifecycle_status(*, mode: str = "monitor", attached: bool = False) -> dict[str, Any]:
    return {
        "attached": attached,
        "supported": False,
        "detached_supported": False,
        "device": "",
        "rect": {},
        "lifecycle_mode": mode,
        "managed": False,
        "last_error": "",
        "original_topology": [],
        "topology_snapshot": [],
        "state_file": "",
    }


def _patch_fake_lifecycle(session: IsolationSession, monkeypatch: pytest.MonkeyPatch) -> None:
    # Avoid host display-topology queries in unit tests; keeps status() fast and deterministic.
    monkeypatch.setattr(
        session.display_lifecycle,
        "status",
        lambda: _fake_lifecycle_status(mode=session.settings.vdd_lifecycle),
    )


@contextmanager
def _running_preview(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[Settings, IsolationSession, PreviewServer]]:
    settings = Settings(preview=True, monitor=False, runtime_dir=tmp_path / "runtime", vdd_mode="off")
    session = IsolationSession(settings)
    _patch_fake_lifecycle(session, monkeypatch)
    preview = PreviewServer(session, settings)
    preview.start()
    try:
        yield settings, session, preview
    finally:
        try:
            preview.stop()
        finally:
            try:
                session.stop()
            except Exception:
                pass


def _stopped_status(*, state: str = "stopped", attached: bool = False, mode: str = "monitor") -> dict[str, Any]:
    return {
        "state": state,
        "shared": {"sessions": [], "pending_request": None, "approval": {"state": "idle"}},
        "virtual_desktop": {"sessions": [], "pending_request": None, "approval": {"state": "idle"}},
        "vdd": {"attached": attached, "lifecycle_mode": mode},
        "settings": {"vdd_lifecycle": mode},
        "monitor": {"running": False, "pid": None},
    }


def _idle_status() -> dict[str, Any]:
    status = _stopped_status(state="idle")
    return status


class _StubHandler(http.server.BaseHTTPRequestHandler):
    server_version = "StubControl/1.0"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def do_GET(self) -> None:  # noqa: N802
        self._handle()

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        self._handle()

    def _handle(self) -> None:
        stub: _StubServer = self.server  # type: ignore[assignment]
        token = self.headers.get("X-Preview-Token", "")
        stub.requests.append(
            {
                "method": self.command,
                "path": self.path,
                "token": token,
                "source": self.headers.get("X-IsolCUA-Source"),
            }
        )
        mode = stub.mode
        status_code = 200
        payload: dict[str, Any]
        if mode == "redirect":
            self.send_response(302)
            self.send_header("Location", "http://127.0.0.1:1/redirected")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if mode in {"401", "403", "409", "500"}:
            status_code = int(mode)
            payload = {
                "ok": False,
                "error": f"{mode} rejected token={token}",
                "code": "AUTH_FAILED" if status_code in (401, 403) else "TEST_FAILURE",
            }
        else:
            payload = {
                "ok": True,
                "status": _stopped_status(state="idle"),
            }
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class _StubServer(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int]) -> None:
        super().__init__(address, _StubHandler)
        self.mode = "ok"
        self.requests: list[dict[str, Any]] = []


@contextmanager
def _stub_server() -> Iterator[tuple[str, _StubServer]]:
    server = _StubServer(("127.0.0.1", 0))
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


# ---------------------------------------------------------------------------
# Help
# ---------------------------------------------------------------------------


def test_cli_help_lists_shutdown_and_explains_mcp_stays_running() -> None:
    runner = CliRunner()
    group = runner.invoke(main, ["--help"])
    assert group.exit_code == 0
    assert "shutdown" in group.output

    command_help = runner.invoke(main, ["shutdown", "--help"])
    assert command_help.exit_code == 0
    lowered = command_help.output.lower()
    assert "does not terminate" in lowered and "mcp" in lowered
    assert "不终止 MCP 服务" in command_help.output
    assert "--timeout" in command_help.output
    assert "--no-wait" in command_help.output
    assert "--json" in command_help.output


# ---------------------------------------------------------------------------
# Pure helpers / failure paths (items 1-4)
# ---------------------------------------------------------------------------


def test_shutdown_without_preview_url_exits_2_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = tmp_path / "missing-runtime"
    monkeypatch.setenv("WMIS_RUNTIME_DIR", str(runtime))
    result = CliRunner().invoke(main, ["shutdown", "--json"])
    assert result.exit_code == 2
    data = json.loads(result.output)
    assert data["ok"] is False
    assert data["command"] == "shutdown"
    assert data["code"] == "CONTROL_UNAVAILABLE"
    assert "--no-preview" in data["error"] or "preview-url.txt" in data["error"]


@pytest.mark.parametrize(
    "content",
    [
        "not a url",
        "",
        "http://127.0.0.1:4321/",
        "http://127.0.0.1:4321/?token=",
        "http://evil.example/?token=supersecret-token",
        "https://127.0.0.1:4321/?token=supersecret-token",
        "http://127.0.0.1:99999/?token=supersecret-token",
        "http://127.0.0.1:4321/?token=a\nhttp://127.0.0.1:4322/?token=b",
    ],
)
def test_shutdown_rejects_bad_preview_url_without_network(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    content: str,
) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir(parents=True)
    (runtime / "preview-url.txt").write_text(content + "\n", encoding="utf-8")
    monkeypatch.setenv("WMIS_RUNTIME_DIR", str(runtime))
    calls: list[str] = []
    monkeypatch.setattr(cli_control, "http_get_status", lambda *a, **k: calls.append("get") or {})
    monkeypatch.setattr(cli_control, "http_post_control", lambda *a, **k: calls.append("post") or {})
    result = CliRunner().invoke(main, ["shutdown", "--json"])
    assert result.exit_code == 2
    data = json.loads(result.output)
    assert data["ok"] is False
    assert data["code"] in {"INVALID_URL", "CONTROL_UNAVAILABLE"}
    assert calls == []
    assert "supersecret-token" not in result.output


def test_read_control_target_supports_path_token_and_loopback_hosts(tmp_path: Path) -> None:
    (tmp_path / "preview-url.txt").write_text("http://localhost:1234/path-token\n", encoding="utf-8")
    base, token = cli_control.read_control_target(tmp_path)
    assert base == "http://localhost:1234"
    assert token == "path-token"

    (tmp_path / "preview-url.txt").write_text("http://[::1]:1234/?token=abc\n", encoding="utf-8")
    base, token = cli_control.read_control_target(tmp_path)
    assert base == "http://[::1]:1234"
    assert token == "abc"


def test_read_control_target_roundtrip_with_real_start_preview_server(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(preview=True, monitor=False, runtime_dir=tmp_path / "runtime", vdd_mode="off")
    session = IsolationSession(settings)
    _patch_fake_lifecycle(session, monkeypatch)
    preview = start_preview_server(session, settings)
    assert preview is not None
    try:
        url_file = settings.runtime_path / "preview-url.txt"
        raw = url_file.read_text(encoding="utf-8").strip()
        assert raw == preview.url
        assert raw.startswith("http://127.0.0.1:")
        base, token = cli_control.read_control_target(settings.runtime_path)
        assert base == f"http://127.0.0.1:{preview.port}"
        assert token == preview.token
        status = cli_control.http_get_status(base, token, 2.0)
        assert status["server"] == "isolcua"
        assert status["state"] == "idle"
    finally:
        stop_preview_server()
        try:
            session.stop()
        except Exception:
            pass


def test_http_post_control_error_mapping_and_redaction() -> None:
    token = "tok-secret-12345"
    with _stub_server() as (base, server):
        server.mode = "403"
        with pytest.raises(cli_control.ControlError) as exc_403:
            cli_control.http_post_control(base, token, {"action": "stop"}, 2.0)
        assert exc_403.value.code == "AUTH_FAILED"
        assert exc_403.value.exit_code == 2
        assert token not in str(exc_403.value)
        assert "***" in str(exc_403.value)

        server.mode = "409"
        with pytest.raises(cli_control.ControlError) as exc_409:
            cli_control.http_post_control(base, token, {"action": "stop"}, 2.0)
        assert exc_409.value.code == "CONTROL_REJECTED"
        assert exc_409.value.exit_code == 1
        assert token not in str(exc_409.value)
        assert "***" in str(exc_409.value)

        server.mode = "500"
        with pytest.raises(cli_control.ControlError) as exc_500:
            cli_control.http_post_control(base, token, {"action": "stop"}, 2.0)
        assert exc_500.value.exit_code == 1
        assert token not in str(exc_500.value)

        server.mode = "401"
        with pytest.raises(cli_control.ControlError) as exc_401:
            cli_control.http_get_status(base, token, 2.0)
        assert exc_401.value.code == "AUTH_FAILED"
        assert exc_401.value.exit_code == 2
        assert token not in str(exc_401.value)


def test_http_post_control_blocks_redirects_and_bypasses_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    token = "redirect-secret-token"
    with _stub_server() as (base, server):
        server.mode = "redirect"
        with pytest.raises(cli_control.ControlError) as exc_redirect:
            cli_control.http_post_control(base, token, {"action": "stop"}, 2.0)
        assert exc_redirect.value.exit_code == 1
        assert token not in str(exc_redirect.value)
        assert len(server.requests) == 1

        # Even with a dead system/env proxy configured, loopback requests bypass it.
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
        monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
        monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
        server.mode = "ok"
        response = cli_control.http_post_control(base, token, {"action": "stop"}, 2.0)
        assert response["ok"] is True
        assert server.requests[-1]["token"] == token


def test_http_post_control_connection_failure_is_redacted() -> None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    token = "connection-secret-token"
    with pytest.raises(cli_control.ControlError) as exc:
        cli_control.http_post_control(f"http://127.0.0.1:{port}", token, {"action": "stop"}, 0.5)
    assert exc.value.code == "CONTROL_UNAVAILABLE"
    assert exc.value.exit_code == 2
    assert token not in str(exc.value)


def test_shutdown_rejects_non_positive_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WMIS_RUNTIME_DIR", str(tmp_path / "runtime"))
    result = CliRunner().invoke(main, ["shutdown", "--json", "--timeout", "0"])
    assert result.exit_code == 2
    data = json.loads(result.output)
    assert data["ok"] is False and data["code"] == "INVALID_TIMEOUT"


def test_shutdown_with_wrong_token_against_real_server_reports_auth_failed_without_token(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _running_preview(tmp_path, monkeypatch) as (settings, session, preview):
        monkeypatch.setenv("WMIS_RUNTIME_DIR", str(settings.runtime_dir))
        wrong_token = "wrong-token-must-not-leak"
        (settings.runtime_path / "preview-url.txt").write_text(
            f"http://127.0.0.1:{preview.port}/?token={wrong_token}\n",
            encoding="utf-8",
        )
        result = CliRunner().invoke(main, ["shutdown", "--json"])
        assert result.exit_code == 2
        data = json.loads(result.output)
        assert data["ok"] is False
        assert data["code"] == "AUTH_FAILED"
        assert wrong_token not in result.output
        assert preview.token not in result.output
        # Server and session were not stopped by the rejected request.
        assert preview._started is True
        assert session.status()["state"] == "idle"


# ---------------------------------------------------------------------------
# Real PreviewServer end-to-end (items 5-7)
# ---------------------------------------------------------------------------


def test_shutdown_cli_against_real_preview_server_is_idempotent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _running_preview(tmp_path, monkeypatch) as (settings, session, preview):
        monkeypatch.setenv("WMIS_RUNTIME_DIR", str(settings.runtime_dir))
        runner = CliRunner()

        first = runner.invoke(main, ["shutdown", "--json"])
        assert first.exit_code == 0, first.output
        data = json.loads(first.output)
        assert data["ok"] is True
        assert data["command"] == "shutdown"
        assert data["already_stopped"] is False
        assert data["waited"] is True
        assert data["state"] == "stopped"
        assert data["shared_sessions"] == 0
        assert data["vdd_sessions"] == 0
        assert data["pending_requests"] == 0
        assert data["vdd_attached"] is False
        assert data["monitor_running"] is False
        assert data["mcp_service"] == "running (not terminated)"
        assert isinstance(data["elapsed_ms"], (int, float))
        assert preview.token not in first.output
        # The PreviewServer (and thus the MCP-hosted runtime) stays alive.
        assert preview._started is True
        status = cli_control.http_get_status(f"http://127.0.0.1:{preview.port}", preview.token, 2.0)
        assert status["state"] == "stopped"
        assert status["monitor"] == {"running": False, "pid": None}

        second = runner.invoke(main, ["shutdown", "--json"])
        assert second.exit_code == 0, second.output
        data2 = json.loads(second.output)
        assert data2["ok"] is True
        assert data2["already_stopped"] is True
        assert data2["state"] == "stopped"
        assert preview.token not in second.output


def test_shutdown_text_output_for_real_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with _running_preview(tmp_path, monkeypatch) as (settings, session, preview):
        monkeypatch.setenv("WMIS_RUNTIME_DIR", str(settings.runtime_dir))
        result = CliRunner().invoke(main, ["shutdown"])
        assert result.exit_code == 0, result.output
        assert (
            "IsolCUA runtime stopped (state=stopped, shared=0, vdd_sessions=0, vdd_attached=false). "
            "MCP service remains running."
        ) in result.output
        assert preview.token not in result.output


def test_stop_action_wraps_idle_branch_with_notify_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _running_preview(tmp_path, monkeypatch) as (settings, session, preview):
        monkeypatch.setenv("WMIS_RUNTIME_DIR", str(settings.runtime_dir))
        calls: list[int] = []
        original = session.notify_state

        def spy() -> None:
            calls.append(1)
            original()

        monkeypatch.setattr(session, "notify_state", spy)
        assert session.status()["state"] == "idle"
        result = CliRunner().invoke(main, ["shutdown", "--json"])
        assert result.exit_code == 0, result.output
        assert len(calls) >= 1
        assert session.status()["state"] == "stopped"


def test_cli_shutdown_records_audit_action_and_never_logs_token(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _running_preview(tmp_path, monkeypatch) as (settings, session, preview):
        monkeypatch.setenv("WMIS_RUNTIME_DIR", str(settings.runtime_dir))
        result = CliRunner().invoke(main, ["shutdown", "--json"])
        assert result.exit_code == 0, result.output
        actions = session.get_actions()
        cli_actions = [item for item in actions if item.get("tool") == "IsolCUA:cli_shutdown"]
        assert cli_actions, actions
        assert cli_actions[-1]["ok"] is True
        assert cli_actions[-1]["params"] == "action=stop, source=cli"
        assert preview.token not in result.output
        log_path = settings.runtime_path / "logs" / "controller.log"
        assert log_path.exists()
        log_text = log_path.read_text(encoding="utf-8")
        assert "IsolCUA:cli_shutdown" in log_text
        assert preview.token not in log_text


def test_stop_without_cli_source_header_does_not_record_cli_audit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _running_preview(tmp_path, monkeypatch) as (settings, session, preview):
        base = f"http://127.0.0.1:{preview.port}"
        response = cli_control.http_post_control(
            base,
            preview.token,
            {"action": "stop", "source": "user_click"},
            2.0,
        )
        assert response["ok"] is True
        actions = session.get_actions()
        assert not [item for item in actions if item.get("tool") == "IsolCUA:cli_shutdown"]


def test_no_wait_returns_immediately_after_post(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _running_preview(tmp_path, monkeypatch) as (settings, session, preview):
        monkeypatch.setenv("WMIS_RUNTIME_DIR", str(settings.runtime_dir))
        calls: list[str] = []
        original_wait = cli_control.wait_until_stopped

        def fail_wait(*args: Any, **kwargs: Any) -> dict[str, Any]:
            calls.append("wait")
            return original_wait(*args, **kwargs)

        monkeypatch.setattr(cli_control, "wait_until_stopped", fail_wait)
        result = CliRunner().invoke(main, ["shutdown", "--json", "--no-wait"])
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert data["ok"] is True
        assert data["waited"] is False
        assert data["already_stopped"] is False
        assert calls == []
        assert session.status()["state"] == "stopped"


# ---------------------------------------------------------------------------
# Timeout / lifecycle / monitor status (items 8-10)
# ---------------------------------------------------------------------------


def test_shutdown_timeout_exits_3_with_current_status_summary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir(parents=True)
    token = "cli-timeout-secret-token"
    (runtime / "preview-url.txt").write_text(f"http://127.0.0.1:59999/?token={token}\n", encoding="utf-8")
    monkeypatch.setenv("WMIS_RUNTIME_DIR", str(runtime))
    lingering = {
        "state": "stopped",
        "shared": {"sessions": [{"share_id": "s1"}], "pending_request": None},
        "virtual_desktop": {
            "sessions": [{"session_id": "v1"}],
            "pending_request": None,
            "approval": {"state": "idle"},
        },
        "vdd": {"attached": True},
        "settings": {"vdd_lifecycle": "monitor"},
        "monitor": {"running": True, "pid": 1234},
    }
    monkeypatch.setattr(cli_control, "http_get_status", lambda *a, **k: lingering)
    monkeypatch.setattr(cli_control, "http_post_control", lambda *a, **k: {"ok": True, "status": lingering})
    started = time.perf_counter()
    result = CliRunner().invoke(main, ["shutdown", "--json", "--timeout", "0.05"])
    elapsed = time.perf_counter() - started
    assert result.exit_code == 3, result.output
    assert elapsed < 2.0
    data = json.loads(result.output)
    assert data["ok"] is False
    assert data["command"] == "shutdown"
    assert data["code"] == "SHUTDOWN_TIMEOUT"
    assert data["status"]["state"] == "stopped"
    assert data["status"]["shared_sessions"] == 1
    assert data["status"]["vdd_sessions"] == 1
    assert data["status"]["vdd_attached"] is True
    assert data["status"]["monitor_running"] is True
    assert token not in result.output


def test_shutdown_timeout_text_output_contains_code(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir(parents=True)
    token = "text-timeout-secret"
    (runtime / "preview-url.txt").write_text(f"http://127.0.0.1:59998/?token={token}\n", encoding="utf-8")
    monkeypatch.setenv("WMIS_RUNTIME_DIR", str(runtime))
    lingering = _stopped_status(state="stopped")
    lingering["shared"]["sessions"] = [{"share_id": "s1"}]
    monkeypatch.setattr(cli_control, "http_get_status", lambda *a, **k: lingering)
    monkeypatch.setattr(cli_control, "http_post_control", lambda *a, **k: {"ok": True, "status": lingering})
    result = CliRunner().invoke(main, ["shutdown", "--timeout", "0.05"])
    assert result.exit_code == 3
    assert "SHUTDOWN_TIMEOUT" in result.output
    assert token not in result.output


def test_wait_until_stopped_skips_attached_check_in_always_lifecycle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    always_status = _stopped_status(attached=True, mode="always")
    monkeypatch.setattr(cli_control, "http_get_status", lambda *a, **k: always_status)
    result = cli_control.wait_until_stopped("http://127.0.0.1:4321", "tok", 0.2)
    assert result["state"] == "stopped"


def test_wait_until_stopped_requires_detached_vdd_in_monitor_lifecycle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attached_status = _stopped_status(attached=True, mode="monitor")
    monkeypatch.setattr(cli_control, "http_get_status", lambda *a, **k: attached_status)
    with pytest.raises(cli_control.ControlError) as exc:
        cli_control.wait_until_stopped("http://127.0.0.1:4321", "tok", 0.05)
    assert exc.value.code == "SHUTDOWN_TIMEOUT"
    assert exc.value.exit_code == 3
    assert exc.value.details["vdd_attached"] is True


def test_wait_until_stopped_requires_monitor_exit_and_no_approving(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    running_monitor = _stopped_status()
    running_monitor["monitor"] = {"running": True, "pid": 9001}
    monkeypatch.setattr(cli_control, "http_get_status", lambda *a, **k: running_monitor)
    with pytest.raises(cli_control.ControlError) as exc_monitor:
        cli_control.wait_until_stopped("http://127.0.0.1:4321", "tok", 0.05)
    assert exc_monitor.value.code == "SHUTDOWN_TIMEOUT"
    assert exc_monitor.value.details["monitor_running"] is True

    approving = _stopped_status()
    approving["virtual_desktop"]["approval"] = {"state": "approving"}
    monkeypatch.setattr(cli_control, "http_get_status", lambda *a, **k: approving)
    with pytest.raises(cli_control.ControlError) as exc_approving:
        cli_control.wait_until_stopped("http://127.0.0.1:4321", "tok", 0.05)
    assert exc_approving.value.code == "SHUTDOWN_TIMEOUT"


def test_status_payload_exposes_monitor_running_and_pid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(preview=True, monitor=False, runtime_dir=tmp_path / "runtime", vdd_mode="off")
    session = IsolationSession(settings)
    _patch_fake_lifecycle(session, monkeypatch)
    preview = PreviewServer(session, settings)
    assert preview._status_payload()["monitor"] == {"running": False, "pid": None}

    monitor_settings = Settings(
        preview=True,
        monitor=True,
        runtime_dir=tmp_path / "runtime2",
        vdd_mode="off",
    )
    monitor_session = IsolationSession(monitor_settings)
    _patch_fake_lifecycle(monitor_session, monkeypatch)
    monitor_preview = PreviewServer(monitor_session, monitor_settings)

    class AliveProc:
        pid = 4242

        def poll(self) -> None:
            return None

    class DeadProc:
        pid = 4243

        def poll(self) -> int:
            return 1

    monitor_preview._monitor_proc = AliveProc()  # type: ignore[assignment]
    assert monitor_preview._status_payload()["monitor"] == {"running": True, "pid": 4242}
    monitor_preview._monitor_proc = DeadProc()  # type: ignore[assignment]
    assert monitor_preview._status_payload()["monitor"] == {"running": False, "pid": None}
