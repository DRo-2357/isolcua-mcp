# Third-party notices

This project borrows concepts and selected adapted code from open-source
projects. Borrowed code keeps its upstream license text and is listed in the
corresponding subdirectory. A consolidated summary and the upstream MIT text
are also kept in [`../THIRD_PARTY_NOTICES.md`](../THIRD_PARTY_NOTICES.md).

| Project | License | Baseline | Status |
|---|---|---|---|
| [CursorTouch/Windows-MCP](https://github.com/CursorTouch/Windows-MCP) | MIT | 0.9.1 | Reference baseline; selected snapshot/argument/save_path helpers adapted into `compat/`; tool contracts aligned; no runtime import of the installed package |
| [VirtualDrivers/Virtual-Display-Driver](https://github.com/VirtualDrivers/Virtual-Display-Driver) | MIT | 26.12.3 release | Optional user-installed virtual display driver (MttVDD); not bundled, not auto-installed; no source copied |
| [NiiightmareXD/windows-capture](https://github.com/NiiightmareXD/windows-capture) | MIT | 2.0.1 | Separately installed Python WGC dependency used by `runtime/wgc_capture.py`; not vendored |
| [OBS Studio](https://github.com/obsproject/obs-studio) | GPL-2.0-or-later | reference only | WGC session lifecycle reference; no code copied |

The installed `windows-mcp` distribution is treated as a read-only reference
and is never modified, patched, or imported at runtime by this project.
See [`virtual-display/UPSTREAM.md`](virtual-display/UPSTREAM.md) for the VDD/WGC
borrowing ledger.
