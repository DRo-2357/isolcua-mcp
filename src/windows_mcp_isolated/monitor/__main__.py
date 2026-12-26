"""Entry point for the standalone PySide6 monitor window."""

from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import QApplication

from windows_mcp_isolated.monitor.app import MonitorWindow
from windows_mcp_isolated.monitor.client import PreviewClient

logger = logging.getLogger("wmis.monitor")


def _configure_logging(runtime_dir: str, port: int) -> Path:
    root = Path(runtime_dir).expanduser()
    if not root.is_absolute():
        root = (Path.cwd() / root).resolve()
    log_dir = root / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"monitor-{port}.log"
    logging.basicConfig(
        filename=str(log_path),
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        encoding="utf-8",
    )
    return log_path


def _notify_existing(server_name: str) -> bool:
    socket = QLocalSocket()
    socket.connectToServer(server_name)
    if not socket.waitForConnected(250):
        return False
    socket.write(b"show")
    socket.flush()
    socket.waitForBytesWritten(300)
    socket.disconnectFromServer()
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="windows_mcp_isolated.monitor")
    parser.add_argument("--port", type=int, default=int(os.environ.get("WMIS_MONITOR_PORT", "0") or "0"))
    parser.add_argument("--token", default=os.environ.get("WMIS_MONITOR_TOKEN", ""))
    parser.add_argument("--debug", action="store_true", default=os.environ.get("WMIS_MONITOR_DEBUG", "0").lower() in {"1", "true", "yes", "on"})
    args = parser.parse_args(argv)

    runtime_dir = os.environ.get("WMIS_RUNTIME_DIR", ".runtime")
    log_path = _configure_logging(runtime_dir, int(args.port))

    def _exception_hook(exc_type, exc, tb) -> None:
        logger.error("unhandled monitor exception", exc_info=(exc_type, exc, tb))

    sys.excepthook = _exception_hook

    if not args.port or not args.token:
        logger.error("monitor requires --port and --token (or WMIS_MONITOR_PORT/WMIS_MONITOR_TOKEN)")
        return 2

    app = QApplication(sys.argv[:1])
    app.setApplicationName("IsolCUA Monitor")
    app.setOrganizationName("IsolCUA")
    app.setQuitOnLastWindowClosed(False)

    server_name = f"wmis-monitor-{args.port}"
    if _notify_existing(server_name):
        return 0

    local_server = QLocalServer()
    QLocalServer.removeServer(server_name)
    local_server.listen(server_name)

    client = PreviewClient(int(args.port), str(args.token))
    window = MonitorWindow(client, debug=bool(args.debug), runtime_dir=runtime_dir)

    def _on_new_connection() -> None:
        while local_server.hasPendingConnections():
            conn = local_server.nextPendingConnection()
            if conn is None:
                continue
            conn.waitForReadyRead(150)
            conn.readAll()
            conn.disconnectFromServer()
            window.show_monitor()

    local_server.newConnection.connect(_on_new_connection)

    def _cleanup() -> None:
        try:
            local_server.close()
            QLocalServer.removeServer(server_name)
        except Exception:
            pass

    app.aboutToQuit.connect(_cleanup)
    window.show()
    client.start()
    logger.info("monitor window started port=%s debug=%s log=%s", args.port, args.debug, log_path)
    try:
        return int(app.exec())
    finally:
        # Local fallback: if the controller/preview server crashed or never detached the
        # virtual display, the monitor process removes it (and disables the VDD PnP device
        # through the restricted helper when gate mode is active) when it exits.  It never
        # self-elevates; detach() also refuses while the VDD journal has unresolved restore
        # failures so retryable sessions keep their virtual display.  On a normal tray Exit
        # the server already detached/disabled first.
        _detach_vdd_on_exit(runtime_dir)


def _detach_vdd_on_exit(runtime_dir: str) -> None:
    try:
        import dataclasses

        from windows_mcp_isolated.config import Settings
        from windows_mcp_isolated.controller.display_lifecycle import VddTopologyController

        settings = Settings.from_env()
        root = Path(runtime_dir).expanduser()
        if not root.is_absolute():
            root = (Path.cwd() / root).resolve()
        settings = dataclasses.replace(settings, runtime_dir=root)
        controller = VddTopologyController(settings)
        if controller.managed:
            controller.detach()
    except Exception as exc:  # noqa: BLE001
        logger.warning("VDD detach on monitor exit failed: %s", exc)


if __name__ == "__main__":
    raise SystemExit(main())
