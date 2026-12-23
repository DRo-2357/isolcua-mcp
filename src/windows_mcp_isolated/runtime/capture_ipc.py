"""IPC between the worker and the capture helper process.

Every ``PrintWindow`` call runs inside a separate helper process so an
unresponsive window can never block the worker: the helper is killed and
respawned instead of leaking a thread that is stuck in a foreign call.

Two channels are used:

* **control** — a pair of one-way named pipes carrying small JSON frames
  (reuses :mod:`windows_mcp_isolated.bridge.pipe`); the worker drives it with
  :class:`windows_mcp_isolated.bridge.rpc.RpcClient`.
* **bitmaps** — a pagefile-backed file-mapping object. The helper creates the
  DIB *directly on the shared section* (``CreateDIBSection`` with ``hSection``),
  so ``PrintWindow`` writes pixels the worker can read without any copy. When
  that is unavailable it falls back to a private DIB plus one ``memmove`` into
  the mapped view; the protocol is identical either way.
"""

from __future__ import annotations

import ctypes
from typing import Any
from ctypes import wintypes

from windows_mcp_isolated.runtime import desktop_api as api

HELPER_PROTOCOL = 1

PAGE_READWRITE = 0x04
FILE_MAP_ALL_ACCESS = 0x000F001F
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

# Windows allocation granularity; slot offsets are aligned to it so a DIB can be
# created at any slot boundary.
SLOT_ALIGN = 64 * 1024
DEFAULT_SLOTS = 2

_kernel32 = api.kernel32
_user32 = api.user32

_kernel32.CreateFileMappingW.argtypes = [
    wintypes.HANDLE,
    ctypes.c_void_p,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.LPCWSTR,
]
_kernel32.CreateFileMappingW.restype = wintypes.HANDLE
_kernel32.OpenFileMappingW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
_kernel32.OpenFileMappingW.restype = wintypes.HANDLE
_kernel32.MapViewOfFile.argtypes = [
    wintypes.HANDLE,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.DWORD,
    ctypes.c_size_t,
]
_kernel32.MapViewOfFile.restype = ctypes.c_void_p
_kernel32.UnmapViewOfFile.argtypes = [ctypes.c_void_p]
_kernel32.UnmapViewOfFile.restype = wintypes.BOOL

_user32.IsHungAppWindow.argtypes = [wintypes.HWND]
_user32.IsHungAppWindow.restype = wintypes.BOOL


def make_helper_pipe_names(worker_pid: int, token: str) -> tuple[str, str]:
    """Return (worker_to_helper, helper_to_worker) pipe names."""
    base = rf"\\.\pipe\wm-isolated-cap-{int(worker_pid)}-{token}"
    return base + "-c2h", base + "-h2c"


def make_shm_name(worker_pid: int, token: str) -> str:
    """Return the session-local shared-memory object name."""
    return rf"Local\wmis-cap-{int(worker_pid)}-{token}"


def align_up(value: int, granularity: int = SLOT_ALIGN) -> int:
    return ((int(value) + granularity - 1) // granularity) * granularity


def slot_offset(slot: int, slot_bytes: int) -> int:
    return int(slot) * align_up(int(slot_bytes))


def region_bytes(slot_bytes: int, slots: int = DEFAULT_SLOTS) -> int:
    return align_up(int(slot_bytes)) * max(1, int(slots))


def is_hung_window(hwnd: int) -> bool:
    """True when the window's thread is not processing messages (no message is sent)."""
    if not hwnd:
        return False
    try:
        return bool(_user32.IsHungAppWindow(wintypes.HWND(int(hwnd))))
    except Exception:
        return False


class SharedRegion:
    """A named file-mapping object mapped into the current process."""

    def __init__(self, handle: int, base: int, size: int, *, owner: bool) -> None:
        self._handle = int(handle)
        self._base = int(base)
        self.size = int(size)
        self.owner = bool(owner)

    # ------------------------------------------------------------------
    @classmethod
    def create(cls, name: str, size: int) -> "SharedRegion":
        handle = _kernel32.CreateFileMappingW(
            wintypes.HANDLE(INVALID_HANDLE_VALUE),
            None,
            PAGE_READWRITE,
            0,
            int(size),
            name,
        )
        if not handle:
            raise OSError(f"CreateFileMappingW({name}) failed: {api.win_error()}")
        base = _kernel32.MapViewOfFile(handle, FILE_MAP_ALL_ACCESS, 0, 0, int(size))
        if not base:
            error = api.win_error()
            _kernel32.CloseHandle(wintypes.HANDLE(handle))
            raise OSError(f"MapViewOfFile({name}) failed: {error}")
        return cls(int(handle), int(base), int(size), owner=True)

    @classmethod
    def open(cls, name: str, size: int) -> "SharedRegion":
        handle = _kernel32.OpenFileMappingW(FILE_MAP_ALL_ACCESS, False, name)
        if not handle:
            raise OSError(f"OpenFileMappingW({name}) failed: {api.win_error()}")
        base = _kernel32.MapViewOfFile(handle, FILE_MAP_ALL_ACCESS, 0, 0, int(size))
        if not base:
            error = api.win_error()
            _kernel32.CloseHandle(wintypes.HANDLE(handle))
            raise OSError(f"MapViewOfFile({name}) failed: {error}")
        return cls(int(handle), int(base), int(size), owner=False)

    # ------------------------------------------------------------------
    @property
    def base(self) -> int:
        return self._base

    @property
    def handle(self) -> int:
        return self._handle

    def ctypes_view(self, offset: int, size: int) -> Any:
        """Return a writable ctypes array over ``[offset, offset+size)`` of the region."""
        if offset < 0 or size <= 0 or offset + size > self.size:
            raise ValueError(f"shared region slice out of range: offset={offset} size={size} total={self.size}")
        return (ctypes.c_uint8 * int(size)).from_address(self._base + int(offset))

    def close(self) -> None:
        if self._base:
            try:
                _kernel32.UnmapViewOfFile(ctypes.c_void_p(self._base))
            except Exception:
                pass
            self._base = 0
        if self._handle:
            try:
                _kernel32.CloseHandle(wintypes.HANDLE(self._handle))
            except Exception:
                pass
            self._handle = 0


__all__ = [
    "DEFAULT_SLOTS",
    "HELPER_PROTOCOL",
    "SharedRegion",
    "align_up",
    "is_hung_window",
    "make_helper_pipe_names",
    "make_shm_name",
    "region_bytes",
    "slot_offset",
]
