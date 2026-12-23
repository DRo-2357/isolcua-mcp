"""Create, handshake with, and tear down the hidden-desktop worker process."""

from __future__ import annotations

import os
import secrets
import shutil
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from windows_mcp_isolated import __version__
from windows_mcp_isolated.bridge.frames import FrameChannelReader
from windows_mcp_isolated.bridge.pipe import PipeServer, PipeTransport, make_frame_pipe_name, make_pipe_names
from windows_mcp_isolated.bridge.rpc import RpcClient
from windows_mcp_isolated.config import Settings
from windows_mcp_isolated.errors import WORKER_START_FAILED, WMISError
from windows_mcp_isolated.runtime import desktop_api as api

ENV_WHITELIST = {
    "SYSTEMROOT",
    "WINDIR",
    "SYSTEMDRIVE",
    "PATH",
    "PATHEXT",
    "TEMP",
    "TMP",
    "USERPROFILE",
    "LOCALAPPDATA",
    "APPDATA",
    "PROGRAMDATA",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "COMMONPROGRAMFILES",
    "COMMONPROGRAMFILES(X86)",
    "PUBLIC",
    "HOMEDRIVE",
    "HOMEPATH",
    "USERNAME",
    "COMPUTERNAME",
    "OS",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
    "COMSPEC",
    "SESSIONNAME",
    "ALLUSERSPROFILE",
}


def _project_paths() -> tuple[Path, Path]:
    """Return (project_root, src_dir) for spawning the worker with the right PYTHONPATH."""
    here = Path(__file__).resolve()
    src_dir = here.parents[2]
    if src_dir.name == "src":
        project_root = src_dir.parent
    else:
        # Installed wheel: locate the package root.
        pkg_root = here.parents[1]
        project_root = pkg_root.parent
        src_dir = project_root
    return project_root, src_dir


def _worker_env(src_dir: Path, settings: Settings) -> dict[str, str]:
    env: dict[str, str] = {}
    for key in ENV_WHITELIST:
        value = os.environ.get(key)
        if value is not None:
            env[key] = value
    # Render-pipeline switches must reach the worker (and the capture helper it spawns).
    for key in (
        "WMIS_CAPTURE_HELPER",
        "WMIS_PREVIEW_ADAPTIVE",
        "WMIS_PREVIEW_UNCHANGED_INTERVAL_MS",
        "WMIS_PREVIEW_FPS",
    ):
        value = os.environ.get(key)
        if value is not None:
            env[key] = value
    existing_pythonpath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(src_dir) + (os.pathsep + existing_pythonpath if existing_pythonpath else "")
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["WMIS_SCREENSHOT_SCALE"] = str(settings.screenshot_scale)
    env["WMIS_MAX_IMAGE_SIZE"] = f"{settings.max_image_size[0]}x{settings.max_image_size[1]}"
    env["WMIS_LAUNCH_TIMEOUT"] = str(settings.launch_timeout)
    env["WMIS_BROWSER_CDP"] = settings.browser_cdp
    env["WMIS_UIA_TIMEOUT"] = str(settings.uia_timeout)
    env["WMIS_PREVIEW_JPEG_QUALITY"] = str(settings.preview_jpeg_quality)
    env["WMIS_PREVIEW_MAX_WIDTH"] = str(settings.preview_max_width)
    env["WMIS_LOG_LEVEL"] = settings.log_level
    return env


def _quote_cmd_arg(value: str) -> str:
    if not value:
        return '""'
    if any(c in value for c in ' \t"'):
        return '"' + value.replace('"', '\\"') + '"'
    return value


@dataclass
class WorkerHandle:
    session_id: str
    desktop_name: str
    pipe_name: str
    desktop_handle: int
    job_handle: int
    process_handle: int
    pid: int
    rpc: RpcClient
    hello: dict[str, Any] = field(default_factory=dict)
    runtime_dir: Path | None = None
    job_warning: str | None = None
    started_at: float = field(default_factory=time.monotonic)
    stopped: bool = False
    frame_reader: FrameChannelReader | None = None

    def stop(self, timeout: float = 4.0) -> None:
        if self.stopped:
            return
        self.stopped = True
        try:
            if not self.rpc.is_closed:
                self.rpc.request("session.shutdown", {}, timeout=2.0)
        except Exception:
            pass
        if self.frame_reader is not None:
            try:
                self.frame_reader.close()
            except Exception:
                pass
        try:
            self.rpc.close("session stopped")
        except Exception:
            pass
        # Wait for graceful exit, then force kill.
        if self.process_handle:
            state = api.wait_process(self.process_handle, int(timeout * 1000))
            if state != api.WAIT_OBJECT_0:
                if self.job_handle:
                    api.terminate_job(self.job_handle, 1)
                else:
                    api.terminate_process(self.process_handle, 1)
                api.wait_process(self.process_handle, 1500)
        if self.job_handle:
            # Closing the job kills any children still attached to it.
            try:
                api.terminate_job(self.job_handle, 1)
            except Exception:
                pass
            api.close_handle(self.job_handle)
            self.job_handle = 0
        if self.process_handle:
            api.close_handle(self.process_handle)
            self.process_handle = 0
        if self.desktop_handle:
            api.close_desktop(self.desktop_handle)
            self.desktop_handle = 0
        if self.runtime_dir is not None:
            profiles = self.runtime_dir / "profiles"
            # Browser child processes can release profile file locks shortly after termination.
            for _attempt in range(10):
                if not profiles.is_dir():
                    break
                remaining = list(profiles.glob(f"{self.session_id}-*"))
                if not remaining:
                    break
                for item in remaining:
                    try:
                        if item.is_dir():
                            shutil.rmtree(item, ignore_errors=True)
                        else:
                            item.unlink(missing_ok=True)
                    except Exception:
                        pass
                if not list(profiles.glob(f"{self.session_id}-*")):
                    break
                time.sleep(0.2)


class WorkerManager:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def start(self) -> WorkerHandle:
        settings = self.settings
        project_root, src_dir = _project_paths()
        session_id = secrets.token_hex(4)
        controller_pid = os.getpid()
        desktop_name = f"WmIsolated-{controller_pid}-{session_id}"
        read_pipe, write_pipe = make_pipe_names(controller_pid, session_id)
        frame_channel = os.environ.get("WMIS_FRAME_CHANNEL", "on").strip().lower() not in {
            "0",
            "false",
            "off",
            "no",
            "none",
            "disabled",
        }
        frame_pipe = make_frame_pipe_name(controller_pid, session_id) if frame_channel else ""
        token = secrets.token_hex(16)
        runtime_dir = settings.runtime_path

        read_server: PipeServer | None = None
        write_server: PipeServer | None = None
        frame_server: PipeServer | None = None
        frame_reader: FrameChannelReader | None = None
        desktop_handle = 0
        job_handle = 0
        process_handle = 0
        thread_handle = 0
        rpc: RpcClient | None = None
        job_warning: str | None = None
        try:
            read_server = PipeServer(read_pipe)
            write_server = PipeServer(write_pipe)
            if frame_pipe:
                frame_server = PipeServer(frame_pipe)
            desktop_handle = api.create_hidden_desktop(desktop_name)
            try:
                job_handle = api.create_job_object()
            except Exception as exc:
                job_warning = f"Job Object unavailable: {exc}"
                job_handle = 0

            python_exe = Path(sys.executable).resolve()
            worker_args = [
                str(python_exe),
                "-m",
                "windows_mcp_isolated.runtime.worker",
                "--read-pipe",
                read_pipe,
                "--write-pipe",
                write_pipe,
                "--frame-pipe",
                frame_pipe,
                "--token",
                token,
                "--session-id",
                session_id,
                "--desktop-name",
                desktop_name,
                "--runtime-dir",
                str(runtime_dir),
            ]
            command_line = " ".join(_quote_cmd_arg(part) for part in worker_args)
            env = _worker_env(src_dir, settings)
            process_handle, thread_handle, pid, _tid = api.create_process(
                command_line,
                cwd=str(project_root),
                env=env,
                desktop=desktop_name,
                flags=api.CREATE_NO_WINDOW | api.CREATE_UNICODE_ENVIRONMENT,
                show_hidden=True,
            )
            api.close_handle(thread_handle)
            thread_handle = 0
            if job_handle:
                try:
                    if not api.assign_process_to_job(job_handle, process_handle):
                        job_warning = f"AssignProcessToJobObject failed: {api.win_error().strerror}"
                except Exception as exc:
                    job_warning = f"AssignProcessToJobObject failed: {exc}"

            try:
                # Worker connects read_pipe, then write_pipe, then the frame pipe.
                c2w_handle = read_server.accept_handle(settings.worker_start_timeout)
                w2c_handle = write_server.accept_handle(settings.worker_start_timeout)
                read_server = None
                write_server = None
                transport = PipeTransport(w2c_handle, c2w_handle, name=f"{read_pipe}|{write_pipe}")
                if frame_server is not None:
                    frame_handle = frame_server.accept_handle(settings.worker_start_timeout)
                    frame_server = None
                    frame_reader = FrameChannelReader(
                        PipeTransport(frame_handle, frame_handle, name=frame_pipe),
                        name=frame_pipe,
                    )
            except Exception as exc:
                raise WMISError(
                    WORKER_START_FAILED,
                    f"Worker did not connect to the controller pipes within {settings.worker_start_timeout:.1f}s: {exc}",
                    details={"pid": pid, "desktop": desktop_name},
                ) from exc

            rpc = RpcClient(transport)
            hello = rpc.wait_hello(settings.worker_start_timeout)
            if hello.get("error"):
                raise WMISError(WORKER_START_FAILED, f"Worker initialization error: {hello['error']}")
            if hello.get("token") != token:
                raise WMISError(WORKER_START_FAILED, "Worker handshake token mismatch")
            if hello.get("protocol") != 1:
                raise WMISError(WORKER_START_FAILED, f"Unsupported worker protocol: {hello.get('protocol')!r}")
            if not hello.get("desktop_ok") or str(hello.get("desktop_name", "")).lower() != desktop_name.lower():
                raise WMISError(
                    WORKER_START_FAILED,
                    "Worker is not running on the expected hidden desktop.",
                    details={"expected": desktop_name, "actual": hello.get("desktop_name")},
                )
            actual_pid = int(hello.get("pid") or pid)
            handle = WorkerHandle(
                session_id=session_id,
                desktop_name=desktop_name,
                pipe_name=f"{read_pipe}|{write_pipe}",
                desktop_handle=desktop_handle,
                job_handle=job_handle,
                process_handle=process_handle,
                pid=actual_pid,
                rpc=rpc,
                hello=hello,
                runtime_dir=runtime_dir,
                job_warning=job_warning,
                frame_reader=frame_reader,
            )
            return handle
        except Exception as exc:
            if frame_reader is not None:
                try:
                    frame_reader.close()
                except Exception:
                    pass
            if rpc is not None:
                try:
                    rpc.close("worker start failed")
                except Exception:
                    pass
            for server in (read_server, write_server, frame_server):
                if server is not None:
                    try:
                        server.close()
                    except Exception:
                        pass
            if process_handle:
                if job_handle:
                    api.terminate_job(job_handle, 1)
                else:
                    api.terminate_process(process_handle, 1)
                api.close_handle(process_handle)
            if thread_handle:
                api.close_handle(thread_handle)
            if job_handle:
                api.close_handle(job_handle)
            if desktop_handle:
                api.close_desktop(desktop_handle)
            if isinstance(exc, WMISError):
                raise
            raise WMISError(WORKER_START_FAILED, f"Failed to start hidden-desktop worker: {exc}") from exc
