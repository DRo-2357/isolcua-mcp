"""Win32 named-pipe transport built on pywin32 (blocking byte mode).

A Windows synchronous (non-overlapped) pipe handle serializes concurrent I/O,
so a reader thread permanently blocked in ReadFile would also block WriteFile
on the same handle. Each direction therefore uses its own one-way pipe:
  - controller -> worker ("c2w"): controller writes, worker reads
  - worker -> controller ("w2c"): worker writes, controller reads
"""

from __future__ import annotations

import ctypes
import threading
import time
from typing import Any

import pywintypes
import win32con
import win32file
import win32pipe

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel32.CancelIoEx.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
_kernel32.CancelIoEx.restype = ctypes.c_bool


def _cancel_io(handle: Any) -> None:
    try:
        _kernel32.CancelIoEx(int(handle), None)
    except Exception:
        pass

from windows_mcp_isolated.bridge.protocol import (
    KIND_BINARY,
    KIND_JSON,
    ProtocolError,
    decode_binary_payload,
    decode_header,
    decode_json_payload,
    encode_binary_frame,
    encode_json_frame,
)

PIPE_BUFFER_SIZE = 64 * 1024
ERROR_PIPE_CONNECTED = 535


def make_pipe_names(controller_pid: int, session_id: str) -> tuple[str, str]:
    """Return (controller_to_worker_pipe, worker_to_controller_pipe)."""
    base = rf"\\.\pipe\wm-isolated-{controller_pid}-{session_id}"
    return base + "-c2w", base + "-w2c"


def make_frame_pipe_name(controller_pid: int, session_id: str) -> str:
    """Return the dedicated worker -> controller preview frame pipe."""
    return rf"\\.\pipe\wm-isolated-{controller_pid}-{session_id}-frames"


def _write_all(handle: Any, data: bytes) -> None:
    view = memoryview(data)
    while view:
        try:
            written = win32file.WriteFile(handle, bytes(view))
        except pywintypes.error:
            raise
        if isinstance(written, tuple):
            written = written[1]
        if not written:
            raise ProtocolError("Pipe write returned zero bytes")
        view = view[written:]


def _read_exact(handle: Any, size: int) -> bytes:
    chunks: list[bytes] = []
    remaining = size
    while remaining > 0:
        try:
            _, chunk = win32file.ReadFile(handle, remaining)
        except pywintypes.error:
            raise
        if not chunk:
            raise EOFError("Pipe closed")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


class PipeTransport:
    """Framed JSON/binary messaging over one handle, or separate read/write handles."""

    def __init__(self, read_handle: Any, write_handle: Any | None = None, *, name: str | None = None) -> None:
        self._read_handle = read_handle
        self._write_handle = write_handle if write_handle is not None else read_handle
        self.name = name
        self._write_lock = threading.Lock()
        self._close_lock = threading.Lock()
        self._closed = False

    def _ensure_open(self) -> None:
        if self._closed:
            raise EOFError("Pipe transport is closed")

    def send_raw(self, data: bytes) -> None:
        with self._write_lock:
            self._ensure_open()
            _write_all(self._write_handle, data)

    def send_json(self, message: dict[str, Any]) -> None:
        self.send_raw(encode_json_frame(message))

    def send_binary(self, meta: dict[str, Any], data: bytes) -> None:
        self.send_raw(encode_binary_frame(meta, data))

    def recv_message(self) -> tuple[int, Any]:
        """Return (KIND_JSON, dict) or (KIND_BINARY, (meta, bytes))."""
        self._ensure_open()
        header = _read_exact(self._read_handle, 5)
        length, kind = decode_header(header)
        if length < 0:
            raise ProtocolError("Negative frame length")
        if length > 40 * 1024 * 1024:
            raise ProtocolError(f"Frame too large: {length}")
        payload = _read_exact(self._read_handle, length) if length else b""
        if kind == KIND_JSON:
            return KIND_JSON, decode_json_payload(payload)
        if kind == KIND_BINARY:
            return KIND_BINARY, decode_binary_payload(payload)
        raise ProtocolError(f"Unknown frame kind: {kind}")

    def close(self) -> None:
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
            rhandle = self._read_handle
            whandle = self._write_handle
            self._read_handle = None
            self._write_handle = None
        handles = []
        for h in (rhandle, whandle):
            if h is not None and not any(h is existing for existing in handles):
                handles.append(h)
        for handle in handles:
            try:
                _cancel_io(handle)
            except Exception:
                pass
        for handle in handles:
            try:
                win32file.CloseHandle(handle)
            except Exception:
                pass


class PipeServer:
    """One-client named pipe server built from a single pipe handle."""

    def __init__(self, name: str) -> None:
        self.name = name
        self._handle: Any = win32pipe.CreateNamedPipe(
            name,
            win32pipe.PIPE_ACCESS_DUPLEX,
            win32pipe.PIPE_TYPE_BYTE | win32pipe.PIPE_READMODE_BYTE | win32pipe.PIPE_WAIT,
            1,
            PIPE_BUFFER_SIZE,
            PIPE_BUFFER_SIZE,
            0,
            None,
        )

    def accept_handle(self, timeout: float) -> Any:
        done = threading.Event()
        errors: list[BaseException] = []

        def _connect() -> None:
            try:
                win32pipe.ConnectNamedPipe(self._handle, None)
            except pywintypes.error as exc:
                if getattr(exc, "winerror", None) != ERROR_PIPE_CONNECTED:
                    errors.append(exc)
            except BaseException as exc:  # pragma: no cover - defensive
                errors.append(exc)
            finally:
                done.set()

        thread = threading.Thread(target=_connect, name="wm-isolated-pipe-accept", daemon=True)
        thread.start()
        if not done.wait(timeout):
            self.close()
            thread.join(timeout=2.0)
            raise TimeoutError(f"Timed out waiting for worker to connect to {self.name}")
        if errors:
            self.close()
            raise errors[0]
        handle, self._handle = self._handle, None
        return handle

    def accept(self, timeout: float) -> PipeTransport:
        handle = self.accept_handle(timeout)
        return PipeTransport(handle, handle, name=self.name)

    def close(self) -> None:
        handle, self._handle = self._handle, None
        if handle is not None:
            try:
                win32file.CloseHandle(handle)
            except Exception:
                pass


def connect_handle(name: str, timeout: float = 10.0) -> Any:
    """Worker side: connect to one pipe and return the raw handle."""
    deadline = time.monotonic() + timeout
    last_error: BaseException | None = None
    while time.monotonic() < deadline:
        try:
            return win32file.CreateFile(
                name,
                win32con.GENERIC_READ | win32con.GENERIC_WRITE,
                0,
                None,
                win32con.OPEN_EXISTING,
                0,
                None,
            )
        except pywintypes.error as exc:
            last_error = exc
            time.sleep(0.05)
    raise TimeoutError(f"Could not connect to pipe {name}: {last_error}")


def connect_pipe(name: str, timeout: float = 10.0) -> PipeTransport:
    """Connect using a single duplex handle (useful for simple one-way tests)."""
    handle = connect_handle(name, timeout)
    return PipeTransport(handle, handle, name=name)


def connect_worker_pipes(read_pipe: str, write_pipe: str, timeout: float = 10.0) -> PipeTransport:
    """Worker side: read from c2w pipe, write to w2c pipe."""
    # Connect read pipe first to match controller accept order.
    read_handle = connect_handle(read_pipe, timeout)
    write_handle = connect_handle(write_pipe, timeout)
    return PipeTransport(read_handle, write_handle, name=f"{read_pipe}|{write_pipe}")
