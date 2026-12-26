"""CLI entry point for IsolCUA (isolcua-mcp)."""

from __future__ import annotations

import dataclasses
import json
import logging
import math
import os
import platform
import sys
import time
from enum import Enum
from pathlib import Path

import click

from windows_mcp_isolated import UPSTREAM_BASELINE, __version__, cli_control
from windows_mcp_isolated.config import Settings
from windows_mcp_isolated.controller.session import IsolationSession, get_session
from windows_mcp_isolated.server import build_server


class Transport(str, Enum):
    STDIO = "stdio"
    SSE = "sse"
    STREAMABLE_HTTP = "streamable-http"

    def __str__(self) -> str:
        return self.value


def _configure_logging(level: str) -> None:
    numeric = getattr(logging, level.upper(), logging.INFO)
    logging.basicConfig(
        level=numeric,
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


@click.group(invoke_without_command=True)
@click.option("--version", is_flag=True, help="Show the version and exit.")
@click.pass_context
def main(ctx: click.Context, version: bool) -> None:
    """Independent MCP server for a hidden AI-only Windows desktop."""
    if version:
        click.echo(f"isolcua-mcp {__version__}")
        return
    if ctx.invoked_subcommand is None:
        click.echo(ctx.get_help())


@main.command()
@click.option(
    "--transport",
    type=click.Choice([item.value for item in Transport]),
    default=Transport.STDIO.value,
    show_default=True,
    help="MCP transport layer.",
)
@click.option(
    "--host",
    default="127.0.0.1",
    show_default=True,
    help="Host for SSE / Streamable HTTP transports.",
)
@click.option(
    "--port",
    default=8000,
    type=int,
    show_default=True,
    help="Port for SSE / Streamable HTTP transports.",
)
@click.option("--no-preview", is_flag=True, help="Disable the localhost preview server.")
@click.option("--preview-port", type=int, default=None, help="Preview port (default: WMIS_PREVIEW_PORT or random).")
def serve(transport: str, host: str, port: int, no_preview: bool, preview_port: int | None) -> None:
    """Run the MCP server."""
    settings = Settings.from_env()
    if no_preview:
        settings = dataclasses.replace(settings, preview=False)
    if preview_port is not None:
        settings = dataclasses.replace(settings, preview_port=int(preview_port))
    _configure_logging(settings.log_level)
    session = get_session(settings, replace=True)
    preview = None
    if settings.preview:
        from windows_mcp_isolated.preview.server import start_preview_server

        try:
            preview = start_preview_server(session, settings)
        except Exception as exc:
            print(f"[isolcua-mcp] Preview failed to start: {exc}", file=sys.stderr, flush=True)
    try:
        mcp = build_server()
        if transport == Transport.STDIO.value:
            mcp.run(transport=transport, show_banner=False)
        else:
            mcp.run(
                transport=transport,
                host=host,
                port=port,
                show_banner=False,
            )
    finally:
        if preview is not None:
            from windows_mcp_isolated.preview.server import stop_preview_server

            try:
                stop_preview_server()
            except Exception:
                pass
        try:
            session.stop()
        except Exception:
            pass


def _bool_text(value: object) -> str:
    return "true" if bool(value) else "false"


def _emit_shutdown_result(as_json: bool, payload: dict[str, object], text: str, exit_code: int, token: str = "") -> None:
    if as_json:
        serialized = json.dumps(payload, ensure_ascii=False)
        click.echo(cli_control.redact(serialized, token))
    else:
        click.echo(cli_control.redact(text, token))
    raise SystemExit(int(exit_code))


@main.command()
@click.option(
    "--timeout",
    type=float,
    default=None,
    help="Total timeout in seconds (default: WMIS_CLI_SHUTDOWN_TIMEOUT or 30).",
)
@click.option(
    "--no-wait",
    is_flag=True,
    help="Send the stop request and return immediately without waiting for the terminal state.",
)
@click.option("--json", "as_json", is_flag=True, help="Output machine-readable JSON.")
def shutdown(timeout: float | None, no_wait: bool, as_json: bool) -> None:
    """Stop the IsolCUA runtime (same cleanup as tray Exit).

    Stops the hidden-desktop worker, releases shared and virtual-desktop (VDD) sessions,
    restores migrated windows, detaches the virtual display and lets the monitor exit.
    Does NOT terminate the OpenCode-managed `isolcua-mcp serve` process (不终止 MCP 服务进程).
    """
    started = time.perf_counter()
    settings = Settings.from_env()
    token = ""
    last_summary: dict[str, object] | None = None

    if timeout is None:
        raw_timeout = os.environ.get("WMIS_CLI_SHUTDOWN_TIMEOUT")
        try:
            timeout = float(raw_timeout) if raw_timeout and raw_timeout.strip() else 30.0
        except ValueError:
            timeout = 30.0
    timeout = float(timeout)
    if not math.isfinite(timeout) or timeout <= 0:
        message = "--timeout must be a positive number of seconds"
        payload: dict[str, object] = {"ok": False, "command": "shutdown", "code": "INVALID_TIMEOUT", "error": message}
        _emit_shutdown_result(as_json, payload, f"error: INVALID_TIMEOUT: {message}", 2)

    def elapsed_ms() -> float:
        return round((time.perf_counter() - started) * 1000.0, 1)

    def emit_success(status: dict[str, object], *, already_stopped: bool, waited: bool) -> None:
        summary = cli_control.status_summary(status)
        payload: dict[str, object] = {
            "ok": True,
            "command": "shutdown",
            "already_stopped": bool(already_stopped),
            "waited": bool(waited),
            "state": summary["state"],
            "shared_sessions": summary["shared_sessions"],
            "vdd_sessions": summary["vdd_sessions"],
            "pending_requests": summary["pending_requests"],
            "vdd_attached": summary["vdd_attached"],
            "monitor_running": summary["monitor_running"],
            "device": summary.get("vdd_device"),
            "mcp_service": "running (not terminated)",
            "elapsed_ms": elapsed_ms(),
        }
        details = (
            f"state={summary['state']}, shared={summary['shared_sessions']}, "
            f"vdd_sessions={summary['vdd_sessions']}, vdd_attached={_bool_text(summary['vdd_attached'])}"
        )
        device_info = summary.get("vdd_device")
        if (
            isinstance(device_info, dict)
            and device_info.get("gate_mode") == "helper"
            and device_info.get("helper_online")
            and isinstance(device_info.get("disabled"), bool)
        ):
            details += f", vdd_device={'disabled' if device_info['disabled'] else 'enabled'}"
        if already_stopped:
            text = f"IsolCUA runtime already stopped ({details}). MCP service remains running."
        elif not waited:
            text = f"IsolCUA stop requested ({details}); not waiting for terminal state. MCP service remains running."
        else:
            text = f"IsolCUA runtime stopped ({details}). MCP service remains running."
        _emit_shutdown_result(as_json, payload, text, 0, token)

    try:
        control_url, token = cli_control.read_control_target(settings.runtime_dir)
        initial_status = cli_control.http_get_status(control_url, token, timeout)
        last_summary = cli_control.status_summary(initial_status)
        if cli_control.is_already_stopped(initial_status):
            emit_success(initial_status, already_stopped=True, waited=False)
        remaining = timeout - (time.perf_counter() - started)
        response = cli_control.http_post_control(
            control_url,
            token,
            {"action": "stop", "source": "cli"},
            max(0.05, remaining),
            headers={"X-IsolCUA-Source": "cli"},
        )
        post_status = response.get("status") if isinstance(response, dict) else None
        if isinstance(post_status, dict):
            last_summary = cli_control.status_summary(post_status)
        if no_wait:
            emit_success(post_status if isinstance(post_status, dict) else initial_status, already_stopped=False, waited=False)
        remaining = timeout - (time.perf_counter() - started)
        final_status = cli_control.wait_until_stopped(control_url, token, max(0.0, remaining))
        emit_success(final_status, already_stopped=False, waited=True)
    except cli_control.ControlError as exc:
        message = cli_control.redact(str(exc), token)
        status_out = last_summary
        if exc.code == "SHUTDOWN_TIMEOUT" and exc.details:
            status_out = dict(exc.details)
        elif status_out is None and exc.details:
            status_out = dict(exc.details)
        payload = {"ok": False, "command": "shutdown", "code": exc.code, "error": message}
        if status_out is not None:
            payload["status"] = status_out
        _emit_shutdown_result(as_json, payload, f"error: {exc.code}: {message}", exc.exit_code, token)
    except Exception as exc:
        message = cli_control.redact(f"{type(exc).__name__}: {exc}", token)
        payload = {"ok": False, "command": "shutdown", "code": "CONTROL_UNAVAILABLE", "error": message}
        if last_summary is not None:
            payload["status"] = last_summary
        _emit_shutdown_result(as_json, payload, f"error: CONTROL_UNAVAILABLE: {message}", 2, token)


@main.command()
@click.option("--probe", is_flag=True, help="Start a hidden-desktop worker, compose one frame, and write .runtime/probe.png.")
@click.option(
    "--vdd-attach-probe",
    is_flag=True,
    help="Temporarily detach/attach the MttVDD virtual display to verify the topology API, then restore the original state.",
)
def doctor(probe: bool, vdd_attach_probe: bool) -> None:
    """Print environment diagnostics; --probe verifies the hidden-desktop runtime."""
    settings = Settings.from_env()
    base: dict[str, object] = {
        "server": "isolcua-mcp",
        "version": __version__,
        "upstream_baseline": UPSTREAM_BASELINE,
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "settings": {
            "preview": settings.preview,
            "preview_port": settings.preview_port,
            "preview_fps": settings.preview_fps,
            "screenshot_scale": settings.screenshot_scale,
            "max_image_size": list(settings.max_image_size),
            "browser_cdp": settings.browser_cdp,
            "vdd_mode": settings.vdd_mode,
            "vdd_lifecycle": settings.vdd_lifecycle,
            "vdd_device_gate": settings.vdd_device_gate,
            "vdd_device_enable_timeout": settings.vdd_device_enable_timeout,
            "vdd_device_require_child": settings.vdd_device_require_child,
            "runtime_dir": str(settings.runtime_dir),
        },
    }
    try:
        from windows_mcp_isolated.controller.display_lifecycle import VddTopologyController
        from windows_mcp_isolated.controller.vdd_device import PowerShellBackend, VddDeviceGate
        from windows_mcp_isolated.controller.virtual_display import probe_virtual_display

        probe_result = probe_virtual_display(settings)
        device_gate = VddDeviceGate(
            settings,
            status_backend=PowerShellBackend() if settings.vdd_device_gate in {"auto", "helper"} else None,
        )
        controller = VddTopologyController(settings, device_gate=device_gate)
        lifecycle = controller.status()
        probe_result["lifecycle_mode"] = lifecycle.get("lifecycle_mode")
        probe_result["attached"] = lifecycle.get("attached")
        probe_result["attach_supported"] = lifecycle.get("supported")
        probe_result["detach_supported"] = lifecycle.get("detached_supported")
        probe_result["last_error"] = lifecycle.get("last_error")
        probe_result["topology_snapshot"] = lifecycle.get("topology_snapshot")
        probe_result["device_gate"] = lifecycle.get("device_gate")
        probe_result["lifecycle"] = lifecycle
        base["vdd"] = probe_result
        if vdd_attach_probe:
            base["vdd_attach_probe"] = controller.attach_probe_restore()
    except Exception as exc:  # noqa: BLE001
        base["vdd"] = {"available": False, "reason": f"probe_failed: {exc}"}
    try:
        from windows_mcp_isolated.runtime.wgc_capture import probe_wgc

        base["wgc"] = probe_wgc()
    except Exception as exc:  # noqa: BLE001
        base["wgc"] = {"available": False, "error": str(exc)}
    if not probe:
        click.echo(json.dumps({**base, "probe": "not run (pass --probe)"}, ensure_ascii=False, indent=2))
        return
    session = IsolationSession(dataclasses.replace(settings, preview=False, monitor=False))
    try:
        session.start()
        # The probe session is ephemeral and has no monitor window: grant control to itself
        # so the capture path can be exercised end to end.
        session.request_control("doctor probe")
        session.approve_control()
        capture = session.capture_frame(scale=settings.screenshot_scale, max_image_size=settings.max_image_size)
        probe_path = settings.runtime_path / "probe.png"
        probe_path.write_bytes(capture["data"])
        info = session.request("session.info", {}, timeout=settings.step_timeout)
        result = {
            **base,
            "ok": True,
            "status": session.status(),
            "worker": {
                "pid": info.get("pid"),
                "desktop_name": info.get("desktop_name"),
                "desktop_ok": info.get("desktop_ok"),
                "virtual_screen": info.get("virtual_screen"),
                "dpi": info.get("dpi"),
                "windows": info.get("windows"),
            },
            "capture": {
                "width": capture["meta"]["width"],
                "height": capture["meta"]["height"],
                "origin": [capture["meta"]["origin_x"], capture["meta"]["origin_y"]],
                "scale": capture["meta"]["scale"],
                "png_bytes": len(capture["data"]),
                "windows": capture["meta"]["windows"],
                "failed_windows": capture["meta"]["failed_windows"],
                "degraded_windows": capture["meta"].get("degraded_windows"),
                "capture_stats": capture["meta"].get("capture_stats"),
                "timings_ms": capture["meta"].get("timings_ms"),
            },
            "diagnostics": session.preview_diagnostics(),
            "probe_png": str(probe_path),
        }
        click.echo(json.dumps(result, ensure_ascii=False, indent=2))
    except Exception as exc:
        error = exc.to_dict() if hasattr(exc, "to_dict") else {"message": str(exc)}
        click.echo(json.dumps({**base, "ok": False, "error": error}, ensure_ascii=False, indent=2))
        raise SystemExit(1)
    finally:
        try:
            session.stop()
        except Exception:
            pass


if __name__ == "__main__":
    main()
