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

PySide6 / Qt is available under LGPL-3.0 (or GPL). Using it as a separately
installed Python dependency is compatible with this project's MIT license; if
you repackage the application as a standalone binary, you are responsible for
LGPL compliance (including notices and relinking/replacement rights).
