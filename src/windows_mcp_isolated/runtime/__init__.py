"""Hidden-desktop runtime: worker process, Win32 bindings, PrintWindow capture, UIA, input routing, launching, private clipboard, and browser CDP.

Code in this subpackage never calls input-desktop primitives such as
SetCursorPos, mouse_event, keybd_event, SendInput, or BitBlt(GetDC(NULL)).
"""

__all__: list[str] = []
