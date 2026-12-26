"""Explicit opt-in temporary Windows clipboard helper (text only).

This module is ONLY used when the caller explicitly passes
``use_system_clipboard=True`` to ``Clipboard(target='vdd', mode='paste', ...)``.
The default VDD clipboard path never imports or calls anything here and never
touches the Windows system clipboard.

Only ``CF_UNICODETEXT`` can be preserved/restored.  Other clipboard formats are
reported as ``non_text_formats`` so the caller can warn honestly; they cannot be
restored by this text-only helper.
"""

from __future__ import annotations

import ctypes
import time
from ctypes import wintypes
from typing import Any

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002
_IGNORED_FORMATS = {1, 7, 13, 16}  # CF_TEXT / CF_OEMTEXT / CF_UNICODETEXT / CF_LOCALE

user32.OpenClipboard.argtypes = [wintypes.HWND]
user32.OpenClipboard.restype = wintypes.BOOL
user32.CloseClipboard.argtypes = []
user32.CloseClipboard.restype = wintypes.BOOL
user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
user32.IsClipboardFormatAvailable.restype = wintypes.BOOL
user32.GetClipboardData.argtypes = [wintypes.UINT]
user32.GetClipboardData.restype = wintypes.HANDLE
user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
user32.SetClipboardData.restype = wintypes.HANDLE
user32.EmptyClipboard.argtypes = []
user32.EmptyClipboard.restype = wintypes.BOOL
user32.EnumClipboardFormats.argtypes = [wintypes.UINT]
user32.EnumClipboardFormats.restype = wintypes.UINT
kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalLock.restype = ctypes.c_void_p
kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalUnlock.restype = wintypes.BOOL
kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalFree.restype = wintypes.HGLOBAL


def _open(retries: int = 8) -> bool:
    for _ in range(retries):
        if user32.OpenClipboard(None):
            return True
        time.sleep(0.02)
    return False


def _read_text() -> str:
    handle = user32.GetClipboardData(CF_UNICODETEXT)
    if not handle:
        return ""
    ptr = kernel32.GlobalLock(handle)
    if not ptr:
        return ""
    try:
        return str(ctypes.wstring_at(ptr))
    finally:
        kernel32.GlobalUnlock(handle)


def snapshot_clipboard() -> dict[str, Any]:
    if not _open():
        raise RuntimeError("OpenClipboard failed while saving the system clipboard.")
    try:
        had_text = bool(user32.IsClipboardFormatAvailable(CF_UNICODETEXT))
        text = _read_text() if had_text else ""
        formats: list[int] = []
        fmt = 0
        while True:
            fmt = int(user32.EnumClipboardFormats(fmt))
            if not fmt:
                break
            formats.append(fmt)
        non_text = [item for item in formats if item not in _IGNORED_FORMATS]
        return {"had_text": had_text, "text": text, "formats": formats, "non_text_formats": non_text}
    finally:
        user32.CloseClipboard()


def _write_clipboard_text(text: str) -> bool:
    data = ctypes.create_unicode_buffer(str(text))
    size = ctypes.sizeof(data)
    hglobal = kernel32.GlobalAlloc(GMEM_MOVEABLE, size)
    if not hglobal:
        return False
    ptr = kernel32.GlobalLock(hglobal)
    if not ptr:
        kernel32.GlobalFree(hglobal)
        return False
    try:
        ctypes.memmove(ptr, data, size)
    finally:
        kernel32.GlobalUnlock(hglobal)
    if not user32.SetClipboardData(CF_UNICODETEXT, hglobal):
        kernel32.GlobalFree(hglobal)
        return False
    return True


def set_clipboard_text(text: str) -> bool:
    if not _open():
        raise RuntimeError("OpenClipboard failed while writing the temporary system clipboard text.")
    try:
        if not user32.EmptyClipboard():
            return False
        return _write_clipboard_text(text)
    finally:
        user32.CloseClipboard()


def restore_clipboard(snapshot: dict[str, Any]) -> bool:
    """Restore the saved clipboard text (or empty it when there was no text)."""
    if not _open():
        return False
    try:
        if not user32.EmptyClipboard():
            return False
        if snapshot.get("had_text"):
            return _write_clipboard_text(str(snapshot.get("text") or ""))
        return True
    finally:
        user32.CloseClipboard()
