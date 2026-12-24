# Virtual-display / WGC references

This directory records the provenance and borrowing status of the optional
virtual-display (VDD) shared-window mode. **No upstream source code is copied
into this repository.** The project uses a user-installed Windows driver and a
separately installed Python package through their public interfaces.

## References

| Project | Repository | License | Role | Status |
|---|---|---|---|---|
| VirtualDrivers/Virtual-Display-Driver (MttVDD) | https://github.com/VirtualDrivers/Virtual-Display-Driver | MIT | Optional signed Windows indirect display driver (IddCx) providing the extended virtual monitor for `WMIS_VDD_MODE=prefer\|require` | Not bundled; user installs/removes manually via the upstream release package; project only probes/uses the installed display through standard Windows APIs |
| NiiightmareXD/windows-capture | https://github.com/NiiightmareXD/windows-capture | MIT | Python WGC package used by `src/windows_mcp_isolated/runtime/wgc_capture.py` | Installed separately from PyPI as a normal dependency; not vendored |
| OBS Studio (`libobs-winrt/winrt-capture.cpp`, `plugins/win-capture/window-capture.c`) | https://github.com/obsproject/obs-studio | GPL-2.0-or-later | Behavior reference for WGC session setup: `CreateForWindow`, `GraphicsCaptureAccess` Borderless, `MinUpdateInterval`, frame-pool size 2, client-area cropping | Reference only; no source code copied. The Python wrapper was written independently against `windows-capture` and the public Windows.Graphics.Capture API |
| Microsoft Windows.Graphics.Capture documentation | https://learn.microsoft.com/windows/uwp/audio-video-camera/screen-capture | Microsoft docs | Public API reference | Not a code source |

## Borrowing ledger

| Upstream path | Version | Local destination | Adaptation notes |
|---|---|---|---|
| — | 26.12.3 release (driver) | no source copied | Driver is an external prerequisite installed by the user; project detects the virtual monitor and moves windows using Win32 APIs. Its MIT license is reproduced in `LICENSE.md` for notice purposes only (not bundled or redistributed). |
| `windows-capture` PyPI package | 2.0.1 | `runtime/wgc_capture.py` (thin wrapper only) | Wrapper creates an event-driven `WindowsCapture(window_hwnd=..., cursor_capture=False, draw_border=False, minimum_update_interval=...)` session and stores the latest BGR frame. Package source itself is not copied. |
| OBS `libobs-winrt/winrt-capture.cpp`, `plugins/win-capture/window-capture.c` | current `master` (reference) | none | Used only to understand the WGC lifecycle and select API parameters; no OBS code copied. |

## Runtime behavior / user-visible requirement

- The VDD mode **requires the MttVDD driver to be installed separately by the
  user** (admin/UAC). IsolCUA never downloads, installs, elevates, or modifies
  Test Signing / Secure Boot settings.
- Without an installed and enabled safe virtual monitor, `WMIS_VDD_MODE=prefer`
  falls back to the existing PrintWindow shared-window path and
  `WMIS_VDD_MODE=require` reports `VDD_UNAVAILABLE` with the probe reason.
- Removal: uninstall the MttVDD driver through its control app / Windows Apps
  or Device Manager; the project itself leaves no driver behind.
