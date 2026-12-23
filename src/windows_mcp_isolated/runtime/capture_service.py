"""Worker-side capture service: drives the capture helper process.

Responsibilities:

* spawn / supervise / kill / respawn the helper (hidden desktop, same job);
* own the shared-memory region and hand out zero-copy BGRA views of a slot;
* pre-flight hung windows with ``IsHungAppWindow`` (no message is sent);
* bound every ``PrintWindow`` with a deadline — on timeout the helper is killed
  and the window is quarantined with exponential backoff instead of blocking;
* keep counters for :mod:`windows_mcp_isolated.runtime.diagnostics`.

The returned numpy view points straight at the shared-memory slot, so the caller
must consume it (resize / copy) before issuing the next :meth:`capture` call.
"""

from __future__ import annotations

import logging
import os
import secrets
import sys
import threading
import time
from pathlib import Path
from typing import Any

from windows_mcp_isolated.bridge.pipe import PipeServer, PipeTransport
from windows_mcp_isolated.bridge.rpc import RpcClient
from windows_mcp_isolated.errors import CAPTURE_UNAVAILABLE, IPC_TIMEOUT, WMISError
from windows_mcp_isolated.runtime import capture_ipc as ipc
from windows_mcp_isolated.runtime import desktop_api as api

logger = logging.getLogger("wmis.capture_service")

QUARANTINE_INITIAL_S = 0.5
QUARANTINE_MAX_S = 8.0
HELPER_START_TIMEOUT_S = 8.0
SLOT_HEADROOM = 1.5
# Upper bound for one shared-memory slot; larger windows are reported instead of
# committing hundreds of megabytes of pagefile.
MAX_SLOT_BYTES = 128 * 1024 * 1024


class CaptureOutcome:
    """Result of one capture attempt."""

    __slots__ = ("ok", "reason", "view", "width", "height", "took_ms", "on_section", "rect")

    def __init__(
        self,
        ok: bool,
        reason: str = "",
        view: Any = None,
        width: int = 0,
        height: int = 0,
        took_ms: float = 0.0,
        on_section: bool = False,
        rect: dict[str, int] | None = None,
    ) -> None:
        self.ok = bool(ok)
        self.reason = str(reason)
        self.view = view
        self.width = int(width)
        self.height = int(height)
        self.took_ms = float(took_ms)
        self.on_section = bool(on_section)
        self.rect = rect

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<CaptureOutcome ok={self.ok} reason={self.reason!r} {self.width}x{self.height}>"


class CaptureService:
    def __init__(
        self,
        *,
        desktop_name: str,
        runtime_dir: Path,
        session_id: str,
        diag: Any = None,
        enabled: bool = True,
        slots: int = ipc.DEFAULT_SLOTS,
    ) -> None:
        self.desktop_name = str(desktop_name)
        self.runtime_dir = Path(runtime_dir)
        self.session_id = str(session_id)
        self.diag = diag
        self.enabled = bool(enabled)
        self.slots = max(1, int(slots))
        self._token = secrets.token_hex(8)
        self._lock = threading.RLock()
        self._spawn_lock = threading.Lock()
        self._region: ipc.SharedRegion | None = None
        self._slot_bytes = 0
        self._rpc: RpcClient | None = None
        self._process_handle = 0
        self._helper_pid = 0
        self._next_slot = 0
        self._quarantine: dict[int, dict[str, Any]] = {}
        self._spawn_failures = 0
        self._spawn_blocked_until = 0.0
        self._spawning = False
        self._closed = False
        self._dib_on_section = False
        self._last_error: str | None = None
        # Window queries (IsWindow / IsHungAppWindow) are only meaningful from the
        # desktop that owns the windows; when the service runs elsewhere (tests,
        # tooling) the helper decides instead.
        try:
            self._same_desktop = api.get_current_desktop_name().lower() == self.desktop_name.lower()
        except Exception:
            self._same_desktop = False

    # ------------------------------------------------------------------
    # Diagnostics helpers
    # ------------------------------------------------------------------
    def _inc(self, name: str, value: int = 1) -> None:
        if self.diag is not None:
            try:
                self.diag.inc(name, value)
            except Exception:
                pass

    def _set(self, name: str, value: Any) -> None:
        if self.diag is not None:
            try:
                self.diag.set(name, value)
            except Exception:
                pass

    def _observe(self, name: str, ms: float) -> None:
        if self.diag is not None:
            try:
                self.diag.observe(name, ms)
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Shared memory
    # ------------------------------------------------------------------
    def _ensure_region(self, needed_bytes: int) -> bool:
        vx, vy, vw, vh = api.get_virtual_screen_metrics()
        base = max(1, int(vw)) * max(1, int(vh)) * 4
        slot_bytes = ipc.align_up(max(int(needed_bytes or 0), int(base * SLOT_HEADROOM)))
        if self._region is not None and slot_bytes <= self._slot_bytes:
            return False
        old = self._region
        name = ipc.make_shm_name(os.getpid(), self._token)
        self._region = ipc.SharedRegion.create(name, ipc.region_bytes(slot_bytes, self.slots))
        self._slot_bytes = slot_bytes
        if old is not None:
            try:
                old.close()
            except Exception:
                pass
            return True
        return False

    @property
    def shm_name(self) -> str:
        return ipc.make_shm_name(os.getpid(), self._token)

    @property
    def shm_size(self) -> int:
        return ipc.region_bytes(self._slot_bytes, self.slots)

    # ------------------------------------------------------------------
    # Helper lifecycle
    # ------------------------------------------------------------------
    def _helper_alive(self) -> bool:
        if not self._process_handle or self._rpc is None or self._rpc.is_closed:
            return False
        try:
            return api.wait_process(self._process_handle, 0) != api.WAIT_OBJECT_0
        except Exception:
            return False

    def ensure_started(self) -> bool:
        """Spawn the helper when needed. Returns True when a helper is available."""
        if not self.enabled or self._closed:
            return False
        with self._lock:
            if self._helper_alive():
                return True
        now = time.monotonic()
        if now < self._spawn_blocked_until:
            return False
        with self._spawn_lock:
            with self._lock:
                if self._helper_alive():
                    return True
                if self._closed:
                    return False
            try:
                self._spawn_locked()
                self._spawn_failures = 0
                self._spawn_blocked_until = 0.0
                return True
            except Exception as exc:
                self._spawn_failures += 1
                self._spawn_blocked_until = time.monotonic() + min(8.0, 0.5 * (2 ** min(4, self._spawn_failures)))
                self._last_error = f"{type(exc).__name__}: {exc}"[:300]
                self._inc("helper_spawn_failures")
                logger.warning("capture helper spawn failed (%s): %s", self._spawn_failures, exc)
                self._teardown_helper_locked()
                return False

    def _spawn_locked(self) -> None:
        self._teardown_helper_locked()
        self._ensure_region(0)
        read_pipe, write_pipe = ipc.make_helper_pipe_names(os.getpid(), self._token)
        read_server = PipeServer(read_pipe)
        write_server = PipeServer(write_pipe)
        process_handle = 0
        try:
            command_line = " ".join(
                _quote(part)
                for part in (
                    str(Path(sys.executable).resolve()),
                    "-m",
                    "windows_mcp_isolated.runtime.capture_helper",
                    "--read-pipe",
                    read_pipe,
                    "--write-pipe",
                    write_pipe,
                    "--token",
                    self._token,
                    "--session-id",
                    self.session_id,
                    "--desktop-name",
                    self.desktop_name,
                    "--runtime-dir",
                    str(self.runtime_dir),
                    "--shm-name",
                    self.shm_name,
                    "--shm-size",
                    str(self.shm_size),
                )
            )
            process_handle, thread_handle, pid, _tid = api.create_process(
                command_line,
                cwd=None,
                env=None,  # inherit the worker's already-minimal environment
                desktop=self.desktop_name,
                flags=api.CREATE_NO_WINDOW | api.CREATE_UNICODE_ENVIRONMENT,
                show_hidden=False,
            )
            api.close_handle(thread_handle)
            c2h = read_server.accept_handle(HELPER_START_TIMEOUT_S)
            h2c = write_server.accept_handle(HELPER_START_TIMEOUT_S)
            transport = PipeTransport(h2c, c2h, name=f"{read_pipe}|{write_pipe}")
            rpc = RpcClient(transport)
            hello = rpc.wait_hello(HELPER_START_TIMEOUT_S)
            if hello.get("token") != self._token or int(hello.get("protocol") or 0) != ipc.HELPER_PROTOCOL:
                rpc.close("capture helper handshake mismatch")
                raise WMISError(CAPTURE_UNAVAILABLE, "Capture helper handshake failed.")
            if not hello.get("desktop_ok"):
                rpc.close("capture helper on the wrong desktop")
                raise WMISError(CAPTURE_UNAVAILABLE, "Capture helper is not on the hidden desktop.")
            with self._lock:
                self._rpc = rpc
                self._process_handle = int(process_handle)
                self._helper_pid = int(hello.get("pid") or pid)
                self._dib_on_section = bool(hello.get("dib_on_section"))
                self._last_error = None
            self._inc("helper_spawns")
            self._set("helper_pid", self._helper_pid)
            self._set("dib_on_section", self._dib_on_section)
            logger.info(
                "capture helper started pid=%s dib_on_section=%s shm_bytes=%s",
                self._helper_pid,
                self._dib_on_section,
                self.shm_size,
            )
        except Exception:
            if process_handle:
                try:
                    api.terminate_process(process_handle, 1)
                    api.wait_process(process_handle, 500)
                except Exception:
                    pass
                try:
                    api.close_handle(process_handle)
                except Exception:
                    pass
            raise
        finally:
            for server in (read_server, write_server):
                try:
                    server.close()
                except Exception:
                    pass

    def _teardown_helper_locked(self) -> None:
        rpc, self._rpc = self._rpc, None
        handle, self._process_handle = self._process_handle, 0
        self._helper_pid = 0
        if rpc is not None:
            try:
                rpc.close("capture helper stopped")
            except Exception:
                pass
        if handle:
            try:
                api.terminate_process(handle, 1)
            except Exception:
                pass
            try:
                api.wait_process(handle, 500)
            except Exception:
                pass
            try:
                api.close_handle(handle)
            except Exception:
                pass

    def _kill_helper(self, reason: str) -> None:
        with self._lock:
            self._teardown_helper_locked()
        self._inc("helper_kills")
        logger.warning("capture helper killed: %s", reason)

    def _respawn_async(self) -> None:
        with self._lock:
            if self._spawning or self._closed:
                return
            self._spawning = True

        def _run() -> None:
            try:
                self.ensure_started()
            finally:
                with self._lock:
                    self._spawning = False

        threading.Thread(target=_run, name="wmis-capture-respawn", daemon=True).start()

    # ------------------------------------------------------------------
    # Quarantine
    # ------------------------------------------------------------------
    def _quarantine_window(self, hwnd: int, reason: str, title: str = "") -> None:
        now = time.monotonic()
        with self._lock:
            entry = self._quarantine.get(int(hwnd))
            backoff = QUARANTINE_INITIAL_S
            count = 1
            if entry is not None:
                backoff = min(QUARANTINE_MAX_S, float(entry.get("backoff", QUARANTINE_INITIAL_S)) * 2)
                count = int(entry.get("count", 0)) + 1
            self._quarantine[int(hwnd)] = {
                "until": now + backoff,
                "backoff": backoff,
                "count": count,
                "reason": reason,
                "title": title,
                "at": time.time(),
            }
            self._set("quarantined_windows", len(self._quarantine))
        self._inc("capture_quarantines")
        logger.warning(
            "window quarantined hwnd=%s title=%r reason=%s backoff=%.1fs count=%s",
            hwnd,
            title,
            reason,
            backoff,
            count,
        )

    def _clear_quarantine(self, hwnd: int) -> None:
        with self._lock:
            if self._quarantine.pop(int(hwnd), None) is not None:
                self._set("quarantined_windows", len(self._quarantine))

    def is_quarantined(self, hwnd: int) -> bool:
        now = time.monotonic()
        with self._lock:
            entry = self._quarantine.get(int(hwnd))
            if entry is None:
                return False
            if float(entry["until"]) > now:
                return True
            return False

    def quarantine_info(self) -> list[dict[str, Any]]:
        now = time.monotonic()
        with self._lock:
            items = [
                {
                    "hwnd": hwnd,
                    "title": entry.get("title", ""),
                    "reason": entry.get("reason", ""),
                    "count": entry.get("count", 0),
                    "remaining_s": round(max(0.0, float(entry["until"]) - now), 2),
                }
                for hwnd, entry in self._quarantine.items()
            ]
        return items

    # ------------------------------------------------------------------
    # Capture
    # ------------------------------------------------------------------
    def capture(self, hwnd: int, width: int, height: int, *, timeout: float = 0.25) -> CaptureOutcome:
        hwnd = int(hwnd)
        width = int(width)
        height = int(height)
        if not self.enabled:
            return CaptureOutcome(False, "disabled")
        if hwnd <= 0 or width <= 0 or height <= 0:
            return CaptureOutcome(False, "invalid_request")
        nbytes = width * height * 4
        if nbytes > MAX_SLOT_BYTES:
            self._inc("capture_too_large")
            return CaptureOutcome(False, "too_large")
        if nbytes > self._slot_bytes and not self._grow_for(nbytes):
            self._inc("capture_too_large")
            return CaptureOutcome(False, "too_large")
        if self.is_quarantined(hwnd):
            self._inc("capture_skipped_quarantined")
            return CaptureOutcome(False, "quarantined")
        if self._same_desktop:
            if not api.is_window(hwnd):
                return CaptureOutcome(False, "gone")
            if ipc.is_hung_window(hwnd):
                self._inc("capture_hung_preflight")
                self._quarantine_window(hwnd, "unresponsive", _window_title(hwnd))
                return CaptureOutcome(False, "unresponsive")
        if not self.ensure_started():
            self._inc("capture_helper_unavailable")
            return CaptureOutcome(False, "helper_unavailable")

        with self._lock:
            rpc = self._rpc
            region = self._region
            slot = self._next_slot
            self._next_slot = (self._next_slot + 1) % self.slots
        if rpc is None or region is None:
            return CaptureOutcome(False, "helper_unavailable")
        offset = ipc.slot_offset(slot, self._slot_bytes)
        started = time.monotonic()
        self._inc("capture_requests")
        try:
            result = rpc.request(
                "capture",
                {"hwnd": hwnd, "width": width, "height": height, "slot": slot, "offset": offset},
                timeout=max(0.02, float(timeout)),
                mutating=False,
            )
        except WMISError as exc:
            elapsed = (time.monotonic() - started) * 1000
            self._observe("helper_request", elapsed)
            if exc.code == IPC_TIMEOUT:
                self._inc("capture_timeouts")
                self._kill_helper(f"PrintWindow timed out after {elapsed:.0f} ms (hwnd={hwnd})")
                self._quarantine_window(hwnd, "timeout", _window_title(hwnd))
                self._respawn_async()
                return CaptureOutcome(False, "timeout")
            self._inc("capture_helper_lost")
            self._kill_helper(f"helper request failed: {exc}")
            self._respawn_async()
            return CaptureOutcome(False, "helper_lost")
        except Exception as exc:  # pragma: no cover - defensive
            self._inc("capture_helper_lost")
            self._kill_helper(f"unexpected helper error: {exc}")
            self._respawn_async()
            return CaptureOutcome(False, "helper_lost")

        elapsed = (time.monotonic() - started) * 1000
        self._observe("helper_request", elapsed)
        if not isinstance(result, dict) or not result.get("ok"):
            reason = str((result or {}).get("reason") or "helper_error")
            self._inc("capture_failed")
            if reason == "printwindow_failed":
                self._inc("capture_printwindow_failed")
            if reason == "unresponsive":
                self._inc("capture_hung_preflight")
                self._quarantine_window(hwnd, "unresponsive", _window_title(hwnd) if self._same_desktop else "")
            return CaptureOutcome(False, reason, rect=(result or {}).get("rect"))
        try:
            view = _numpy_view(region, offset, width, height)
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("shared-memory view failed: %s", exc)
            return CaptureOutcome(False, "view_failed")
        self._clear_quarantine(hwnd)
        self._inc("capture_ok")
        flags_used = int(result.get("flags_used", api.PW_RENDERFULLCONTENT) or 0)
        if flags_used == 0:
            self._inc("capture_legacy_fallback")
        else:
            self._inc("capture_fullcontent_ok")
        return CaptureOutcome(
            True,
            "",
            view=view,
            width=width,
            height=height,
            took_ms=float(result.get("took_ms") or elapsed),
            on_section=bool(result.get("on_section")),
            rect=result.get("rect"),
        )

    def _grow_for(self, nbytes: int) -> bool:
        """Recreate the shared region for a window larger than the current slot."""
        with self._lock:
            if nbytes <= self._slot_bytes:
                return True
        logger.info("growing capture slot to %s bytes", nbytes)
        self._kill_helper("shared-memory slot growth")
        try:
            with self._lock:
                self._ensure_region(nbytes)
        except Exception as exc:
            self._last_error = f"region growth failed: {exc}"[:300]
            logger.warning("capture slot growth failed: %s", exc)
            return False
        return self.ensure_started()

    # ------------------------------------------------------------------
    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "enabled": self.enabled,
                "helper_pid": self._helper_pid,
                "helper_alive": self._helper_alive(),
                "dib_on_section": self._dib_on_section,
                "slot_bytes": self._slot_bytes,
                "slots": self.slots,
                "spawn_failures": self._spawn_failures,
                "quarantined": self.quarantine_info(),
                "last_error": self._last_error,
            }

    def shutdown(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        rpc = self._rpc
        if rpc is not None and not rpc.is_closed:
            try:
                rpc.request("shutdown", {}, timeout=1.0, mutating=False)
            except Exception:
                pass
        with self._lock:
            self._teardown_helper_locked()
            region, self._region = self._region, None
        if region is not None:
            try:
                region.close()
            except Exception:
                pass


def _numpy_view(region: ipc.SharedRegion, offset: int, width: int, height: int) -> Any:
    import numpy as np

    nbytes = int(width) * int(height) * 4
    raw = region.ctypes_view(offset, nbytes)
    view = np.frombuffer(raw, dtype=np.uint8, count=nbytes)
    return view.reshape(int(height), int(width), 4)


def _window_title(hwnd: int) -> str:
    try:
        return api.get_window_text(int(hwnd))[:120]
    except Exception:
        return ""


def _quote(value: str) -> str:
    if not value:
        return '""'
    if any(ch in value for ch in ' \t"'):
        return '"' + value.replace('"', '\\"') + '"'
    return value


__all__ = ["CaptureOutcome", "CaptureService"]
