# Upstream: CursorTouch/Windows-MCP

- Repository: https://github.com/CursorTouch/Windows-MCP
- License: MIT (see `LICENSE.md` in this directory for the upstream license
  text and copyright notice)
- Baseline version: `0.9.1`
- Local read-only reference (never modified): the installed `windows-mcp`
  package inside the local `uv tool` environment (path varies by machine)

## Borrowing rules

1. This project is an independent MCP server, not a fork or patch of Windows-MCP.
2. Upstream code is only brought into `src/windows_mcp_isolated/` deliberately,
   namespace-isolated, and documented in the table below (upstream path,
   version, destination, what changed).
3. The installed `windows-mcp` package, its `uv tool` environment, its launcher
   and the global OpenCode configuration are never modified.
4. When tracking a newer upstream release, diff against the pinned baseline,
   port only what is needed into this package, and update this file.

## Borrowed code ledger

| Upstream path | Version | Local destination | Adaptation notes |
|---|---|---|---|
| `tools/_snapshot_helpers.py` | 0.9.1 | `compat/snapshot_format.py` | Re-implemented response/label/annotation layout for hidden-desktop capture + UIA data; removed Desktop/DesktopState and PostHog analytics dependencies |
| `desktop/screenshot_file.py` | 0.9.1 | `compat/snapshot_format.py` (`save_screenshot`) | Same save_path semantics: absolute path, timestamped directory save, `.png` suffix, never overwrite existing files |
| `desktop/utils.py` (`repair_surrogates`, `remove_private_use_chars`) | 0.9.1 | `compat/snapshot_format.py` | Extracted as standalone pure text-cleaning helpers |
| `tools/input.py` (`_as_loc`, `_as_bool`, WaitFor argument validation/matching ideas) | 0.9.1 | `compat/input_args.py`, `compat/wait_for.py` | Pure coercion/validation extracted; execution routed to the hidden-desktop worker |
| `tools/snapshot.py`, `tools/input.py`, `tools/app.py`, `tools/multi.py`, `tools/display.py`, `tools/clipboard.py` | 0.9.1 | `tools/*.py` | Tool names, parameter shapes, and descriptions aligned with 0.9.1; execution layer rewritten for the hidden desktop (no analytics wrappers, no system clipboard/global input) |
| `tree/service.py`, `uia/core.py` | 0.9.1 | `runtime/uia.py` (reference only) | Used as a reference for UIA traversal/property/pattern naming; implementation rewritten for the worker STA thread and comtypes FindAll (no upstream file copied) |
| `desktop/service.py`, `desktop/screenshot.py`, `desktop/control*.py` | 0.9.1 | not copied | Desktop-bound capture/input/ownership code is intentionally replaced by the hidden-desktop runtime |
