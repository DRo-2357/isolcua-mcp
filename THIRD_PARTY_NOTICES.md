# Third-party notices

IsolCUA (`isolcua-mcp`) is an independent open-source project. It is not
affiliated with, endorsed by, or a fork of Windows-MCP. The project borrows
ideas and selected adapted code from the open-source projects listed below;
those portions remain under their original licenses.

## CursorTouch/Windows-MCP 0.9.1

- Repository: https://github.com/CursorTouch/Windows-MCP
- Baseline version: `0.9.1`
- License: MIT
- Copyright: Copyright (c) 2025 JEOMON GEORGE
- Local license copy: `third_party/windows-mcp/LICENSE.md`
- Provenance and borrowing ledger: `third_party/windows-mcp/UPSTREAM.md`

Adapted portions include snapshot formatting/labels/save-path helpers
(`src/windows_mcp_isolated/compat/snapshot_format.py`), argument coercion and
WaitFor validation helpers (`compat/input_args.py`, `compat/wait_for.py`), and
tool names/parameter shapes aligned with the upstream tool surface. The
installed `windows-mcp` distribution is treated as a read-only reference and is
never modified, patched, or imported at runtime by this project.

```text
MIT License

Copyright (c) 2025 JEOMON GEORGE

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## Runtime dependencies

The project depends on third-party Python packages installed separately rather
than vendored into this repository. Their licenses remain with their respective
authors. At the time of writing the runtime dependencies are:

| Package | License |
|---|---|
| FastMCP / fastmcp-slim | Apache-2.0 |
| PySide6-Essentials / shiboken6 | LGPL-3.0-only OR GPL-2.0-only OR GPL-3.0-only |
| numpy | BSD-3-Clause (with bundled components under 0BSD, MIT, Zlib, CC0-1.0) |
| opencv-python-headless | Apache-2.0 |
| Pillow | MIT-CMU |
| pywin32 | PSF-2.0 |
| comtypes | MIT |
| click | BSD-3-Clause |
| starlette | BSD-3-Clause |
| uvicorn | BSD-3-Clause |
| websockets | BSD-3-Clause |
| windows-capture | MIT |

PySide6 / Qt is available under LGPL-3.0 (or GPL). Using it as a separately
installed Python dependency is compatible with this project's MIT license; if
you repackage the application as a standalone binary, you are responsible for
LGPL compliance (including notices and relinking/replacement rights).

## Virtual-display / WGC references (no upstream source code copied)

These projects informed the optional virtual-display (VDD) shared-window mode.
No source code from them is vendored or copied into this repository; the
virtual-display driver is installed separately by the user and is not
redistributed by IsolCUA.

### VirtualDrivers/Virtual-Display-Driver (MttVDD)

- Repository: https://github.com/VirtualDrivers/Virtual-Display-Driver
- Role: optional, user-installed signed Windows indirect display driver
  (`MttVDD`) used by `WMIS_VDD_MODE=prefer|require` to expose a virtual
  monitor for shared windows
- License: MIT (Copyright (c) 2024 Virtual Display), see
  `third_party/virtual-display/LICENSE.md`
- Status: **not bundled and not installed automatically**; the project only
  detects/uses an already-installed driver through standard Windows display
  APIs. Driver installation and removal remain explicit user actions.

### NiiightmareXD/windows-capture

- Repository: https://github.com/NiiightmareXD/windows-capture
- Role: separately installed Python dependency (`windows-capture`) used by
  `runtime/wgc_capture.py` for Windows.Graphics.Capture (WGC) frame capture
- License: MIT (installed from PyPI; not vendored)
- Source: https://pypi.org/project/windows-capture/

### OBS Studio (reference only)

- Repository: https://github.com/obsproject/obs-studio
- Role: behavior reference for the Windows.Graphics.Capture lifecycle
  (`libobs-winrt/winrt-capture.cpp`, `plugins/win-capture/window-capture.c`:
  `CreateForWindow`, Borderless capture access, `MinUpdateInterval`,
  frame-pool size 2, client-area cropping)
- License: GPL-2.0-or-later (OBS Studio)
- Status: **reference only — no OBS code was copied into this project.**
  The Python WGC wrapper was written independently around the separately
  installed `windows-capture` package and the public Windows.Graphics.Capture
  APIs.

See `third_party/virtual-display/UPSTREAM.md` for the borrowing ledger.
