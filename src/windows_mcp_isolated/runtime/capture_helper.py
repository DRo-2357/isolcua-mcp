"""Capture helper process: owns every ``PrintWindow`` call for the worker.

Runs on the same hidden desktop as the worker, uses ctypes only (no Pillow /
OpenCV / FastMCP imports) so it starts in a few tens of milliseconds, and can be
killed and respawned by :mod:`windows_mcp_isolated.runtime.capture_service`
whenever a window stops responding.

Requests (JSON over a named pipe, see :mod:`windows_mcp_isolated.runtime.capture_ipc`):

``{"method": "capture", "params": {"hwnd", "width", "height", "slot", "offset", "flags"}}``
    Render ``hwnd`` into the shared-memory slot at ``offset``. The reply reports
    ``ok`` plus the reason when the window disappeared or changed geometry while
    it was being rendered (the worker then keeps its cached bitmap instead of
    pasting a torn frame).
``{"method": "ping"}`` / ``{"method": "shutdown"}``
    Liveness probe / graceful exit.
"""

from __future__ import annotations

import argparse
import ctypes
import logging
import os
import sys
import time
from collections import OrderedDict
from ctypes import wintypes
from pathlib import Path
from typing import Any

from windows_mcp_isolated.bridge.pipe import connect_worker_pipes
from windows_mcp_isolated.bridge.protocol import KIND_JSON
from windows_mcp_isolated.runtime import capture_ipc as ipc
from windows_mcp_isolated.runtime import desktop_api as api

logger = logging.getLogger("wmis.capture_helper")

DIB_POOL_SIZE = 8


def _is_chromium_window(hwnd: int) -> bool:
    try:
        return api.get_class_name(int(hwnd)).startswith("Chrome_WidgetWin")
    except Exception:
        return False


class DibPool:
    """Reusable memory DC + DIB sections keyed by ``(width, height, offset)``.

    DIBs are created directly on the shared-memory section when Windows allows
    it, so ``PrintWindow`` writes pixels the worker can read without a copy.

    The pool owns exactly one memory DC. Every :meth:`acquire` selects the entry's
    bitmap into that DC before the caller renders, because ``PrintWindow`` always
    draws into whatever bitmap is currently selected. Skipping that select made
    the helper render into the most recently *created* DIB while the worker read
    a different slot, so captures silently returned another slot's stale (often
    blank) pixels.
    """

    def __init__(self, region: ipc.SharedRegion, *, max_entries: int = DIB_POOL_SIZE) -> None:
        self._region = region
        self._max_entries = max(1, int(max_entries))
        self._hdc = api.gdi32.CreateCompatibleDC(None)
        if not self._hdc:
            raise OSError(f"CreateCompatibleDC failed: {api.win_error()}")
        api.gdi32.GetCurrentObject.argtypes = [wintypes.HDC, ctypes.c_uint]
        api.gdi32.GetCurrentObject.restype = wintypes.HGDIOBJ
        self._entries: "OrderedDict[tuple[int, int, int], dict[str, Any]]" = OrderedDict()
        self._selected = 0
        self._placeholder = self._create_placeholder()
        self.section_backed = True

    # ------------------------------------------------------------------
    def _create_placeholder(self) -> int:
        """A 1x1 private DIB that is always safe to select (there is no stock bitmap)."""
        bmi = api.BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(api.BITMAPINFOHEADER)
        bmi.biWidth = 1
        bmi.biHeight = -1
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        bmi.biCompression = 0
        bits = ctypes.c_void_p()
        hbitmap = api.gdi32.CreateDIBSection(
            self._hdc, ctypes.byref(bmi), api.DIB_RGB_COLORS, ctypes.byref(bits), None, 0
        )
        if not hbitmap:
            raise OSError(f"CreateDIBSection(placeholder) failed: {api.win_error()}")
        return int(hbitmap)

    # ------------------------------------------------------------------
    def _create(self, width: int, height: int, offset: int) -> dict[str, Any]:
        bmi = api.BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(api.BITMAPINFOHEADER)
        bmi.biWidth = int(width)
        bmi.biHeight = -int(height)  # top-down
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        bmi.biCompression = 0  # BI_RGB
        bits = ctypes.c_void_p()
        hbitmap = api.gdi32.CreateDIBSection(
            self._hdc,
            ctypes.byref(bmi),
            api.DIB_RGB_COLORS,
            ctypes.byref(bits),
            wintypes.HANDLE(int(self._region.handle)),
            int(offset),
        )
        on_section = bool(hbitmap) and bool(bits.value)
        if not on_section:
            # Fallback: private DIB, copied into the mapped view after rendering.
            bits = ctypes.c_void_p()
            hbitmap = api.gdi32.CreateDIBSection(
                self._hdc,
                ctypes.byref(bmi),
                api.DIB_RGB_COLORS,
                ctypes.byref(bits),
                None,
                0,
            )
            if not hbitmap or not bits.value:
                raise OSError(f"CreateDIBSection failed: {api.win_error()}")
            self.section_backed = False
        return {
            "hbitmap": int(hbitmap),
            "bits": int(bits.value or 0),
            "on_section": on_section,
        }

    def acquire(self, width: int, height: int, offset: int) -> dict[str, Any]:
        key = (int(width), int(height), int(offset))
        entry = self._entries.get(key)
        if entry is None:
            entry = self._create(width, height, offset)
            self._entries[key] = entry
            while len(self._entries) > self._max_entries:
                _key, victim = self._entries.popitem(last=False)
                self._destroy(victim)
        else:
            self._entries.move_to_end(key)
        self._select(entry["hbitmap"])
        return entry

    def _select(self, hbitmap: int) -> None:
        if self._selected == int(hbitmap):
            return
        api.gdi32.SelectObject(self._hdc, wintypes.HANDLE(int(hbitmap)))
        self._selected = int(hbitmap)

    def current_bitmap(self) -> int:
        """Bitmap currently selected in the memory DC (for the post-render self-check)."""
        current = api.gdi32.GetCurrentObject(wintypes.HDC(self._hdc), 7)  # OBJ_BITMAP
        return int(current or 0)

    def _destroy(self, entry: dict[str, Any]) -> None:
        hbitmap = entry.get("hbitmap") or 0
        if not hbitmap:
            return
        if self._selected == int(hbitmap):
            # Never delete a bitmap that is still selected in the DC.
            api.gdi32.SelectObject(self._hdc, wintypes.HANDLE(int(self._placeholder)))
            self._selected = int(self._placeholder)
        try:
            api.gdi32.DeleteObject(wintypes.HANDLE(int(hbitmap)))
        except Exception:
            pass

    @property
    def hdc(self) -> int:
        return int(self._hdc)

    def clear(self) -> None:
        for entry in list(self._entries.values()):
            self._destroy(entry)
        self._entries.clear()

    def close(self) -> None:
        self.clear()
        if self._hdc:
            try:
                api.gdi32.DeleteDC(self._hdc)
            except Exception:
                pass
            self._hdc = 0


class HelperRuntime:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.region = ipc.SharedRegion.open(args.shm_name, int(args.shm_size))
        self.pool = DibPool(self.region)
        self.desktop = api.get_current_desktop_name()

    def hello(self) -> dict[str, Any]:
        return {
            "type": "hello",
            "protocol": ipc.HELPER_PROTOCOL,
            "token": self.args.token,
            "pid": api.kernel32.GetCurrentProcessId(),
            "desktop_name": self.desktop,
            "desktop_ok": self.desktop.lower() == str(self.args.desktop_name).lower(),
            "shm_size": int(self.region.size),
            "dib_on_section": bool(self.pool.section_backed),
        }

    # ------------------------------------------------------------------
    def capture(self, params: dict[str, Any]) -> dict[str, Any]:
        started = time.monotonic()
        hwnd = int(params.get("hwnd") or 0)
        width = int(params.get("width") or 0)
        height = int(params.get("height") or 0)
        offset = int(params.get("offset") or 0)
        flags = int(params.get("flags", api.PW_RENDERFULLCONTENT))
        nbytes = width * height * 4
        if hwnd <= 0 or width <= 0 or height <= 0:
            return {"ok": False, "reason": "invalid_request"}
        if offset < 0 or offset + nbytes > self.region.size:
            return {"ok": False, "reason": "slot_out_of_range"}
        if not api.is_window(hwnd):
            return {"ok": False, "reason": "gone"}
        if not api.is_window_visible(hwnd) or api.is_iconic(hwnd):
            return {"ok": False, "reason": "not_visible"}
        if ipc.is_hung_window(hwnd):
            return {"ok": False, "reason": "unresponsive"}
        before = api.get_window_rect(hwnd).to_dict()
        if before["width"] != width or before["height"] != height:
            return {"ok": False, "reason": "geometry_changed", "rect": before}

        entry = self.pool.acquire(width, height, offset)
        hdc = wintypes.HDC(self.pool.hdc)
        ok = api.user32.PrintWindow(wintypes.HWND(hwnd), hdc, flags)
        flags_used = int(flags)
        if not ok and flags != 0 and not _is_chromium_window(hwnd):
            # Legacy fallback (WM_PRINT) only for classic windows. Chromium answers
            # WM_PRINT with a surface that has no browser UI (blank tab strip, address
            # bar and toolbars), so substituting it would silently show a wrong picture.
            ok = api.user32.PrintWindow(wintypes.HWND(hwnd), hdc, 0)
            flags_used = 0
        if not ok:
            return {"ok": False, "reason": "printwindow_failed", "rect": before}
        if self.pool.current_bitmap() != int(entry["hbitmap"]):
            # PrintWindow must have rendered into this request's bitmap; anything else
            # means the pixels the worker reads belong to another slot.
            return {"ok": False, "reason": "dib_mismatch", "rect": before}

        if not entry["on_section"]:
            ctypes.memmove(self.region.base + offset, entry["bits"], nbytes)

        after = api.get_window_rect(hwnd).to_dict()
        if not api.is_window(hwnd):
            return {"ok": False, "reason": "gone"}
        if after != before:
            # The window moved/resized while it was rendered: the bitmap no longer
            # matches its rectangle, so the worker must not paste it.
            return {"ok": False, "reason": "geometry_changed", "rect": after}
        return {
            "ok": True,
            "width": width,
            "height": height,
            "offset": offset,
            "bytes": nbytes,
            "on_section": bool(entry["on_section"]),
            "flags_used": flags_used,
            "rect": after,
            "took_ms": round((time.monotonic() - started) * 1000, 2),
        }

    def close(self) -> None:
        try:
            self.pool.close()
        except Exception:
            pass
        try:
            self.region.close()
        except Exception:
            pass


def _error(req_id: Any, code: str, message: str) -> dict[str, Any]:
    return {"id": req_id, "ok": False, "error": {"code": code, "message": message, "details": {}, "retryable": False, "hint": None}}


def run_helper(args: argparse.Namespace) -> int:
    log_dir = Path(args.runtime_dir).expanduser().resolve() / "logs"
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        logging.basicConfig(
            filename=str(log_dir / f"capture-helper-{args.session_id}.log"),
            level=getattr(logging, os.environ.get("WMIS_LOG_LEVEL", "INFO").upper(), logging.INFO),
            format="%(asctime)s %(levelname)s %(message)s",
            encoding="utf-8",
        )
    except Exception:
        logging.basicConfig(level=logging.INFO, stream=sys.stderr)
    api.set_dpi_awareness()

    transport = None
    runtime: HelperRuntime | None = None
    try:
        transport = connect_worker_pipes(args.read_pipe, args.write_pipe, timeout=10.0)
        runtime = HelperRuntime(args)
        transport.send_json(runtime.hello())
        if not runtime.hello()["desktop_ok"]:
            logger.error("capture helper is not on the expected desktop: %s", runtime.desktop)
            return 3
        logger.info("capture helper ready pid=%s shm=%s", api.kernel32.GetCurrentProcessId(), args.shm_name)
        while True:
            kind, value = transport.recv_message()
            if kind != KIND_JSON:
                continue
            if value.get("cancel"):
                continue
            req_id = value.get("id")
            method = str(value.get("method") or "")
            params = value.get("params") or {}
            if method == "capture":
                try:
                    transport.send_json({"id": req_id, "ok": True, "result": runtime.capture(params)})
                except Exception as exc:  # pragma: no cover - defensive
                    logger.exception("capture failed")
                    transport.send_json(_error(req_id, "CAPTURE_HELPER_ERROR", f"{type(exc).__name__}: {exc}"))
            elif method == "ping":
                transport.send_json({"id": req_id, "ok": True, "result": {"pong": True, "pid": api.kernel32.GetCurrentProcessId()}})
            elif method == "shutdown":
                transport.send_json({"id": req_id, "ok": True, "result": {"shutting_down": True}})
                break
            else:
                transport.send_json(_error(req_id, "INVALID_ARGUMENT", f"Unknown helper method: {method}"))
    except Exception as exc:
        logger.info("capture helper exiting: %s: %s", type(exc).__name__, exc)
        return 0
    finally:
        if runtime is not None:
            runtime.close()
        if transport is not None:
            try:
                transport.close()
            except Exception:
                pass
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="windows_mcp_isolated.runtime.capture_helper")
    parser.add_argument("--read-pipe", required=True)
    parser.add_argument("--write-pipe", required=True)
    parser.add_argument("--token", required=True)
    parser.add_argument("--session-id", required=True)
    parser.add_argument("--desktop-name", required=True)
    parser.add_argument("--runtime-dir", required=True)
    parser.add_argument("--shm-name", required=True)
    parser.add_argument("--shm-size", type=int, required=True)
    args = parser.parse_args(argv)
    return run_helper(args)


if __name__ == "__main__":
    raise SystemExit(main())
