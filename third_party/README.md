# Third-party notices

This project borrows concepts and selected adapted code from open-source
projects. Borrowed code keeps its upstream license text and is listed in the
corresponding subdirectory. A consolidated summary and the upstream MIT text
are also kept in [`../THIRD_PARTY_NOTICES.md`](../THIRD_PARTY_NOTICES.md).

| Project | License | Baseline | Status |
|---|---|---|---|
| [CursorTouch/Windows-MCP](https://github.com/CursorTouch/Windows-MCP) | MIT | 0.9.1 | Reference baseline; selected snapshot/argument/save_path helpers adapted into `compat/`; tool contracts aligned; no runtime import of the installed package |

The installed `windows-mcp` distribution is treated as a read-only reference
and is never modified, patched, or imported at runtime by this project.
