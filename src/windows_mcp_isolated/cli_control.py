"""Loopback control client helpers for ``isolcua-mcp shutdown`` (stdlib only).

The CLI talks to the already-running PreviewServer over loopback HTTP using the
existing random token stored in ``<runtime>/preview-url.txt``. No MCP or HTTP
framework dependency is required here so the helpers can be unit-tested in
isolation and keep token redaction in one place.
"""

from __future__ import annotations

import json
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
PREVIEW_URL_FILENAME = "preview-url.txt"

EXIT_OK = 0
EXIT_CONTROL_REJECTED = 1
EXIT_CONTROL_UNAVAILABLE = 2
EXIT_SHUTDOWN_TIMEOUT = 3


class ControlError(Exception):
    """Structured failure for the loopback control client.

    ``code`` is one of CONTROL_UNAVAILABLE / INVALID_URL / AUTH_FAILED /
    CONTROL_REJECTED / SHUTDOWN_TIMEOUT. ``exit_code`` follows the CLI contract:
    1 = server rejected/failed, 2 = control endpoint unavailable/invalid,
    3 = stop accepted but terminal state was not reached in time.
    """

    def __init__(
        self,
        code: str,
        message: str,
        *,
        exit_code: int = EXIT_CONTROL_UNAVAILABLE,
        details: dict[str, Any] | None = None,
    ) -> None:
        self.code = str(code)
        self.message = str(message)
        self.exit_code = int(exit_code)
        self.details: dict[str, Any] = dict(details) if isinstance(details, dict) else {}
        super().__init__(self.message)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"ok": False, "code": self.code, "error": self.message}
        if self.details:
            payload["details"] = dict(self.details)
        return payload


def redact(text: Any, token: str | None) -> str:
    """Replace any occurrence of ``token`` (raw or URL-encoded) with ``***``."""
    value = "" if text is None else str(text)
    secret = str(token or "")
    if not secret:
        return value
    value = value.replace(secret, "***")
    quoted = urllib.parse.quote(secret, safe="")
    if quoted and quoted != secret:
        value = value.replace(quoted, "***")
    return value


# Backwards-friendly private alias.
_redact = redact


def _validate_loopback_http(url: str) -> urllib.parse.ParseResult:
    if not isinstance(url, str) or not url.strip():
        raise ControlError("INVALID_URL", "control URL is empty", exit_code=EXIT_CONTROL_UNAVAILABLE)
    try:
        parsed = urllib.parse.urlparse(url.strip())
    except Exception:
        raise ControlError("INVALID_URL", "control URL could not be parsed", exit_code=EXIT_CONTROL_UNAVAILABLE) from None
    if parsed.scheme.lower() != "http":
        scheme = parsed.scheme or "(none)"
        raise ControlError(
            "INVALID_URL",
            f"unsupported control URL scheme {scheme!r}: only http loopback is allowed",
            exit_code=EXIT_CONTROL_UNAVAILABLE,
        )
    if parsed.username is not None or parsed.password is not None:
        raise ControlError(
            "INVALID_URL",
            "control URL must not include credentials",
            exit_code=EXIT_CONTROL_UNAVAILABLE,
        )
    host = (parsed.hostname or "").lower()
    if host not in LOOPBACK_HOSTS:
        raise ControlError(
            "INVALID_URL",
            f"control URL host {host or '(none)'!r} is not loopback (allowed: 127.0.0.1, localhost, ::1)",
            exit_code=EXIT_CONTROL_UNAVAILABLE,
        )
    try:
        port = parsed.port
    except ValueError:
        raise ControlError("INVALID_URL", "control URL has an invalid port", exit_code=EXIT_CONTROL_UNAVAILABLE) from None
    if port is not None and not (1 <= port <= 65535):
        raise ControlError("INVALID_URL", "control URL has an invalid port", exit_code=EXIT_CONTROL_UNAVAILABLE)
    return parsed


def read_control_target(runtime_dir: Path) -> tuple[str, str]:
    """Read ``<runtime>/preview-url.txt`` and return ``(base_url, token)``.

    The file written by PreviewServer contains ``http://127.0.0.1:<port>/?token=<token>``.
    Query tokens and simple path-style tokens are both accepted. Only plain HTTP on a
    loopback host is allowed. Missing/unreadable files raise CONTROL_UNAVAILABLE; bad
    formats raise INVALID_URL (both exit code 2). Error messages never contain the token.
    """
    path = Path(runtime_dir) / PREVIEW_URL_FILENAME
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ControlError(
            "CONTROL_UNAVAILABLE",
            "Preview control endpoint is unavailable: preview-url.txt not found. "
            "Start isolcua-mcp without --no-preview, or use the monitor tray Exit.",
            exit_code=EXIT_CONTROL_UNAVAILABLE,
        ) from None
    except OSError as exc:
        raise ControlError(
            "CONTROL_UNAVAILABLE",
            f"Preview control endpoint is unavailable: cannot read preview-url.txt ({type(exc).__name__})",
            exit_code=EXIT_CONTROL_UNAVAILABLE,
        ) from None
    text = raw.lstrip("\ufeff").strip()
    if not text:
        raise ControlError("INVALID_URL", "preview-url.txt is empty or malformed", exit_code=EXIT_CONTROL_UNAVAILABLE)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) != 1:
        raise ControlError(
            "INVALID_URL",
            "preview-url.txt is malformed (expected a single URL line)",
            exit_code=EXIT_CONTROL_UNAVAILABLE,
        )
    url = lines[0]
    if any(ch.isspace() for ch in url):
        raise ControlError(
            "INVALID_URL",
            "preview-url.txt is malformed (unexpected whitespace in URL)",
            exit_code=EXIT_CONTROL_UNAVAILABLE,
        )
    parsed = _validate_loopback_http(url)
    query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
    token = ""
    if "token" in query:
        values = query["token"]
        if len(values) != 1 or not values[0].strip():
            raise ControlError(
                "INVALID_URL",
                "preview-url.txt is malformed (invalid token query parameter)",
                exit_code=EXIT_CONTROL_UNAVAILABLE,
            )
        token = values[0].strip()
    else:
        # Compatibility with a path-style token: /<token> or /<token>/.
        segment = parsed.path.strip("/")
        if segment and "/" not in segment:
            token = urllib.parse.unquote(segment)
    if not token or any(ch.isspace() for ch in token):
        raise ControlError(
            "INVALID_URL",
            "preview-url.txt does not contain a valid token",
            exit_code=EXIT_CONTROL_UNAVAILABLE,
        )
    host = (parsed.hostname or "").lower()
    host_part = f"[{host}]" if ":" in host else host
    port = parsed.port
    base = f"http://{host_part}:{port}" if port is not None else f"http://{host_part}"
    return base, token


def _origin(control_url: str) -> str:
    parsed = _validate_loopback_http(control_url)
    host = (parsed.hostname or "").lower()
    host_part = f"[{host}]" if ":" in host else host
    port = parsed.port
    return f"http://{host_part}:{port}" if port is not None else f"http://{host_part}"


def _control_endpoint(control_url: str) -> str:
    return _origin(control_url) + "/api/control"


def _status_endpoint(control_url: str) -> str:
    return _origin(control_url) + "/api/status"


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Never follow HTTP redirects (a loopback control client must stay on loopback)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        raise urllib.error.HTTPError(req.full_url, code, "redirect blocked", headers, fp)


def _build_opener() -> urllib.request.OpenerDirector:
    # ProxyHandler({}) bypasses any system/env HTTP proxy for loopback requests.
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())


def _request_json(
    url: str,
    *,
    method: str,
    token: str,
    timeout: float,
    payload: Any = None,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    # Validate the final URL too (defense in depth: never talk to a non-loopback host).
    _validate_loopback_http(url)
    try:
        timeout_value = float(timeout)
    except Exception:
        timeout_value = 30.0
    if timeout_value <= 0:
        timeout_value = 0.05
    body = None
    request_headers: dict[str, str] = {"X-Preview-Token": token, "Accept": "application/json"}
    if headers:
        for key, value in headers.items():
            request_headers[str(key)] = str(value)
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        request_headers.setdefault("Content-Type", "application/json")
    request = urllib.request.Request(url, data=body, headers=request_headers, method=method)
    opener = _build_opener()
    try:
        with opener.open(request, timeout=timeout_value) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        status_code = int(getattr(exc, "code", 0) or 0)
        detail_error: Any = None
        details: dict[str, Any] = {}
        try:
            raw_error = exc.read()
            if raw_error:
                parsed_error = json.loads(raw_error.decode("utf-8", errors="replace"))
                if isinstance(parsed_error, dict):
                    detail_error = parsed_error.get("error") or parsed_error.get("message")
                    if isinstance(parsed_error.get("details"), dict):
                        details = parsed_error["details"]
        except Exception:
            pass
        finally:
            try:
                exc.close()
            except Exception:
                pass
        reason = detail_error or getattr(exc, "reason", "") or f"HTTP {status_code}"
        message = redact(f"HTTP {status_code}: {reason}", token)
        if status_code in (401, 403):
            raise ControlError(
                "AUTH_FAILED",
                message,
                exit_code=EXIT_CONTROL_UNAVAILABLE,
                details=details,
            ) from None
        raise ControlError(
            "CONTROL_REJECTED",
            message,
            exit_code=EXIT_CONTROL_REJECTED,
            details=details,
        ) from None
    except urllib.error.URLError as exc:
        reason = redact(getattr(exc, "reason", exc), token)
        raise ControlError(
            "CONTROL_UNAVAILABLE",
            f"cannot reach IsolCUA control endpoint: {reason}",
            exit_code=EXIT_CONTROL_UNAVAILABLE,
        ) from None
    except (TimeoutError, socket.timeout) as exc:
        raise ControlError(
            "CONTROL_UNAVAILABLE",
            f"timed out talking to IsolCUA control endpoint ({type(exc).__name__})",
            exit_code=EXIT_CONTROL_UNAVAILABLE,
        ) from None
    except OSError as exc:
        reason = redact(f"{type(exc).__name__}: {exc}", token)
        raise ControlError(
            "CONTROL_UNAVAILABLE",
            f"cannot reach IsolCUA control endpoint: {reason}",
            exit_code=EXIT_CONTROL_UNAVAILABLE,
        ) from None
    except ControlError:
        raise
    except Exception as exc:
        raise ControlError(
            "CONTROL_UNAVAILABLE",
            f"control request failed: {redact(f'{type(exc).__name__}: {exc}', token)}",
            exit_code=EXIT_CONTROL_UNAVAILABLE,
        ) from None
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        raise ControlError(
            "CONTROL_REJECTED",
            "IsolCUA control endpoint returned an invalid JSON response",
            exit_code=EXIT_CONTROL_REJECTED,
        ) from None
    if not isinstance(data, dict):
        raise ControlError(
            "CONTROL_REJECTED",
            "IsolCUA control endpoint returned an unexpected response",
            exit_code=EXIT_CONTROL_REJECTED,
        )
    return data


def http_post_control(
    control_url: str,
    token: str,
    payload: dict[str, Any],
    timeout: float,
    *,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    """POST /api/control with the token header; no proxies, no redirects, redacted errors."""
    secret = str(token or "")
    endpoint = _control_endpoint(control_url)
    data = _request_json(
        endpoint,
        method="POST",
        token=secret,
        timeout=timeout,
        payload=payload if payload is not None else {},
        headers=headers,
    )
    if data.get("ok") is False:
        code = str(data.get("code") or "CONTROL_REJECTED")
        exit_code = EXIT_CONTROL_UNAVAILABLE if code == "AUTH_FAILED" else EXIT_CONTROL_REJECTED
        raise ControlError(
            code,
            redact(data.get("error") or "control request was rejected", secret),
            exit_code=exit_code,
            details=data.get("details") if isinstance(data.get("details"), dict) else {},
        )
    return data


def http_get_status(control_url: str, token: str, timeout: float) -> dict[str, Any]:
    """GET /api/status with the token header; returns the inner status payload."""
    secret = str(token or "")
    endpoint = _status_endpoint(control_url)
    data = _request_json(endpoint, method="GET", token=secret, timeout=timeout)
    status = data.get("status")
    if isinstance(status, dict):
        return status
    return data


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _vdd_attached(status: dict[str, Any]) -> bool | None:
    vdd = _as_dict(status.get("vdd"))
    if "attached" in vdd and vdd.get("attached") is not None:
        return bool(vdd.get("attached"))
    virtual_desktop = _as_dict(status.get("virtual_desktop"))
    nested = _as_dict(virtual_desktop.get("vdd"))
    if "attached" in nested and nested.get("attached") is not None:
        return bool(nested.get("attached"))
    lifecycle = _as_dict(virtual_desktop.get("lifecycle"))
    if "attached" in lifecycle and lifecycle.get("attached") is not None:
        return bool(lifecycle.get("attached"))
    if "attached" in vdd:
        return bool(vdd.get("attached"))
    return None


def _vdd_lifecycle_mode(status: dict[str, Any]) -> str:
    settings = _as_dict(status.get("settings"))
    mode = settings.get("vdd_lifecycle")
    if not mode:
        vdd = _as_dict(status.get("vdd"))
        mode = vdd.get("lifecycle_mode")
    if not mode:
        virtual_desktop = _as_dict(status.get("virtual_desktop"))
        mode = _as_dict(virtual_desktop.get("lifecycle")).get("lifecycle_mode") or virtual_desktop.get("lifecycle_mode")
    return str(mode or "monitor").strip().lower()


def _session_count(value: Any) -> int:
    if isinstance(value, (list, tuple)):
        return len(value)
    return 0


def _vdd_device_gate(status: dict[str, Any]) -> dict[str, Any] | None:
    """Extract the VDD PnP device-gate summary from a status payload."""
    data = _as_dict(status)
    candidates: list[Any] = []
    vdd = _as_dict(data.get("vdd"))
    candidates.append(vdd.get("device_gate"))
    virtual_desktop = _as_dict(data.get("virtual_desktop"))
    if virtual_desktop:
        candidates.append(_as_dict(virtual_desktop.get("vdd")).get("device_gate"))
        candidates.append(_as_dict(virtual_desktop.get("lifecycle")).get("device_gate"))
    gate: dict[str, Any] = {}
    for candidate in candidates:
        if isinstance(candidate, dict) and candidate:
            gate = candidate
            break
    if not gate:
        return None
    disabled = gate.get("disabled")
    enabled = gate.get("enabled")
    return {
        "configured_mode": str(gate.get("configured_mode") or gate.get("gate_mode") or ""),
        "gate_mode": str(gate.get("gate_mode") or gate.get("configured_mode") or ""),
        "operational": bool(gate.get("operational")),
        "fallback": bool(gate.get("fallback")),
        "helper_online": bool(gate.get("helper_online")),
        "disabled": disabled if isinstance(disabled, bool) else None,
        "enabled": enabled if isinstance(enabled, bool) else None,
        "status": str(gate.get("status") or ""),
        "last_error": str(gate.get("last_error") or ""),
    }


def status_summary(status: dict[str, Any] | None) -> dict[str, Any]:
    """Compact, token-free status summary used by JSON output and error details."""
    data = _as_dict(status)
    shared = _as_dict(data.get("shared"))
    virtual_desktop = _as_dict(data.get("virtual_desktop"))
    monitor = _as_dict(data.get("monitor"))
    pending = 0
    if shared.get("pending_request"):
        pending += 1
    if virtual_desktop.get("pending_request"):
        pending += 1
    attached = _vdd_attached(data)
    monitor_running = bool(monitor.get("running")) if "running" in monitor else False
    return {
        "state": str(data.get("state") or ""),
        "shared_sessions": _session_count(shared.get("sessions")),
        "vdd_sessions": _session_count(virtual_desktop.get("sessions")),
        "pending_requests": pending,
        "vdd_attached": bool(attached) if attached is not None else False,
        "monitor_running": monitor_running,
        "vdd_device": _vdd_device_gate(data),
    }


def is_terminal_status(status: dict[str, Any] | None, *, require_stopped: bool = False) -> bool:
    """True when the runtime is fully stopped and no session/share/VDD work remains."""
    data = _as_dict(status)
    state = str(data.get("state") or "")
    if require_stopped:
        if state != "stopped":
            return False
    elif state not in {"stopped", "idle"}:
        return False
    shared = _as_dict(data.get("shared"))
    virtual_desktop = _as_dict(data.get("virtual_desktop"))
    if shared.get("sessions"):
        return False
    if virtual_desktop.get("sessions"):
        return False
    if shared.get("pending_request") or virtual_desktop.get("pending_request"):
        return False
    shared_approval = _as_dict(shared.get("approval"))
    vdd_approval = _as_dict(virtual_desktop.get("approval"))
    if str(shared_approval.get("state") or "") == "approving":
        return False
    if str(vdd_approval.get("state") or "") == "approving":
        return False
    # In "monitor" lifecycle mode the virtual display must be detached and, when the
    # VDD PnP device gate is active through the helper, the device must be disabled too.
    # topology / off / topology-fallback modes have no device to wait for.
    if _vdd_lifecycle_mode(data) == "monitor":
        attached = _vdd_attached(data)
        if attached is not None and attached is not False:
            return False
        device = _vdd_device_gate(data)
        if (
            isinstance(device, dict)
            and device.get("gate_mode") == "helper"
            and device.get("helper_online")
            and device.get("disabled") is False
        ):
            return False
    monitor = _as_dict(data.get("monitor"))
    if "running" in monitor and bool(monitor.get("running")):
        return False
    return True


def is_already_stopped(status: dict[str, Any] | None) -> bool:
    """Idempotency pre-check: only an explicitly stopped, fully cleaned runtime."""
    return is_terminal_status(status, require_stopped=True)


def wait_until_stopped(
    control_url: str,
    token: str,
    timeout: float,
    *,
    poll_interval: float = 0.2,
) -> dict[str, Any]:
    """Poll /api/status until the terminal state or timeout (SHUTDOWN_TIMEOUT, exit 3)."""
    try:
        timeout_value = max(0.0, float(timeout))
    except Exception:
        timeout_value = 30.0
    try:
        interval = max(0.01, float(poll_interval))
    except Exception:
        interval = 0.2
    deadline = time.monotonic() + timeout_value
    last_status: dict[str, Any] | None = None
    last_error: str | None = None
    while True:
        remaining = deadline - time.monotonic()
        request_timeout = max(0.05, min(max(remaining, 0.05), 5.0))
        try:
            status = http_get_status(control_url, token, request_timeout)
        except ControlError as exc:
            if exc.code in {"AUTH_FAILED", "INVALID_URL"}:
                raise
            last_error = exc.message
        else:
            last_status = status
            last_error = None
            if is_terminal_status(status):
                return status
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(interval, remaining))
    details = status_summary(last_status)
    if last_status is None:
        details["error"] = last_error or "control status unavailable"
    elif last_error:
        details["last_error"] = last_error
    message = f"Timed out after {timeout_value:g}s waiting for the IsolCUA runtime to stop"
    if last_status is not None:
        message += (
            f" (state={details.get('state')}, shared={details.get('shared_sessions')}, "
            f"vdd_sessions={details.get('vdd_sessions')}, pending={details.get('pending_requests')})"
        )
    raise ControlError(
        "SHUTDOWN_TIMEOUT",
        redact(message, token),
        exit_code=EXIT_SHUTDOWN_TIMEOUT,
        details=details,
    )
