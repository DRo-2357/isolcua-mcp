"""Transient target-thread keyboard state for Route 3 (VDD) shortcuts.

The mechanism only changes the authorized VDD target window's *own* input
thread while a shortcut is delivered:

1. attach the controller thread to the target GUI thread's input queue,
2. transiently focus the allowed VDD target inside that queue (never
   SetForegroundWindow / physical input; when SetFocus is refused, deliver a
   synthetic WM_SETFOCUS message so Qt-style message-loop widgets honor shortcuts),
3. set the modifier high bits in the target thread's 256-byte keyboard state,
4. deliver the key sequence synchronously with SendMessageTimeoutW,
5. restore the original keyboard state and focus/active window, then detach.

No physical mouse/keyboard API, no system clipboard, no UIA write and no
foreground activation is used.  ``SetKeyboardState`` affects ``GetKeyState`` for
apps that read thread keyboard state; apps/games using Raw Input/DirectInput or
``GetAsyncKeyState`` are outside what this module can guarantee.
"""

from __future__ import annotations

import time
from typing import Any, Iterable

from windows_mcp_isolated.controller import vdd_input
from windows_mcp_isolated.runtime import desktop_api as api

SUPPORTED_SHORTCUT_METHODS = ("auto", "thread_state", "posted")
THREAD_STATE_METHOD = "thread_state"
POSTED_METHOD = "posted"
AUTO_METHOD = "auto"

THREAD_STATE_INPUT_MODEL = "posted+thread_key_state"
POSTED_INPUT_MODEL = "posted"
POSTED_TRANSPORT = "win32_post_message"

CHROMIUM_CLASS_PREFIXES = ("Chrome_",)
CHROMIUM_WINDOW_CLASSES = {
    "Chrome_WidgetWin_0",
    "Chrome_WidgetWin_1",
    "Chrome_RenderWidgetHostHWND",
}

THREAD_STATE_KEY_LIMITATIONS = [
    "uses only transient AttachThreadInput + SetKeyboardState + synchronous SendMessageTimeout "
    "inside the authorized VDD target thread; no physical input, UIA write, system clipboard or "
    "foreground activation is used",
    "only affects GetKeyState/thread keyboard state; GetAsyncKeyState, DirectInput/Raw Input, "
    "games and anti-cheat apps may ignore the sequence",
    "keys are injected with posted/sent window messages; the result remains unverified and must "
    "be confirmed with Snapshot / a fresh screen capture",
    "only supports action='press' (including repeat/hold_ms); cross-call action='down'/'up' "
    "stays on the posted method",
    "a target or same-process window that currently owns the physical foreground, or recent "
    "physical user input, is rejected with WINDOW_YIELDED instead of interfering",
]


class ThreadStateKeyboardError(RuntimeError):
    """Explicit failure from the transient target-thread keyboard engine."""

    def __init__(self, message: str, *, reason: str = "thread_state_failed", details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.reason = str(reason or "thread_state_failed")
        self.details: dict[str, Any] = dict(details or {})


def vk_to_keyboard_state_index(vk: int) -> int:
    """Map a virtual-key code to its index in the 256-byte keyboard state."""
    return int(vk) & 0xFF


def modifier_state_indices(spec: Any) -> tuple[int, ...]:
    """Keyboard-state indices to press for one parsed modifier ``KeySpec``.

    Both the generic modifier VK (e.g. ``VK_CONTROL``) and the left/right
    variant are set when applicable; Windows apps commonly query either one.
    """
    name = str(getattr(spec, "name", "") or "").strip().lower()
    vk = int(getattr(spec, "vk", 0) or 0)
    if name in {"ctrl", "control", "lctrl"} or vk in {0x11, 0xA2}:
        return (0x11, 0xA2)
    if name == "rctrl" or vk == 0xA3:
        return (0x11, 0xA3)
    if name in {"shift", "lshift"} or vk in {0x10, 0xA0}:
        return (0x10, 0xA0)
    if name == "rshift" or vk == 0xA1:
        return (0x10, 0xA1)
    if name in {"alt", "lalt"} or vk in {0x12, 0xA4}:
        return (0x12, 0xA4)
    if name == "ralt" or vk == 0xA5:
        return (0x12, 0xA5)
    if name in {"win", "lwin", "meta", "super"} or vk == 0x5B:
        return (0x5B,)
    if name == "rwin" or vk == 0x5C:
        return (0x5C,)
    return (vk_to_keyboard_state_index(vk),)


def keyboard_state_with_modifiers(original_state: bytes, modifiers: Iterable[Any]) -> bytes:
    """Return a 256-byte keyboard state with modifier high bits pressed.

    The original low/toggle bits and every other key are preserved.  A modifier
    may be a parsed ``KeySpec`` or a shortcut token understood by
    :func:`vdd_input.key_spec`; invalid state/token inputs raise ``ValueError``.
    """
    raw = bytes(original_state)
    if len(raw) != 256:
        raise ValueError("keyboard state must contain exactly 256 bytes")
    state = bytearray(raw)
    for modifier in modifiers:
        spec = modifier if hasattr(modifier, "vk") else vdd_input.key_spec(str(modifier))
        for index in modifier_state_indices(spec):
            state[index] = (state[index] & 0x7F) | 0x80
    return bytes(state)


def is_chromium_class(class_name: str) -> bool:
    cls = str(class_name or "")
    return cls in CHROMIUM_WINDOW_CLASSES or cls.startswith(CHROMIUM_CLASS_PREFIXES)


def is_edit_class(class_name: str) -> bool:
    lower = str(class_name or "").lower()
    return lower in {"edit", "richedit20w", "richedit50w"} or lower.startswith("richedit")


def is_thread_state_eligible(*class_names: str) -> bool:
    """Only the verified Chromium/Edge family and standard EDIT/RichEdit use thread_state."""
    return any(is_chromium_class(cls) or is_edit_class(cls) for cls in class_names if cls)


def resolve_shortcut_method(
    requested_method: str,
    *,
    action: str,
    class_names: Iterable[str],
    has_modifiers: bool = False,
) -> str:
    """Resolve ``auto``/``posted``/``thread_state`` to the concrete method.

    ``auto`` tries ``thread_state`` for ``action='press'`` when the shortcut has
    modifiers (Ctrl/Shift/Alt/Win) or the target is a verified Chromium/EDIT
    control; the manager falls back to ``posted`` with an explicit
    ``fallback_reason`` if the attempt fails (except ``WINDOW_YIELDED``).
    """
    method = str(requested_method or "").strip().lower()
    if method not in SUPPORTED_SHORTCUT_METHODS:
        raise ValueError("method must be 'auto', 'posted' or 'thread_state'")
    if method == POSTED_METHOD:
        return POSTED_METHOD
    if method == THREAD_STATE_METHOD:
        return THREAD_STATE_METHOD
    if action != "press":
        return POSTED_METHOD
    if has_modifiers or is_thread_state_eligible(*list(class_names)):
        return THREAD_STATE_METHOD
    return POSTED_METHOD


def _key_message(target: int, spec: Any, *, is_up: bool, repeat: int, timeout_ms: int) -> None:
    lparam = vdd_input.key_lparam(spec.vk, bool(getattr(spec, "extended", False)), bool(is_up), int(repeat))
    msg = api.WM_KEYUP if is_up else api.WM_KEYDOWN
    result = api.send_message_timeout(int(target), int(msg), int(spec.vk), int(lparam), timeout_ms=int(timeout_ms))
    if result is None:
        raise ThreadStateKeyboardError(
            f"SendMessageTimeout({('WM_KEYUP' if is_up else 'WM_KEYDOWN')} vk=0x{int(spec.vk):02x}) was rejected or timed out.",
            reason="send_message_timeout",
            details={"target_hwnd": int(target), "vk": int(spec.vk), "is_up": bool(is_up), "timeout_ms": int(timeout_ms)},
        )


def _restore_thread_focus(target_tid: int, prev_active: int, prev_focus: int) -> bool:
    """Restore/clear focus in the attached queue and restore a previous active window.

    Hidden internal helper windows (Chromium uses them for focus forwarding)
    are not restored as focus; clearing focus is the transient end state in
    that case.  Windows does not allow clearing a thread's active window with
    ``SetActiveWindow(NULL)``, so restoring a visible previous active window is
    best-effort while the physical foreground is never touched.
    """
    try:
        focus_ok = False
        for _attempt in range(2):
            if prev_focus and api.is_window(prev_focus) and api.is_window_visible(prev_focus):
                focus_ok = api.set_focus(prev_focus)
            if not focus_ok:
                focus_ok = api.set_focus(0)
            if focus_ok:
                break
            time.sleep(0.02)
        if not focus_ok:
            return False
        if (
            prev_active
            and api.is_window(prev_active)
            and api.is_window_visible(prev_active)
            and not api.is_iconic(prev_active)
        ):
            info = api.get_thread_gui_info(target_tid) or {}
            current_active = int(info.get("active_hwnd") or 0)
            if current_active != int(prev_active):
                try:
                    api.set_active_window(prev_active)
                except Exception:
                    pass
        return True
    except Exception:
        return False


def send_thread_state_shortcut(
    target: int,
    spec: Any,
    *,
    repeat: int = 1,
    hold_ms: int = 0,
    send_timeout_ms: int = 350,
) -> dict[str, Any]:
    """Deliver one ``action='press'`` shortcut using the transient thread state.

    Raises :class:`ThreadStateKeyboardError` on failure.  The original keyboard
    state, focus and active window are restored and the thread input queue is
    detached in ``finally`` on every path.
    """
    target = int(target)
    current_tid = int(api.get_current_thread_id() or 0)
    target_tid = int(api.get_window_thread_id(target) or 0)
    if not target_tid:
        raise ThreadStateKeyboardError(
            "Could not resolve the target window's GUI thread.",
            reason="target_thread_unavailable",
            details={"target_hwnd": target},
        )
    if current_tid and target_tid == current_tid:
        raise ThreadStateKeyboardError(
            "The target window belongs to the controller thread; thread-state keyboard injection is refused.",
            reason="same_thread",
            details={"target_hwnd": target, "thread_id": target_tid},
        )
    original_state = api.get_keyboard_state()
    if original_state is None or len(original_state) != 256:
        raise ThreadStateKeyboardError(
            "GetKeyboardState failed; cannot preserve the target thread's keyboard state.",
            reason="get_keyboard_state_failed",
            details={"target_hwnd": target, "thread_id": target_tid},
        )
    try:
        desired_state = keyboard_state_with_modifiers(original_state, list(spec.modifiers))
    except Exception as exc:
        raise ThreadStateKeyboardError(
            f"Could not build the modifier keyboard state: {exc}",
            reason="keyboard_state_build_failed",
            details={"target_hwnd": target, "thread_id": target_tid},
        ) from exc

    gui_before = api.get_thread_gui_info(target_tid) or {}
    prev_active = int(gui_before.get("active_hwnd") or 0)
    prev_focus = int(gui_before.get("focus_hwnd") or 0)

    attached = False
    focus_redirected = False
    focus_redirect_failed = False
    focus_message_sent = False
    state_applied = False
    events_sent = 0
    restore_errors: list[str] = []
    failure: ThreadStateKeyboardError | None = None
    try:
        if not api.attach_thread_input(True, current_tid, target_tid):
            raise ThreadStateKeyboardError(
                "AttachThreadInput failed for the authorized VDD target thread.",
                reason="attach_thread_input_failed",
                details={"target_hwnd": target, "current_thread": current_tid, "target_thread": target_tid},
            )
        attached = True
        if prev_focus != target:
            if api.set_focus(target):
                focus_redirected = True
            else:
                # Best-effort focus redirect: apps that read GetKeyState inside
                # their own message loop (Qt/WeChat etc.) do not need transient
                # focus; deliver the sequence without it and report honestly.
                # Some Qt windows refuse SetFocus from the attached background
                # thread but still honor a synthetic WM_SETFOCUS message for
                # their internal focus widget (verified on WeChat Ctrl+A/C/V).
                focus_redirect_failed = True
                focus_message_sent = (
                    api.send_message_timeout(target, api.WM_SETFOCUS, 0, 0, timeout_ms=send_timeout_ms)
                    is not None
                )
        if spec.modifiers:
            if not api.set_keyboard_state(desired_state):
                raise ThreadStateKeyboardError(
                    "SetKeyboardState failed for the target thread.",
                    reason="set_keyboard_state_failed",
                    details={"target_hwnd": target, "target_thread": target_tid},
                )
            state_applied = True
        for modifier in list(spec.modifiers):
            _key_message(target, modifier, is_up=False, repeat=1, timeout_ms=send_timeout_ms)
            events_sent += 1
        if hold_ms > 0:
            _key_message(target, spec.key, is_up=False, repeat=1, timeout_ms=send_timeout_ms)
            events_sent += 1
            remaining = int(hold_ms) / 1000.0
            repeat_count = 2
            while remaining > 0:
                chunk = min(0.04, remaining)
                time.sleep(chunk)
                remaining -= chunk
                if remaining > 0.0001:
                    _key_message(target, spec.key, is_up=False, repeat=repeat_count, timeout_ms=send_timeout_ms)
                    events_sent += 1
                    repeat_count += 1
        else:
            repeat_total = max(1, int(repeat))
            for repeat_index in range(1, repeat_total + 1):
                _key_message(
                    target,
                    spec.key,
                    is_up=False,
                    repeat=repeat_index if repeat_total > 1 else 1,
                    timeout_ms=send_timeout_ms,
                )
                events_sent += 1
        _key_message(target, spec.key, is_up=True, repeat=1, timeout_ms=send_timeout_ms)
        events_sent += 1
        for modifier in reversed(list(spec.modifiers)):
            _key_message(target, modifier, is_up=True, repeat=1, timeout_ms=send_timeout_ms)
            events_sent += 1
    except ThreadStateKeyboardError as exc:
        failure = exc
    except Exception as exc:  # noqa: BLE001
        failure = ThreadStateKeyboardError(
            f"Transient thread-state shortcut failed: {type(exc).__name__}: {exc}",
            reason="thread_state_exception",
            details={"target_hwnd": target, "target_thread": target_tid},
        )
    finally:
        if state_applied:
            restored = bool(api.set_keyboard_state(original_state))
            if not restored:
                restored = bool(api.set_keyboard_state(original_state))
            if not restored:
                restore_errors.append("keyboard_state_restore_failed")
        focus_restored = True
        if attached and focus_redirected:
            focus_restored = _restore_thread_focus(target_tid, prev_active, prev_focus)
            if not focus_restored:
                restore_errors.append("focus_restore_failed")
        if attached:
            try:
                api.attach_thread_input(False, current_tid, target_tid)
            except Exception:
                restore_errors.append("detach_failed")

    severe_restore = [item for item in restore_errors if item in {"keyboard_state_restore_failed", "detach_failed"}]
    if severe_restore or (restore_errors and failure is None and not focus_restored and not all(item == "focus_restore_failed" for item in restore_errors)):
        details = {
            "target_hwnd": target,
            "target_thread": target_tid,
            "restore_errors": list(restore_errors),
            "events_sent": events_sent,
        }
        if failure is not None:
            details["original_reason"] = failure.reason
        raise ThreadStateKeyboardError(
            "The target thread state/focus could not be fully restored"
            + (f" ({', '.join(restore_errors)})" if restore_errors else "")
            + ".",
            reason="restore_failed",
            details=details,
        )
    if failure is not None:
        raise failure
    return {
        "keyboard_state_applied": bool(state_applied),
        "keyboard_state_restored": True,
        "focus_redirected": bool(focus_redirected),
        "focus_redirect_failed": bool(focus_redirect_failed),
        "focus_message_sent": bool(focus_message_sent),
        "focus_restored": bool(focus_restored),
        "focus_restore_errors": list(restore_errors),
        "events_sent": int(events_sent),
        "target_thread_id": int(target_tid),
    }
