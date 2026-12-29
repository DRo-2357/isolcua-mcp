# IsolCUA

**AI Computer Use on an isolated hidden Windows desktop** — an independent
open-source MCP server (`isolcua-mcp`).

IsolCUA lets an AI agent operate applications inside a **hidden Win32 desktop**
(`CreateDesktop`) without touching the user's default-desktop mouse, keyboard,
foreground focus, or screen. A native **PySide6 monitor window / system tray**
shows the AI desktop in real time, lets the user approve control requests, and
supports manual takeover.

It can also **share an already-running window on the user's real desktop** with
AI in the background (see `ShareWindow` below): the window is never moved,
restarted, hidden or activated; other windows may cover it without blocking AI
observation or posted-message input (it must not be minimized or hidden); the
request surfaces and focuses the monitor window and is approved by the user or
automatically after a 10 s consent countdown unless denied; the user can revoke
it at any time, and AI yields automatically as soon as the user touches it.

> **Project status:** `0.1.0`, under active development. APIs, tools, and
> behavior may change before a stable release.

> **Relationship to Windows-MCP:** IsolCUA borrows tool semantics and selected
> adapted code from [CursorTouch/Windows-MCP](https://github.com/CursorTouch/Windows-MCP)
> (MIT, baseline `0.9.1`). It is an independent project — **not** a fork, patch,
> or official edition of Windows-MCP. See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

## Features

- **Hidden desktop runtime:** controller/worker lifecycle, two unidirectional
  named-pipe channels, independent frame channel, and Job Object cleanup.
- **Native monitor window + tray:** opens automatically when the isolated
  desktop (隔离桌面), a shared window (共享桌面) or virtual desktop VDD (虚拟桌面VDD)
  needs it; closing the window hides it to the tray. The window and the tray
  "exit" action confirm before stopping the session and restoring shared/VDD
  windows. Debug info is hidden by default (`WMIS_MONITOR_DEBUG=1` enables
  diagnostics).
- **On-demand full-screen preview:** rendering only runs while a viewer is
  visible and connected to that source. Target FPS cap presets are `30` / `10` /
  `5` (default `10`; `WMIS_PREVIEW_FPS` accepts 1–30). They are upper bounds:
  actual FPS is still bounded by hidden-desktop render, shared PrintWindow or
  VDD WGC capture speed (no frame reuse or minimum-FPS fallback). VDD WGC frames
  carry a monotonic sequence number and static-screen keepalives reuse the last
  JPEG without re-encoding or repainting; the same cap applies to shared window
  previews. For Route 3 on a 1920×1080@60 Hz VDD with real Edge video, 1080p /
  720p / 480p at a 30 fps cap measured ~30 fps received / new / painted with
  p95 frame interval ~35–37 ms.
- **Resolution presets:** default `1080p` (16:10 virtual screen 2560×1600 →
  1728×1080), switchable to `720p` (1152×720) or `480p` (768×480); always the
  complete virtual screen, never a cropped single window. Shared window previews
  fit inside the same box without cropping/stretching (shared window native size
  is never upscaled), and the selected preset applies to both sources.
- **AI logical pointer:** when AI holds control, the monitor draws an AI pointer
  and click ripple over the frame (client-side only; never written to screenshots).
  Shared-window views reuse the same overlay: shared `Click/Type/Scroll` update
  the shared session's logical pointer (screen coordinates), so the user sees
  where AI acted without touching the physical cursor.
- **Control consent (Windows-MCP-style):** the user owns control by default.
  AI requests control via `IsolationControl(action='request_control', reason=...)`;
  the monitor shows allow/deny with a countdown (default 10 s). If nobody denies
  and the user does not interact with the screen, AI is granted control
  automatically at the end of the countdown. AI control has no lease timeout
  until the user takes over or the session ends. Manual takeover requires a new
  request from AI.
- **Monitor takeover input:** while the user holds control, the monitor frame
  accepts clicks, drags, wheel, and keyboard input (including IME text). AI
  desktop actions return `CONTROL_REQUIRED` during manual takeover.
- **18 MCP tools** aligned with the Windows-MCP tool surface: UIA snapshots /
  element actions, posted window-message input, and input read-back.
- **Route 2 — shared real-desktop window (`ShareWindow`):** the user can hand an
  already-running window on the real desktop (for example WeChat) to AI without
  moving or restarting it. The window stays on the user's desktop and AI borrows
  it in the background: `PrintWindow` observation plus read-only UIA snapshots,
  and **posted window messages only** for input (no activation, no window
  move/resize/hide/cloak, no UIA writes, no physical mouse/keyboard, no system
  clipboard). `ShareWindow(action='start', window_id=..., placement='keep')` is
  window-level only; `placement='auto'|'virtual'` returns an explicit error
  pointing to `VirtualDesktop`. Use `target="shared:<share_id>"` with
  `Screenshot` / `Snapshot` / `Click` / `Type` / `Scroll`.
- **Route 3 — virtual desktop permission (`VirtualDesktop`, VDD):** permission is
  requested for the **whole virtual display**, not a window (when a signed MttVDD
  virtual display is available and the IsolCUA monitor is running).
  `VirtualDesktop(action='request', scope='observe'|'interact', window_id or
  window_ids=[...] optional)` asks the user for virtual-desktop permission; with
  `window_id` (or batch `window_ids`) it also migrates those windows, without it
  the empty virtual desktop is shared.
  Once the initial virtual-desktop permission is approved, the whole virtual
  display is the authorized AI workspace: all non-shell windows on it (any
  process) may be observed and receive posted input. `VirtualDesktop(action=
  'attach_window', window_id=... | window_ids=[...])` immediately
  migrates/authorizes any user window (no second confirmation; minimized or
  hidden windows are restored directly onto the VDD while their original
  placement is journaled; batch returns per-window results);
  `detach_window` restores one migrated window (or `window_ids` batch) back to
  its original physical placement while the session stays active — it only
  accepts windows listed in `moved_windows`, never AI-launched or native VDD
  windows (use `close_window` or release), and a returned window is not
  re-adopted by same-PID adoption nor treated as `app_window_opened`;
  `minimize_window` / `maximize_window` /
  `restore_window` / `close_window` operate on VDD windows via posted
  `WM_SYSCOMMAND`/`WM_CLOSE`; `launch` starts an app directly on the virtual
  display (`executable`/`name`/`folder_path`; hidden spawn, placed on the VDD and
  shown with `SW_SHOWNOACTIVATE`, with `flash_observed` reported honestly), and
  `release`/`revoke` gives up the session, restores every migrated window to its
  original placement/rect and immediately detaches the virtual display once no
  VDD request/approval/active session remains (AI-launched windows/processes are
  left running and Windows moves them to the physical desktop; restore failures
  keep a retryable `restore_failed` session with the display and VDD PnP device
  left enabled for retry). Because the MttVDD driver always enumerates at least
  one monitor, the default `WMIS_VDD_DEVICE_GATE=auto` also disables the VDD PnP
  device while idle through a restricted one-time-installed helper (so Win+P or
  reboot cannot revive the dormant virtual monitor), re-enabling it only while
  Route 3 needs it; without the helper auto mode falls back to topology-only
  lifecycle and exposes `device_gate.gate_mode="topology-fallback"` + `hint`.
  The whole virtual monitor supports the posted input engine:
  `Click(hold_ms)` (long press; presses directly without a prior hover move so
  Chromium's immediate `WM_MOUSELEAVE` cannot cancel page long-press timers such
  as Bilibili's one-click triple like; corrected `DOWN->UP->DBLCLK->UP`
  double-click), `Move(target='vdd', drag=True, ...)` generic left/middle/right
  drag with MK_* flags and per-step logical pointer updates (a drag with
  `hold_ms > 0` also presses before its first move), `Type(target='vdd',
  mode='insert'|'char')` (EM_REPLACESEL with read-back for EDIT/RichEdit, never
  WM_SETTEXT; per-UTF-16 WM_CHAR streaming), and `Clipboard(target='vdd')`
  (per-session private in-memory clipboard by default, never touching the system
  clipboard; explicit opt-in `use_system_clipboard=True` temporarily
  saves/pastes/restores system clipboard text). `Shortcut(target='vdd')` adds
  `method='auto'|'thread_state'|'posted'` (default `auto`): for `action='press'`
  shortcuts that carry modifiers (Ctrl/Shift/Alt/Win) on any target, or for
  verified Chromium/Edge (`Chrome_*`) and standard EDIT/RichEdit targets,
  `thread_state` transiently attaches to the authorized VDD target thread,
  best-effort focuses the target inside that thread's input queue (never
  `SetForegroundWindow`), sets modifier high bits in the thread keyboard state
  with `SetKeyboardState`, sends the VK/scan-code sequence synchronously with
  `SendMessageTimeoutW`, then restores keyboard state/focus and detaches; if
  `SetFocus` cannot be established a synthetic `WM_SETFOCUS` message is sent to
  the target window before the key sequence (verified on Qt/WeChat: Ctrl+A/C/V
  work without foreground activation; reported as `focus_redirect_failed=true`,
  `focus_message_sent=true`), and if the
  `thread_state` attempt fails (other than `WINDOW_YIELDED`) `auto` falls back to
  `posted` and reports `fallback_reason`. Plain keys on other controls and
  `action='down'/'up'` stay on `posted`. No physical input, system clipboard, UIA
  write or physical foreground activation is used. It refuses shell/controller
  windows and target/same-process foreground or recent physical input
  (`WINDOW_YIELDED`), and `method='posted'` remains available for the legacy
  posted behavior/diagnostics. The entire virtual monitor is captured full-screen with WGC
  monitor capture: same-app popups/menus/dialogs rendered as separate HWNDs on
  that display are part of the picture and clickable, newly opened same-app
  windows on the physical desktop are auto-moved there, migrated windows that
  become minimized/hidden are re-shown on the VDD (unless AI explicitly
  minimized them), the physical primary screen is never captured, and every
  moved window is restored on release/revoke/crash recovery. Use `target="vdd"`
  (or `target="vdd:<session_id>"`) with `Screenshot` / `Snapshot` / `Click` /
  `Type` / `Scroll` / `Move`. In both routes a request surfaces and focuses the
  monitor window; the initial permission stays pending until the **user**
  approves it, or is approved automatically when the consent countdown (default
  10 s) ends unless the user denies it; AI cannot approve itself. The user can
  revoke at any time. Route 2 yields automatically when the target window (or
  another window of the same app) is in the foreground, when physical input was
  just seen, when the window moved/resized, when it is hidden/minimized (for
  example in the tray), or when an action makes the app open a new top-level
  window (call `Snapshot` again to acknowledge it). Route 3 does not yield on
  physical input or any window on its virtual display (the whole VDD is the
  authorized workspace); only a new same-app window that cannot be moved there
  yields. Route 2's window-level observation cannot see or click top-level
  popups/menus/dialogs created as separate HWNDs by the app. All pictures
  (isolated desktop, shared windows and the whole VDD display) are shown inside the
  **single main monitor window** via a fixed **画面路线** selector with exactly three
  entries in order: **隔离桌面** / **共享桌面** / **虚拟桌面VDD** (unavailable routes
  are disabled). The **窗口** dropdown is shown only for 隔离桌面 and 共享桌面: it
  lists isolated-desktop windows (following the AI-active `active_hwnd`) or all
  Route 2 shared windows (following the most recent `last_action_at` / AI action),
  while a user manual choice is kept until the AI-active window actually changes.
  In 虚拟桌面VDD mode both the 窗口 label and dropdown are hidden (full-screen view).
  A manual route choice is never stolen by AI activity on another route; only when
  the selected route becomes unavailable does the monitor fall back in fixed
  priority order (隔离桌面 → 共享桌面 → 虚拟桌面VDD). Shared/VDD frames are streamed
  as binary `frame_meta + JPEG` (with `source="shared"`, `route`, `share_id`,
  logical pointer and state metadata) and paced by the selected FPS cap and
  resolution preset. The real window stays on the user's desktop; the shared view
  never sends monitor input back to it.
- **Single-source rendering:** every frame pixel comes from each window's own
  `PrintWindow(PW_RENDERFULLCONTENT)` bitmap, captured in an independent helper
  process with shared-memory zero-copy buffers. CDP is used only for input,
  DOM snapshots, and navigation — never for pixels.
- **Browser support:** Edge/Chromium launched with a persistent dedicated
  profile and CDP for input, DOM snapshots, and navigation.
- **Automatic tests:** `uv run pytest -q` covers protocol, gating, caching,
  argument coercion, snapshot formatting, control consent, preview scheduling,
  offscreen monitor window, single-source render pipeline, hidden-desktop
  isolation/capture, MCP tool loop, preview control, 1080p/pointer, Edge CDP,
  popup regressions, capture-helper isolation, render pipeline regressions, and
  browser frame stability.

## 三条路线

项目提供三种使用方式，场景不同、价值不重叠：

| 路线 | 名称 | 做什么 | 适合 | 主要限制 / 用户代价 |
|---|---|---|---|---|
| **1** | **隔离桌面** | AI 在 `CreateDesktop` 隐藏桌面里**新开**自己的应用和窗口；UIA/窗口消息/CDP 输入，逐窗 `PrintWindow` 合成画面 | AI 自己开新环境、不触碰用户已有窗口，用户照常使用真实桌面 | 不能实时接管用户正在用的页面（必须新开）；GPU/直绘/部分 WPF/UWP 应用抓不到或点不动；实际帧率受渲染速度限制 |
| **2** | **共享桌面** | `ShareWindow` 借用用户真实桌面已有窗口，窗口级 `PrintWindow` 直抓 + posted 消息输入，**零安装** | 不装任何驱动即可用；实时接管用户已登录的页面/应用 | 窗口级共享：应用新开的独立顶层弹窗/菜单/下拉/对话框（单独 HWND）**不会被捕获或点击**；被遮挡的 Chromium/视频可能停止重绘；GPU/DRM 表面可能抓不到；Qt 自绘（如微信）后台输入未验证；不是隔离（同一真实会话/账号/文件/通知） |
| **3** | **虚拟桌面VDD**（虚拟桌面（VDD）） | 独立权限工具 `VirtualDesktop`：经用户批准使用**整个虚拟显示器**（整屏 WGC monitor 采集；批准后整个虚拟桌面为 AI 工作区，所有非 shell 窗口含其他进程均可观察/posted 输入；`attach_window` 免二次确认即时迁入任意窗口，含最小化/隐藏窗口直接还原到 VDD；支持 VDD 窗口最小化/最大化/还原/关闭）；`target="vdd"`；释放/收回自动还原所有迁移窗口 | 已安装签名版 MttVDD 驱动、需要被遮挡/动态/GPU 页面持续产生高保真新帧，以及需要操作独立弹窗/菜单/对话框的场景 | 需用户一次性**管理员手动安装签名版 MttVDD 虚拟显示器驱动**并配置非主屏扩展（三条路线里系统侵入最重）；窗口会被临时迁移；其他进程窗口在共享屏上会让位；仍不是隔离 |

- **统一口径**：路线 1 统一称 **隔离桌面**（隐藏 `CreateDesktop` 桌面）；路线 2 统一称 **共享桌面**（`ShareWindow` 窗口级共享）；路线 3 统一称 **虚拟桌面VDD**（文档中也写作“虚拟桌面（VDD）”），指**虚拟显示器（VDD）**，不是 Windows 任务视图的“虚拟桌面（Virtual Desktop）”，也不再用来指代路线 1 的隐藏桌面。监控画面路线下拉严格使用 `隔离桌面 / 共享桌面 / 虚拟桌面VDD`。
- **推荐选择**：要实时接管用户正在用的窗口/页面 → 路线 2/3；有条件装 VDD 时**推荐路线 3**（渲染保真、被遮挡仍能出新帧）；没装 VDD 就零配置走路线 2。要让 AI 自己开新环境、完全不影响用户已有窗口 → 路线 1。
- **路径分层**：`ShareWindow` 只负责路线 2 窗口级共享（`placement='keep'`；`auto`/`virtual` 显式报错并提示改用 `VirtualDesktop`，不静默路由/回退）；路线 3 由独立工具 `VirtualDesktop` 申请虚拟桌面权限、用 `target="vdd"` 操作。`WMIS_VDD_MODE` 默认 `prefer`：仅决定 `VirtualDesktop` 是否接受请求（`off` 拒绝、`prefer/require` 在可用时走路线 3，不可用时返回 `VDD_UNAVAILABLE` 并提示路线 2 `ShareWindow`；绝不抓主屏或静默回退）；`ShareWindow` 始终走路线 2。

## 快速开始

> 首次部署（含 MttVDD 虚拟显示器驱动手动安装、OpenCode 项目级配置与验收清单）请直接按 [docs/deployment.md](docs/deployment.md) 操作。

要求：**Windows 11**、**Python >= 3.14**、[`uv`](https://docs.astral.sh/uv/)。需要本机可用桌面会话（隐藏桌面不是服务会话）。

```powershell
uv sync                                        # 安装依赖（FastMCP 4.x + PySide6 + OpenCV 等）
uv run pytest -q                               # 单元 + 集成测试
uv run isolcua-mcp doctor --probe              # 启动隐藏桌面、抓一帧到 .runtime/probe.png
uv run isolcua-mcp serve                       # 启动 MCP（stdio）+ 本地预览服务
uv run isolcua-mcp serve --no-preview
uv run isolcua-mcp shutdown --json             # 运行时自主退出（等价托盘「退出」，不终止 MCP serve 进程）
```

- **`isolcua-mcp shutdown`**（Agent 自主退出）：复用本地预览服务的 loopback `/api/control` `stop`，与托盘「退出」等价——停止隔离桌面 worker、释放全部共享/VDD 会话、还原迁移窗口并 detach 虚拟显示器；**不终止 OpenCode 托管的 `isolcua-mcp serve` 进程**（MCP 与 PreviewServer 继续存活，可再次 `IsolationControl(action='start')`）。选项：`--json` 机器可读输出、`--no-wait` 只发送停止请求立即返回、`--timeout` 总超时秒数（默认 `WMIS_CLI_SHUTDOWN_TIMEOUT` 或 30）。退出码：`0` 成功/本来已停止（幂等），`1` 服务端拒绝或失败，`2` 控制接口不可用/无 `preview-url.txt`/token 失效/非 loopback，`3` 已接受 stop 但等待终态超时；`serve --no-preview`（无预览服务）返回 `CONTROL_UNAVAILABLE`（退出码 2）。CLI 携带 `X-IsolCUA-Source: cli` 触发 `IsolCUA:cli_shutdown` 审计记录，`/api/status` 暴露 `monitor.running/pid`。

- 项目级 `opencode.json` 提供了一个 OpenCode 本地 MCP 配置示例：server key 为 `isolcua`，命令为 `uv run isolcua-mcp serve`，环境变量包含 `WMIS_PREVIEW_FPS=10`、`WMIS_PREVIEW_RESOLUTION=1080p`、`WMIS_MONITOR=on`。该文件只作用于本项目，不代表全局安装。
- 也可部署到**用户级 OpenCode 全局配置**而服务本体仍保留在项目目录：全局 `opencode.json` 用绝对路径调用 `<repo>\.venv\Scripts\isolcua-mcp.exe serve`，并设置绝对 `cwd` 与 `WMIS_RUNTIME_DIR`（详见 [docs/deployment.md](docs/deployment.md#42-可选的用户级-opencode-全局配置)）。项目级同名条目会覆盖全局配置，因此全局条目主要在其它项目目录生效。
- 首次启动隐藏桌面（`IsolationControl(action='start')` 或任意桌面工具自动启动）后，监控窗口自动弹出；启动完成后用户默认持有控制权。
- 监控窗口操作：
  - AI 发起控制申请后，顶部显示申请原因、倒计时与 **允许 / 拒绝**；倒计时结束且无人拒绝、用户也未操作画面时自动允许；
  - AI 发起共享申请时，监控窗口会被自动恢复/显示并聚焦（本来已打开则置前；监控进程已退出而共享申请到达时会重新拉起监控，`WMIS_MONITOR=off` 除外）；顶部显示共享申请、倒计时与 **允许共享 / 拒绝共享**，倒计时结束且未拒绝会自动共享；
  - 工具栏 **画面路线** 下拉框固定只有三项，顺序固定：`隔离桌面`、`共享桌面`、`虚拟桌面VDD`（始终显示；当前不可用的路线置灰不可选，不再动态追加“虚拟桌面 vdd1 / 共享 s1”等项）。切换只改变监控预览订阅，不改变 AI 会话或权限；AI 在其他路线上的动作不会抢走用户手动选择的路线，仅当前路线失效时按 `隔离桌面 → 共享桌面 → 虚拟桌面VDD` 固定优先级回退；无可用路线时显示中性空态；
  - **窗口** 下拉框仅在 `隔离桌面` / `共享桌面` 显示：隔离桌面列出隐藏桌面窗口并跟随 AI 当前活动窗口（`active_hwnd`）；共享桌面列出全部 Route 2 已共享窗口（如 `共享 1 · 微信`），选择即可切换预览，AI 操作另一共享窗口（`last_action_at` 更新）时自动跟随；用户手动选择保持到 AI 活动窗口真正变化为止。`虚拟桌面VDD` 模式隐藏整个“窗口”标签与下拉框，整屏显示虚拟显示器画面；
  - 共享源与虚拟桌面VDD 在主窗口内**只读观察**，不把输入回传给共享窗口，并显示与隔离桌面一致的 AI 逻辑指针/点击涟漪；状态栏按当前路线展示（隔离桌面状态 / `共享桌面：…` / `虚拟桌面VDD：…`），VDD-only 时不再误报“正在启动虚拟桌面…”；
  - **AI 控制中** 时显示橙色状态与 AI 指针；点击 **接管控制** 立即收回控制权，AI 之后的操作被拒绝；
  - **你在控制** 时可直接操作隔离桌面画面；AI 需要继续操作时会重新申请；
  - 分辨率下拉框可选 `1080p` / `720p` / `480p`，帧率上限下拉框可选 `30` / `10` / `5` fps（默认 10），两者对隔离桌面、共享桌面和虚拟桌面VDD画面立即生效；
  - 窗口 X 只隐藏到托盘（托盘可重新打开，各路线会话与监控进程继续运行，不调用停止）；窗口工具栏不设退出按钮，退出统一走托盘菜单「退出」；
  - 托盘图标随状态变色，菜单包含打开窗口、允许/拒绝、接管控制、预览分辨率、帧率上限、**退出**；隔离桌面运行/暂停，或仍有共享会话/虚拟桌面VDD会话/待处理申请时，点击「退出」会先弹出置顶确认框（即使窗口隐藏到托盘），确认后停止会话、收回全部共享与虚拟桌面VDD（被迁移的窗口还原）并整体退出窗口与托盘；没有任何活动时才直接退出监控。
- 本地回环预览页仍保留作为调试入口，地址写入 `.runtime/preview-url.txt`（需要随机 token，仅绑定 `127.0.0.1`）；正常使用请用原生监控窗口。
- 用于调研的历史文档仍保留在 `docs/feasibility-analysis.md`。

## 工具列表

| 类别 | 工具 |
|---|---|
| 隔离管理 | `IsolationStatus`, `IsolationControl(action=start\|pause\|resume\|stop\|cleanup\|request_control)` |
| 共享真实窗口（Route 2） | `ShareWindow(action=list\|start\|status\|release)`（窗口级共享，`placement='keep'`；申请显示/聚焦监控窗口，10 秒倒计时内未拒绝即自动共享；批准/收回入口在监视窗口或本地控制接口；`target="shared:<share_id>"`） |
| 虚拟桌面权限（Route 3） | `VirtualDesktop(action=request\|attach_window\|detach_window\|minimize_window\|maximize_window\|restore_window\|close_window\|launch\|list\|status\|release)`（初始申请整个虚拟桌面权限；批准后 `attach_window` 免二次确认即时迁入任意窗口，虚拟桌面内所有非 shell 窗口自动允许；`launch(executable\|name\|folder_path, args, cwd, wait_timeout, session_id)` 在 VDD 直接开窗；`target="vdd"` 用于 `Screenshot`/`Snapshot`/`Click`/`Type`/`Scroll`/`Move`/`Shortcut`/`Clipboard`） |
| 观察 | `Screenshot`, `Snapshot`（标注 + label 缓存；`use_dom=True` 需已附加 CDP 的浏览器） |
| 输入 | `Click(..., hold_ms)`、`Type(..., mode="insert"\|"char", interval_ms)`、`Scroll`、`Move(..., drag=True, from_loc, button="left"\|"middle"\|"right", steps, hold_ms, duration_ms)`、`Shortcut(target="vdd", action, repeat, hold_ms, loc, label, window_id, method="auto"|"thread_state"|"posted")`、`Wait`、`WaitFor` |
| 应用/显示 | `App`（Route 1 隐藏桌面专用：`launch` / `launch_executable` / `resize` / `switch`）, `DisplayInventory` |
| 批量/剪贴板 | `MultiEdit`, `MultiSelect`, `Clipboard(mode="get"\|"set"\|"paste", target="vdd", text, loc, label, clear, use_system_clipboard)`（默认 Route 1/VDD **私有内存剪贴板**，不碰系统剪贴板；仅 `target="vdd", mode="paste", use_system_clipboard=True` 显式临时使用并恢复系统剪贴板文本） |

工作流与 Windows-MCP 对齐：

1. 启动后调用 `IsolationControl(action='request_control', reason='...')`；
2. 等用户在监控窗口允许，或等倒计时自动允许；用 `IsolationStatus` 确认 `control.owner == 'ai'`；
3. 先 `Snapshot` 拿标注 label，再用 `label=<id>` 或 `loc=[x,y]` 调用 `Click`/`Type`/`Scroll`。label 仅在下一次 `Snapshot` 前有效。

未获控制时桌面工具返回 `CONTROL_REQUIRED`（无申请）或 `CONTROL_PENDING`（等待批准/倒计时）。**AI 不能自行批准申请**；批准/拒绝只存在于受 token 保护的本地窗口控制接口。

## 工作方式

```text
OpenCode ──stdio MCP──▶ controller（用户默认桌面进程）
                          ├─ FastMCP 工具层 + 门控状态机（IsolationSession + control_owner / 控制申请）
                          ├─ PreviewServer + PreviewBroker（按需渲染、帧产出即推送）
                          │      ▲ 回环 WS + token：帧 / 状态 / 输入 / 分辨率 / 控制结果
                          │      │
                          │   PySide6 Monitor（独立进程，用户默认桌面）
                          │      ├─ 单一原生窗口：固定三路线画面下拉（隔离桌面 / 共享桌面 / 虚拟桌面VDD；共享与VDD只读）+ 窗口下拉（仅隔离桌面/共享桌面）+ AI 指针 + 降级描边 + 工具（允许/拒绝、接管、分辨率、帧率上限；退出统一走托盘「退出」）
                          │      ├─ 状态与审批在左；右侧固定宽度信息区：帧率 · 新画面 / 画面未更新 / 降级 N 窗口；共享申请自动唤出/聚焦窗口并显示倒计时
                          │      ├─ FrameDecoder：后台线程解码 JPEG、只保留最新帧（GUI 线程只绘制）
                          │      ├─ 系统托盘：关闭窗口后驻留，可重新唤起；桌面关闭后退出
                          │      └─ 日志只写 .runtime/logs/monitor-<port>.log，默认界面无调试信息
                          ├─ 双单向命名管道（c2w / w2c）+ 独立帧通道（w2c-frames）
                                 │
                                 ▼
                          worker（隐藏桌面 WmIsolated-<pid>-<session>）
                          ├─ 主 UI 线程：UIAutomation（comtypes，STA）、窗口消息、preview.input（不再跑 PrintWindow）
                          ├─ RenderPipeline：快照 diff → 脏判定/遮挡剔除/预算 → numpy 合成 → 未变化短路 → JPEG
                           ├─ CaptureService：IsHungAppWindow 预检、超时杀进程重拉、窗口隔离退避
                           ├─ 帧推送线程：preview 激活期间按 fps 推送帧到帧通道
                          ├─ CDP（仅输入 / DOM 快照 / 导航；不参与画面）
                          ├─ 私有剪贴板 / 应用启动（拒绝 UWP/Store/explorer）
                          └─ 浏览器启动参数禁用遮挡/后台节流（CalculateNativeWinOcclusion 等）
                                  │ 命名管道（JSON 控制）+ 共享内存（位图零拷贝）
                                  ▼
                           capture_helper（独立进程，同一隐藏桌面，继承 Job Object，仅 ctypes）
                           └─ 校验窗口 → rect(before) → 选入本次请求的 DIB → PrintWindow → 位图自检 → rect(after)
```

- **截帧（单一来源）**：`PrintWindow(PW_RENDERFULLCONTENT)` 在**独立采集子进程**中执行，位图直接建在共享内存上（零拷贝）；**每次请求都把该槽位的 DIB 重新选入内存 DC，并在渲染后自检当前位图**（不一致返回 `dib_mismatch`）；采集前后校验窗口矩形，不一致即丢弃（杜绝切换/缩放/弹窗瞬间的撕裂与拉伸）。worker 侧按 Z 序合成（下到上），预览按输出分辨率直接合成；窗口位图按窗口缓存，仅在几何/标题/输入/年龄变化时重采；被上方不透明窗口完全遮挡的窗口本帧跳过；帧签名未变化时复用上一帧 JPEG。**没有第二个来源**：浏览器网页与外框都来自同一个 `PrintWindow` 位图。
- **失败即降级**：采集失败（`PrintWindow` 返回假、几何不一致、槽位自检失败、超时）永不覆盖上一张有效位图；窗口在帧元数据 `degraded_windows` 标注，监控窗口在画面上画橙色虚线描边并在工具条显示"降级 N 窗口"。Chromium 窗口不再回退 legacy `WM_PRINT`（它返回的表面没有浏览器外框）。内容本身**不做**接受/拒绝判断（没有"连续 N 次就接受"的出口）：只有"几何未变却突然整窗变成纯色"会被计数为 `capture_uniform_chromium` 供观测；"刚创建/几何刚变化后的纯色采集"会**重试一次**（`capture_uniform_retry`），重试结果一律采用。
- **挂死隔离**：单窗口 `PrintWindow` 超时（预览 1.0 s / 工具 1.5 s）即杀掉采集子进程并后台重拉，该窗口进入指数退避隔离（0.5→8 s），期间沿用缓存帧并在帧元数据 `degraded_windows` 标注；`IsHungAppWindow` 预检不发消息。工具捕获不再占用 worker 主线程。
- **调度**：顶层窗口按目标帧率**每帧**重采（年龄阈值 = 0.8 × 帧间隔，按帧起点计时）；后台/被遮挡窗口按年龄刷新，并保证至少每 1 s 刷新一次（防饿死）；持续超预算时按 `capture_pressure`（相对帧间隔）放宽年龄。
- **帧通道**：worker 在 preview 激活期间按 fps 自主推送帧到独立管道（写超时即自毁并自动回退 `preview.capture` RPC），控制器不再轮询；`IsolationStatus.preview.diagnostics` 输出帧/采集计数、延迟分位数、helper 状态与隔离窗口列表。
- **画面稳定性**：帧签名使用**内容校验**（不再用对象身份）；工具路径与预览按输出几何隔离缩放缓存；冷启动不缺窗口；WS 重连不停止/重启管线。详见 [docs/implementation-plan.md §14.5 / §15](docs/implementation-plan.md)。
- **1080p**：档位表示最大边界框，2560×1600 隐藏桌面等比缩放：1080p → 1728×1080，720p → 1152×720，480p → 768×480；`WMIS_PREVIEW_MAX_WIDTH` 可作额外宽度上限（默认 0 = 不限制）。
- **AI 指针**：worker 在 AI 的点击/移动/拖拽/滚轮/输入动作时记录虚拟屏坐标；共享会话也在后台 `Click/Type/Scroll` 时记录自己的逻辑指针。帧元数据携带 `pointer {x,y,visible,down,seq,press_seq,press_ts,action,source}`（共享帧为窗口屏幕坐标，配合 `origin_x/origin_y` 与 `capture_width/capture_height` 映射）；监控窗口在隔离桌面 `control_owner=ai` 时绘制指针与点击波纹，接管后隐藏；共享桌面/虚拟桌面VDD 只读显示时始终允许绘制该共享会话的 AI 逻辑指针，不绘制也不移动物理光标。
- **控制申请**：服务端计时，`pending_request` 到期且 `user_active=false` 时自动转为 `owner=ai`；用户点击「拒绝」或倒计时期间在预览画面输入任意桌面操作，都不会自动放行。AI 控制无到期时间；用户 `takeover` 立即收回，`release` 只结束用户输入态，不会把控制权自动交还 AI。
- **路线 2 窗口共享流程（`ShareWindow`）**：`ShareWindow(action='list')` 查看真实桌面候选窗口 → `start(window_id=..., scope='observe'|'interact')` 发起申请（`pending_user_approval`，带 `remaining_seconds` / `expires_at` / `auto_approve` / `route="shared-desktop"` / `share_mode="window"` / `limitations`；监控窗口被唤出/聚焦）→ 监控窗口显示“允许共享 / 拒绝共享”和倒计时；点击后按钮立即禁用并显示“正在共享…”，服务端立即确认 `approving` 并在后台完成授权（返回 `approval` 审计：`state/source(user_click|user_api|auto_countdown)/stages/duration_ms/error`），失败时恢复按钮并显示常驻错误条；倒计时（`WMIS_SHARED_CONSENT_SECONDS`，默认 10 s）到期且未拒绝时自动共享并记录 `Share:approve`（source=`auto_countdown`）与 `Share:auto_approve`（AI 始终不能自行批准）。批准后得到 `share_id`，用 `target="shared:<share_id>"` 调 `Screenshot/Snapshot/Click/Type/Scroll`（scope observe 下输入返回 `SHARE_READ_ONLY`）；监视窗口「收回共享」或用户点目标窗口即收回/让位。`placement='auto'|'virtual'` 显式返回 `INVALID_ARGUMENT` 并提示改用 `VirtualDesktop`，不再走路线 3。共享逻辑在控制器的真实桌面进程运行，隐藏桌面 worker 与共享互不影响；本地控制接口 `/api/control` 的 `approve_share`/`deny_share`/`revoke_share`/`resume_share` 为受 token 保护的用户入口，审批来源与阶段耗时写入 `.runtime/logs/controller.log`。
- **路线 3 虚拟桌面权限流程（`VirtualDesktop`）**：`VirtualDesktop(action='list')` 查看候选窗口与状态 → `VirtualDesktop(action='request', scope='observe'|'interact', window_id=可选)` 申请虚拟桌面权限（请求前自动确保监控运行并挂载 VDD；`WMIS_VDD_MODE=off`/不可用时返回 `VDD_UNAVAILABLE`，不抓主屏、不静默回退）→ 监控窗口显示“允许使用虚拟桌面 / 拒绝虚拟桌面”和倒计时；点击/倒计时走与服务端一致的立即 `approving` + 后台授权流程，监控 UI 显示“正在共享…”并在失败时显示错误条；授权后创建 `VirtualDesktopSession`（`session_id="vdd1"`、`route="shared-vdd"`、`share_mode="virtual-display"`、`capture_backend="wgc-monitor"`、`approved_by` 审计）。可选 `window_id` 会把该窗口迁入虚拟显示器；批准后整个虚拟桌面是授权工作区：所有非 shell 窗口（含其他进程）自动 allowed，`VirtualDesktop(action='attach_window', window_id=...)` 免二次确认即时迁入任意用户窗口（最小化/隐藏窗口直接还原到 VDD，原位置写入 journal），`minimize_window`/`maximize_window`/`restore_window`/`close_window` 可操作 VDD 窗口，`detach_window` 迁回单个窗口，`release` 释放会话并还原全部迁移窗口。整屏 WGC monitor 帧供 `Screenshot(target='vdd')`/`Snapshot(target='vdd')`/预览同源；`Click/Type/Scroll/Move(target='vdd')` 在虚拟显示器 rect 内按 z-order 命中窗口（非 shell 均可 posted 输入）；迁入窗口被最小化/隐藏时自动重新显示到 VDD（AI 主动 `minimize_window` 的除外）；同 PID 新开在物理桌面的窗口自动迁入并记入多窗口 `.runtime/vdd-journal.json`，释放/收回/崩溃恢复逐窗还原。状态见 `IsolationStatus.virtual_desktop`（`pending_request`/`approval`/`sessions`），控制接口提供 `approve_vdd`/`deny_vdd`/`revoke_vdd`/`resume_vdd`/`request_vdd`/`attach_vdd_window`/`detach_vdd_window`。
- **共享窗口/让位仲裁**：每次只读观察或输入前评估：路线 2：目标窗口或同进程窗口在前台（`target_foreground`）、最近 `WMIS_SHARED_YIELD_IDLE_MS` 内有物理输入（`user_input_recent`）、窗口几何与上次 Snapshot 基线不一致（`geometry_changed`）、窗口隐藏/最小化（`window_hidden`，报 `WINDOW_NOT_RENDERABLE`）、动作后同进程出现新的顶层可见窗口（`app_window_opened`，返回 `WINDOW_YIELDED`，调用一次新 `Snapshot` 确认后解除）或无法唯一找回（`window_lost`）。路线 3 虚拟桌面：不因物理键鼠或前台窗口让位；VDD 上所有非 shell 窗口（含同 PID 弹窗与其他进程窗口）都属于授权工作区，直接纳入画面与可点击范围；同 PID 新窗口出现在主屏时自动迁到虚拟桌面并记入 `moved_windows`（迁入失败触发 `app_window_opened` 让位）；迁入窗口被最小化/隐藏时自动重新显示到 VDD（AI 主动 `minimize_window` 除外）；不再有 `foreign_window_on_display` 让位。命中即返回 `WINDOW_YIELDED`/对应错误，隐藏桌面操作不受影响；条件解除后自动回到 `active`。窗口被销毁重建（同 PID + 同窗口类且唯一）时透明重绑并清除标签与几何基线。**遮挡不阻止观察或输入（路线 2）**：输入仅校验落点在共享窗口自己的客户区内，并只遍历共享窗口自己的子窗口树（不查桌面 z-order；跳过 `WS_EX_TRANSPARENT` 渲染表面）：Chromium 的透明 `Intermediate D3D Window` 被跳过，消息落到 `Chrome_WidgetWin_1`；经典控件仍落到按钮/输入框等；被其他窗口（含全屏终端）完全遮挡时仍可后台 `Click/Type/Scroll` 且绝不激活或置前共享窗口；`Screenshot/Snapshot` 仍用 `PrintWindow` 抓窗口自己的位图，并在 `occluded` 字段/文本中提示遮挡（不影响状态）。**路线 3 整屏输入与 Snapshot**：点击/输入/滚轮先在共享虚拟显示器 rect 内按 EnumWindows z-order 找最顶层可见窗口，只允许初始批准/追加批准 PID 的窗口及其 owner/owned 链（菜单/弹窗/对话框）；落点被其他进程窗口覆盖或落在空白/任务栏时返回明确 `UNSUPPORTED_INTERACTION`（绝不向非允许窗口发消息）；命中允许窗口后再下钻其自身子窗口树（跳过 `WS_EX_TRANSPARENT`）换算客户区坐标发 posted 消息。Snapshot 对共享屏内所有可见允许顶层窗口逐一做只读 UIA 遍历并合并标注（统一用虚拟屏屏幕坐标），文本列出当前路线/模式、共享显示器与允许窗口列表；`Screenshot` 返回整屏 WGC 帧（1920×1080，origin 为虚拟显示器左上角）。
- **CDP 稳定性与多标签/多窗口跟随**：CDP 收发分离（独立 writer 线程发送，reader 只读响应）；主线程仅在请求队列空闲时（每 ≥1.5 秒、UIA 超时 0.2 秒）读取浏览器当前选中的 TabItem 并自动重连到对应页面目标，输入热路径不再做任何 UIA/切目标查询；服务端只对无按键的悬停 move 做队列合并，拖拽 move（`buttons != 0`）按顺序全部送入 worker，避免长按拖动丢步；输入超时后也会重连当前活动目标并重试一次。
- **人工接管输入（拖拽/键盘/浏览器外壳）**：页面内点击/拖动/滚轮/键盘走 CDP，并在浏览器窗口移动、缩放、最大化后刷新 CDP 几何缓存；点击页面输入框后普通字符、退格/回车等特殊键与中文输入法提交均正确路由。浏览器地址栏、标签与工具栏通过 UIA 回退聚焦/触发，地址栏与工具栏输入框的文本与退格通过 UI Automation 值写入并回读（首次输入替换地址栏整段内容）；带标题的浏览器气泡（如 Edge「还原页面」）不再被当作模态弹窗吞掉页面点击/移动，弹窗关闭失败时继续正常路由输入，残留的 pointer-swallow/手势状态在新按下、接管时会清理。
- **多浏览器窗口 CDP 跟随**：同一浏览器进程存在多个顶层窗口时，CDP 活动目标解析按 EnumWindows 的 z 序优先选择最顶层浏览器窗口；`App(mode="switch")` 及 CDP AI 点击发现目标窗口不是当前顶层浏览器窗口时会自动重连到该窗口当前选中的标签页，避免切到另一个 Edge 窗口后仍操作旧窗口的页面。
- **AI Computer Use 窗口操控**：`Click` / `Move(drag=True)` 与预览输入共用 `WM_NCHITTEST` 非客户区逻辑：AI 可直接点击标题栏最小化/最大化/关闭、双击标题栏最大化/还原、从标题栏拖动窗口、点击被遮挡窗口的可见区域自动置前激活；`App(mode='switch')` 支持按名称或 Snapshot `window_id` 还原已最小化窗口并置前；CDP 点击/输入/滚轮先校验落点最顶层窗口，避免窗口重叠时把输入穿透到后台浏览器的旧页面。
- **隐藏桌面窗口手动操控**：监控窗口工具栏新增“窗口”下拉列表（来自帧元数据，含已最小化窗口），选择即可把对应窗口还原到前台并激活；在预览画面里拖动窗口标题栏可移动窗口、双击标题栏最大化/还原、拖动边框可调整大小、点击最小化/最大化/关闭按钮直接作用到顶层窗口；点击被遮挡窗口的可见区域会像真实桌面一样把它置前激活。修复监控窗口最小化后无法恢复/无法置前的问题（UI 线程显式清除最小化状态并通过 Win32 置顶再取消置顶把窗口带到前台）。
- **帧率口径**：监控窗口右侧信息区（窗口选择之后、接管控制之前）显示当前活动画面源的两个数——`帧率` = 最近 1 秒收到的帧数（`stale=false` 且序号变化），`新画面` = 其中画面真正变化的帧数（`unchanged=false`）；2 s 没有新帧时显示"画面未更新 Ns"；有降级窗口时显示"降级 N 窗口"。目标帧率上限由工具栏/托盘的 `30 / 10 / 5 fps` 选择（默认 10），同时作用于隔离桌面 worker、共享桌面与虚拟桌面VDD 预览循环；它只是上限，实际帧率仍受渲染/抓取速度限制（`IsolationStatus.preview.fps_target` 为当前上限，`fps_actual` 为实际值）。VDD 预览路径使用 WGC 回调单次 `cv2.cvtColor(BGRA2BGR)` 转换、帧序号 `frame_seq`、0.5 s 低频窗口维护缓存、无新帧时快速返回并对相同帧不重复 MD5/JPEG/解码/绘制；10/5 档在 WGC 回调侧按 Python 门限制，30 档保留 WGC 原生节奏（约 39–44 Hz）并由 30 fps 发送循环限速，避免回调抖动造成 20–27 fps 掉帧。监控端 `FrameDecoder` 用 OpenCV 解码并最多 2 个解码 worker、在工作线程按窗口目标尺寸预缩放，`VideoWidget` 真正绘制时发出 `frame_painted`，`MonitorWindow.stream_metrics()` 可读取 received / new_picture / decoded / painted 计数与 fps；为保持实时性，控制器和监控进程启动时禁用 Windows EcoQoS/Power Throttling 的 execution-speed 节流并固定 OpenCV 单线程（不改变系统电源计划或进程优先级）。状态与审批位于工具栏左侧，信息标签宽度按字体度量一次算定，因此 FPS 数字位数变化不会移动状态、审批或其他按钮；空白的"画面未更新 / 降级"不占位。
- **输入路由**：UIA Patterns（Invoke/Toggle/Select/Value/Scroll 等）→ `PostMessage/SendMessageTimeoutW` 窗口消息 → 浏览器 CDP。**不使用** `SetCursorPos` / `mouse_event` / `keybd_event` / `SendInput` / 默认桌面截屏/系统剪贴板。
- **浏览器**：`App` 启动 Chrome/Edge/Brave 时自动附加固定持久化专用 `--user-data-dir=<runtime>/profiles/persistent-<browser>`、`--remote-debugging-port=0` 与抗遮挡/后台节流启动参数（保留 `--disable-sync` 避免账号同步弹窗），通过 `DevToolsActivePort` 连接回环 CDP；跨会话保留 Cookie、登录状态、历史、扩展与保存的密码自动填充，仍不触碰真实 Edge/Chrome 的用户资料目录。`Snapshot(use_dom=True)` 返回页面 DOM 元素，点击/输入/滚动走 CDP；画面不依赖 CDP。
- **不静默回退**：不支持的应用/操作（GPU 直绘/游戏/Canvas、部分 WPF、Store/UWP、需要真实指针/输入法的控件、依赖系统键盘状态的快捷键等）返回明确的 `Error[CODE]`，绝不退回用户默认桌面执行。共享真实窗口（`ShareWindow`）是**显式、逐窗经用户批准**的独立通道，不是回退。
- **路线 3 整屏共享 PoC 结论（Phase 0）**：① `WindowsCapture(monitor_index=N)` 的 `monitor_index` 是 **1-based 的 EnumDisplayMonitors 顺序**（本机 index 1=主屏 2560×1600，index 2=`\\.\DISPLAY5` 1920×1080），`monitor_index_for_display` 按设备名映射并校验 rect，采集后再校验帧尺寸与显示器 rect 一致；② 整屏 WGC 帧包含虚拟屏壁纸/任务栏/应用窗口，Edge 收藏夹弹出的独立顶层 Chromium 菜单标题 `Chrome_WidgetWin_1`（无标题、owner=主窗口、同 PID）完整出现在整屏帧中；③ 对该 popup HWND 发送 posted `WM_MOUSEMOVE/WM_LBUTTONDOWN/WM_LBUTTONUP` 成功点击「上海海事大学」并触发主窗口跳转，弹窗随即销毁；标准 Win32 对话框/控件沿用已实测可用的 posted 消息与 `WM_SETTEXT`；④ Chromium 菜单通常无可用 UIA 节点，此时按整屏截图坐标点击；**IME 候选窗**可能出现在整屏画面中，但本项目不支持向候选窗发送 posted 输入（明确不保证，不静默声称成功）；⑤ 只抓 VDD 虚拟显示器，绝不抓取主屏；主屏窗口即使 DWM 不可见边框略微越过虚拟屏左缘，也按窗口中心是否在共享屏内判定，不会被误当共享屏窗口。
- **共享真实窗口（路线 2/3）的实测依据与边界**：Phase 0 实测发现隐藏桌面进程**完全无法访问**用户桌面的 HWND（`IsWindow` 为假、UIA 失败），因此共享逻辑运行在控制器的真实桌面进程，而不是隐藏 worker；`DWMWA_CLOAK` 对外部进程返回 `E_ACCESSDENIED`，所以共享窗口**不会被隐藏**，始终留在用户桌面上。标准 Win32 控件的 `PrintWindow`、只读 UIA 树、无激活 `PostMessage` 点击与 `WM_SETTEXT` 输入可用（实测焦点不变）；UIA 的 `ValuePattern.SetValue` 会把目标窗口带到前台，因此共享模式**禁止 UIA 写入**。实测微信（`Weixin.exe`，Qt 自绘 `Qt51514QWindowIcon`）的 UIA 树只有 3 个 Pane、无任何 Pattern：可以抓图观察，但后台消息输入对该类应用**未验证且很可能无效**，能力预检会在 Snapshot 中明确提示；需要在前台/激活才能生效的操作在共享模式下只报错、不抢焦点。共享不是隔离：AI 操作的是用户的真实会话与数据，拒绝/收回靠用户点窗口、监视窗口「收回共享」或直接接管。允许遮挡后的已知边界：被遮挡的 Chromium/Edge 仍接受发往顶层窗口 `Chrome_WidgetWin_1` 的 posted 鼠标消息（透明 `Intermediate D3D Window` 不处理输入，代码遍历共享窗口自己的子窗口树并跳过 `WS_EX_TRANSPARENT` 子窗，消息落到顶层窗口；实测遮挡下点击历史对话/「开启新对话」使地址栏路由变化，会话保持 `active`、前台不变）。**被遮挡/第二桌面 Chromium/Edge 的观察**：共享采集直接对共享窗口顶层调用 `PrintWindow`（`Screenshot`/`Snapshot` 与共享预览均走同一顶层抓取路径，不缓存页面帧、不做子窗口合成覆盖）；实测普通方式启动的 Edge（无任何抗遮挡启动参数）在被监控窗口/其他窗口遮挡以及切到第二虚拟桌面（cloaked）后仍可正常抓取最新页面（点击视频/切换点赞后截图与预览同步更新，会话保持 `active`）。`occluded` 字段与 `Occlusion note` 仅提示客户区中心被其他窗口覆盖，不影响状态；不要求、不检测抗遮挡或 CDP 启动参数。不同浏览器窗口模式的 `PrintWindow` 行为可能不同，若个别应用自身停止重绘，共享模式不会置前窗口去激活它。对部分无焦点输入（如滚轮、文本输入）也可能无响应，页面内控件也可能不在只读 UIA 树中（实测仅到整页 `Document`）；经典 Win32 控件不受遮挡影响。这些属于应用自身行为，共享模式不会置前窗口来“激活”它。

## 已知边界

- 隐藏桌面**不是沙盒**：同账号、同文件系统、同网络。
- AI 指针是**逻辑叠加层**，不代表隐藏桌面或共享窗口里的物理系统光标；纯 UIA Invoke/键盘操作不会产生真实光标轨迹。共享模式的 AI 逻辑指针由后台 `Click/Type/Scroll` 的屏幕坐标驱动，共享画面不显示、也不移动用户的物理光标。它只显示在监控窗口，不写入 `Screenshot` 等工具截图。
- 输入是 UIA + 窗口消息（+ 浏览器 CDP），不是真实键鼠；拖拽、菜单、依赖真实光标/Raw Input 的控件可能不可用或未校验。
- 预览是逐窗 `PrintWindow` 合成（单一来源），不是物理显示器；始终显示完整虚拟屏，不按单窗口裁剪。
- 无响应窗口（模态弹窗、GPU 窗口、卡死应用）不会阻塞管线：采集子进程超时即被杀掉重拉，该窗口进入指数退避隔离并沿用上一张有效位图（帧元数据 `degraded_windows` 标注，监控窗口画橙色描边）；被隔离窗口的画面可能滞后，直到它恢复响应。
- 窗口缓存/遮挡剔除/预算调度会让**未被遮挡但未到刷新年龄**的后台窗口沿用上一帧位图（顶层窗口每帧重采）；工具路径（`Screenshot`/`Snapshot`）会强制刷新所有可见窗口。
- 画面更新频率 = 隐藏桌面渲染速度：最大化 2560×1600 浏览器窗口实测约 8.7 fps（单帧采集 p50 ≈ 83 ms）；即使帧率上限选 30 fps，实际帧率仍受渲染/抓取速度限制（帧不复用，没有最低帧率保底——渲染变慢时画面更新随之变慢，工具条提示「画面未更新 Ns」）。共享窗口预览受 `PrintWindow` 抓取速度影响（每帧直抓顶层位图并按分辨率框缩放）。VDD 预览需要 WGC 原始回调在动态内容上足够高（实测本机 1920×1080@60 Hz VDD、Bilibili 动态视频、`minimum_update_interval_ms=None` 10 s 平均约 39–44 fps）；若驱动/系统使原始回调低于 30 fps，软件管线无法凭空补帧，也不会自动更换采集后端、驱动或抓取主屏。静态页面 WGC 不再产生新帧时只发送 `unchanged=true` 保活帧，不重编码/重绘，也不计入新画面。浏览器窗口刚创建或几何刚变化的瞬间，`PrintWindow` 可能返回纯色表面（Chromium 尚未重绘）；管线对这种情况**重试一次**（`capture_uniform_retry`），仍为纯色则如实显示。
- 预览输入依赖隐藏桌面的 UIA/窗口消息/CDP 能力：浏览器页面内容与经典 Win32 控件可用；浏览器顶栏/地址栏通过 UIA 回退支持聚焦、文本与退格（地址栏特殊快捷键、系统级快捷键等仍受隐藏桌面限制）；中文输入走输入法文本事件（不转发系统剪贴板）。
- 通过浏览器菜单新建/切换标签页后，CDP 仍附着原页面目标，尚未实现多标签目标跟随。
- `App(mode="launch")` 只解析经典 exe（PATH / App Paths），不使用 ShellExecute/Start Menu；Store/UWP/执行别名/`explorer.exe` 明确拒绝。
- 应用自身的 Ctrl+C/Ctrl+V 菜单操作仍可能触及系统剪贴板；本项目的 `Type`/`Clipboard` 默认走私有剪贴板（Route 1 与 VDD 会话私有）。唯一例外是调用方显式传 `Clipboard(target="vdd", mode="paste", use_system_clipboard=True)` 时临时保存/写入/恢复系统剪贴板**文本**（非文本格式不保留；恢复失败返回 `restored=false` 与告警，不静默声称成功）。
- **路线 3 输入能力矩阵与限制**（全部通过 posted/sent 窗口消息，绝不使用物理键鼠/系统剪贴板/UIA 写入）：
  - 标准 Win32 EDIT/RichEdit/Notepad：`Type` 默认 `mode="insert"` 用 `EM_REPLACESEL` 在当前 caret/选区插入并回读校验（不再用 `WM_SETTEXT` 整篇重写）；`mode="char"` 逐 UTF-16 `WM_CHAR`；`Shortcut` 的 `method='posted'` 保留 posted `WM_KEYDOWN/WM_KEYUP`（VK/scan-code/lParam/修饰键顺序均可配置）及其限制：**posted 消息不会更新目标线程的 `GetKeyState`**（fixture 实测 control/shift/alt 均为 false），posted `Ctrl+A` 在 Notepad/EDIT 中被当作普通字符 `a` 插入而非全选；`method='auto'`（默认）或显式 `method='thread_state'` 则通过瞬态目标线程焦点 + `SetKeyboardState` + 同步消息解决组合键——真实 Notepad `RichEditD2DPT` `Ctrl+A` 原生全选（选区 `[0,3]`）；经典 Win32 `EDIT` 原生不实现 `Ctrl+A`，引擎在该标准文本控件 `ctrl+a` 后以同步 `EM_SETSEL(0,-1)` 补充并回读，返回 `text_select_all_fallback=true` / `text_select_all_verified=true`；普通字符/方向键/Backspace/Enter 保持生效；`SetKeyboardState` 仅影响 `GetKeyState`，`GetAsyncKeyState`/Raw Input/DirectInput/游戏/反作弊仍不支持或不可靠；`Clipboard` 私有粘贴仍走插入通道并回读；
  - Edge/Chromium 普通网页控件：点击/右键/中键/滚轮沿用 posted 消息；`Type` 走 posted 消息结果标 `unverified`，页面是否响应由应用决定，需用 `Snapshot` 复核；`Shortcut` 默认 `auto` 对 Chromium/Edge 使用 `thread_state`（显式 `method='posted'` 仅作旧行为诊断）：真实 Edge（当前用户 Bilibili 页面与隔离 Edge profile）实测 `Ctrl+L/T/W/F`、`Ctrl+Shift+T`、`Alt+Left`、`F5`、`F11`、`Ctrl+S`（弹出“另存为”后关闭，无新文件）及普通文本/导航键生效；目标/同进程窗口拥有物理前台或最近有物理输入时返回 `WINDOW_YIELDED`，不抢焦点；结果仍标 `unverified`，需用截图/`Snapshot` 复核；Chromium 独立菜单按整屏坐标点击；私有 `Clipboard` 粘贴是文本插入语义，不触发页面内部 Ctrl+V 逻辑；
  - **Win11 Explorer 桌面弹出菜单**（`Microsoft.UI.Content.PopupWindowSiteBridge`）：posted 鼠标消息不可用，结果附 `limitations=["win11_desktop_popup_posted_mouse_unsupported"]` 与说明；`Shortcut` 的 `auto` 仅对已验证 Chromium/EDIT 启用 `thread_state`，该桌面弹窗仍不支持 posted 鼠标；**Edge/浏览器右键菜单/书签菜单保持支持**；
  - **Explorer OLE 文件拖放**：通用拖动引擎仍会发送同顶层窗口的 down→分段 move→up 序列，但 OLE 拖放可能忽略 posted 消息，返回 `limitations=["explorer_ole_file_drag_may_be_ignored"]`，不作为验收目标（可用剪切/粘贴快捷键替代，绝不回退物理输入）;
  - **DirectInput/Raw Input/游戏/反作弊**：posted 键鼠消息不保证能被读取，明确不支持/不可靠，绝不回退物理输入；Qt/自定义自绘控件只能观察/未验证。**Qt/微信额外边界（2026-12-28 真实 VDD 实测）**：`Weixin.exe`（`Qt51514QWindowIcon`）输入框可接收 `Type(target='vdd')` 的 posted `WM_CHAR` 文本但结果 `unverified`（无回读）；`Shortcut(target='vdd', 'ctrl+enter')` 默认 `auto` 选择 `posted`，`Ctrl` 不生效被当作 `Enter` 直接发送消息而非换行；显式 `method='thread_state'` 在微信窗口无法建立瞬态焦点并返回 `UNSUPPORTED_INTERACTION`（不静默回退）。因此 Qt/微信的组合键、换行、应用级快捷键不在支持范围，其他非白名单应用需单独实测。

- 隐藏桌面 UIA 在部分应用较慢，已带节点预算、超时与重试上限。

## 配置（`WMIS_*` 环境变量）

| 变量 | 默认 | 说明 |
|---|---|---|
| `WMIS_TRANSPORT` | `stdio` | MCP transport（`serve --transport` 优先） |
| `WMIS_PREVIEW` | `on` | 预览开关（`serve --no-preview` 强制关闭） |
| `WMIS_PREVIEW_PORT` | `0` | 0 = 随机空闲端口 |
| `WMIS_PREVIEW_FPS` | `10` | 目标帧率上限，1–30（项目 `opencode.json` 设为 10；界面/运行时预设 `30 / 10 / 5`，实际受渲染速度限制） |
| `WMIS_PREVIEW_MIN_FPS` | `1` | **已废弃**（帧不再复用，无最低帧率保证；保留解析仅为兼容） |
| `WMIS_PREVIEW_RESOLUTION` | `1080p` | 预览档位：`1080p` / `720p` / `480p`，保持比例适应，不裁剪 |
| `WMIS_PREVIEW_MAX_WIDTH` | `0` | 可选的额外预览宽度上限（px），0 = 不限制 |
| `WMIS_PREVIEW_JPEG_QUALITY` | `70` | 预览 JPEG 质量（30–95） |
| `WMIS_PREVIEW_GRACE_MS` | `400` | 最后一个查看者隐藏/断开后的停止宽限期 |
| `WMIS_CAPTURE_HELPER` | `on` | 采集子进程（`off` 退回进程内 `PrintWindow`，无挂死隔离，仅排障用） |
| `WMIS_FRAME_CHANNEL` | `on` | 独立帧通道（`off` 回退到 `preview.capture` 请求/响应） |
| `WMIS_PREVIEW_ADAPTIVE` | `on` | 超预算时放宽后台窗口刷新并用缓存位图缩放过渡（`off` 关闭） |
| `WMIS_PREVIEW_UNCHANGED_INTERVAL_MS` | `0` | 画面未变化时的推送最小间隔（0 = 每帧都推） |
| `WMIS_MONITOR` | `on` | 隔离桌面、共享桌面或虚拟桌面VDD 需要时自动弹出原生监控窗口（`off` 关闭） |
| `WMIS_MONITOR_DEBUG` | `0` | 为 `1` 时监控窗口提供默认隐藏的「诊断」开关 |
| `WMIS_CONTROL_CONSENT_SECONDS` | `10` | AI 控制申请倒计时；到期且无人拒绝、用户未操作时自动允许 AI 接管 |
| `WMIS_SHARED_CONSENT_SECONDS` | `10` | 共享窗口申请倒计时；到期且未被拒绝时自动共享（路线 3 含窗口迁移同样适用，之后仍按用户优先规则自动让位） |
| `WMIS_VDD_MODE` | `prefer` | 路线 3 虚拟桌面（VDD）开关：`prefer`/`require` 在安全 VDD + WGC 可用时允许 `VirtualDesktop` 请求（不可用返回 `VDD_UNAVAILABLE` 并提示路线 2；不静默抓主屏/回退）；`off` 禁用路线 3，`ShareWindow` 路线 2 始终可用 |
| `WMIS_VDD_LIFECYCLE` | `monitor` | VDD 按需挂载策略：`monitor`（监控进程存活期间挂载，退出/停止/崩溃恢复移除）/ `always`（不改拓扑，驱动常驻显示）/ `visible`（仅监控窗口可见且未最小化时挂载） |
| `WMIS_VDD_DEVICE_GATE` | `auto` | VDD PnP 设备门控（仅 `monitor/visible` 托管模式生效）：`auto`（helper 在线则空闲禁用 VDD 设备、Route 3 前启用；未安装则退回 `topology-fallback` 并在状态暴露 hint）/ `helper`（强制要求受限 helper，否则 `VDD_UNAVAILABLE` + 安装提示）/ `topology`/`off`（旧行为，仅 `SetDisplayConfig` detach，不探测/不操作设备） |
| `WMIS_VDD_DEVICE_ENABLE_TIMEOUT` | `10` | 启用 VDD PnP 设备后等待设备 `Status=OK`（以及子显示器枚举，若 `WMIS_VDD_DEVICE_REQUIRE_CHILD=true`）的超时秒数（1–60） |
| `WMIS_VDD_DEVICE_REQUIRE_CHILD` | `true` | 启用设备后是否要求 MttVDD 子显示器设备已枚举并启动为就绪条件 |
| `WMIS_VDD_DISPLAY_DEVICE` / `WMIS_VDD_WIDTH` / `WMIS_VDD_HEIGHT` | `""` / `1920` / `1080` | 可选：显式指定虚拟显示器设备名与推荐分辨率（空 = 自动选择通过安全校验的非主屏虚拟显示器） |
| `WMIS_SCREENSHOT_SCALE` | `1.0` | 截图缩放（0.1–1.0） |
| `WMIS_MAX_IMAGE_SIZE` | `1920x1080` | 截图输出上限 |
| `WMIS_CAPTURE_TIMEOUT` / `WMIS_UIA_TIMEOUT` / `WMIS_STEP_TIMEOUT` | `15` / `30` / `30` 秒 | 各阶段超时 |
| `WMIS_LAUNCH_TIMEOUT` | `15` 秒 | 应用启动后等待隐藏桌面窗口 |
| `WMIS_BROWSER_CDP` | `auto` | `off` / `auto` / `on`（浏览器 CDP 支持） |
| `WMIS_SHARED_YIELD_IDLE_MS` | `500` | 共享窗口：用户最近一次物理输入距今小于该值（毫秒）时 AI 自动让位 |
| `WMIS_SHARED_UIA_TIMEOUT` | `8.0` | 共享窗口只读 UIA 快照超时（秒） |
| `WMIS_RUNTIME_DIR` | `.runtime` | 日志、probe、浏览器 profile 目录（已 gitignore） |
| `WMIS_LOG_LEVEL` | `INFO` | 日志级别 |

运行产物都在 `.runtime/`：`preview-url.txt`、`probe.png`、`logs/worker-<session>.log`、`logs/monitor-<port>.log`、`profiles/persistent-<browser>/`（跨会话保留）；旧版按会话创建的 `profiles/<session>-<browser>/` 在会话停止后清理。

## 仓库结构

```text
src/windows_mcp_isolated/
├─ __main__.py               CLI：serve / doctor / --version
├─ config.py / errors.py / models.py / server.py
├─ tools/                    MCP 工具定义（isolation, snapshot, input, app, display, multi, clipboard）
├─ controller/               会话状态机、门控、控制申请、worker 管理、Snapshot label 缓存、PreviewBroker、
│                            shared_desktop.py（共享真实窗口：真实桌面枚举/审批/让位仲裁/采集/后台消息输入）
├─ bridge/                   双命名管道传输、帧协议、RPC、独立帧通道（frames.py）
├─ runtime/                  worker、Win32 API、窗口枚举、渲染管线（capture.py）、采集子进程
│                            （capture_helper.py / capture_ipc.py / capture_service.py）、
│                            可观测性（diagnostics.py）、UIA、输入路由、启动、剪贴板、CDP
├─ preview/                  回环预览服务 + 调试静态页面
├─ monitor/                  PySide6 原生监控窗口、托盘、回环客户端（独立进程）
└─ compat/                   借用/改编自 Windows-MCP 的纯逻辑（参数、快照格式、WaitFor）
tests/
├─ fixtures/win32_test_app.py  纯 ctypes 标准控件测试窗口（含 --hang 挂死模式）
├─ unit/                     协议、门控、缓存、参数、快照格式、控制申请、预览调度、监控窗口（offscreen）
└─ integration/              隐藏桌面隔离/截帧、MCP 工具闭环、预览控制、1080p/指针、Edge CDP、弹窗回归、
                             采集子进程隔离（test_capture_helper.py）、渲染管线回归（test_render_pipeline.py）
third_party/windows-mcp/     上游 LICENSE、UPSTREAM.md 借用台账
.github/                     Issue/PR 模板与 Windows CI
docs/
├─ implementation-plan.md    详细完整落地方案
└─ feasibility-analysis.md   调研与可行性分析（历史依据）
LICENSE                      MIT License
THIRD_PARTY_NOTICES.md       第三方来源与依赖许可证声明
CONTRIBUTING.md / SECURITY.md
```

## 文档

| 文档 | 内容 |
|---|---|
| [docs/deployment.md](docs/deployment.md) | 完整部署指南：环境、`uv sync`、MttVDD 驱动安装与配置（安装器 / Driver.Only 手动路线）/验证/回滚、受限 VDD 设备 helper 提权安装与卸载、OpenCode 项目级与用户级 MCP 配置、端到端验收清单与故障排查 |
| [docs/implementation-plan.md](docs/implementation-plan.md) | 目标与验收、架构、模块落点、协议、工具面、借用/同步、里程碑、测试验收与风险 |
| [docs/feasibility-analysis.md](docs/feasibility-analysis.md) | 调研与可行性分析（历史依据，个人环境信息已脱敏） |
| [AGENTS.md](AGENTS.md) | 项目硬约束与工程约定（含公开推送约束） |
| [CONTRIBUTING.md](CONTRIBUTING.md) | 开发环境、测试与提交规范 |
| [SECURITY.md](SECURITY.md) | 安全问题报告方式与边界说明 |
| [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) | 第三方来源与许可证声明 |
| [third_party/windows-mcp/UPSTREAM.md](third_party/windows-mcp/UPSTREAM.md) | 上游基线、借用记录与同步规则 |

## 许可证与第三方声明

本项目以 [MIT License](LICENSE) 开源。改编自 CursorTouch/Windows-MCP 的代码
仍归其原作者所有，并沿用 MIT 许可，详见
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) 与
[`third_party/windows-mcp/LICENSE.md`](third_party/windows-mcp/LICENSE.md)。
运行依赖（包括以 LGPL-3.0 许可的 PySide6）独立安装、不打捆进本仓库。

## 路线 3：虚拟桌面VDD（虚拟桌面（VDD））权限模式（推荐升级项）

> **必须先安装驱动才能使用**：路线 3 依赖用户手动安装的已签名 **Virtual-Display-Driver（MttVDD）** 驱动。本项目和 `isolcua-mcp` **不包含、不自动安装驱动、运行时绝不自动提权/弹 UAC、也不会修改系统策略/Test Signing/Secure Boot**。唯一可选的提权组件是用户**一次性手动**以管理员 PowerShell 安装的受限 VDD 设备 helper（`scripts/install-vdd-device-helper.ps1`：`C:\Program Files\IsolCUA\vdd-helper\` 仅管理员可写 + 当前用户只读执行，计划任务 `IsolCUA VDD Device Helper` 最高权限运行，命名管道 `\\.\pipe\wmis-vdd-device-helper` 仅当前用户可访问，白名单命令 `ping/status/enable/disable`，只能开关安装时确认的唯一 `Virtual Display Driver` PnP 实例）；MCP 服务本体、监控进程和 `.venv` 仍以普通用户运行，运行时通过受限管道调用 helper，不发自身提权、不弹 UAC、不执行用户可写目录代码。路线 3 是三条路线里系统侵入最重的，这也是它不能取代路线 2 的原因：未安装驱动或未启用虚拟显示器时，`VirtualDesktop` 返回明确的 `VDD_UNAVAILABLE` 并提示改用路线 2 `ShareWindow`（绝不静默抓主屏或回退）；`WMIS_VDD_MODE=off` 完全禁用虚拟桌面路径。

**路径分层**：路线 2 `ShareWindow` 保持窗口级共享（`placement='keep'`；`auto`/`virtual` 显式报错并提示改用 `VirtualDesktop`）。路线 3 的权限与操作单元是**整个虚拟桌面（虚拟显示器）**：`VirtualDesktop(action='request')` 申请虚拟桌面权限，`target="vdd"` 操作；不再以锚点窗口为会话中心。条件允许时推荐路线 3：被遮挡的 Chromium/动态页面仍能持续产生新帧，并可操作系统级弹窗/菜单/对话框。

- **驱动要求**：先从 [Virtual-Display-Driver Releases](https://github.com/VirtualDrivers/Virtual-Display-Driver/releases) 手动下载签名版并安装（管理员/UAC）；项目只读探测已安装驱动，不打包也不自动安装；详细部署步骤见 [docs/deployment.md](docs/deployment.md)；
- **按需挂载（默认 `WMIS_VDD_LIFECYCLE=monitor`）**：虚拟显示器只在 Route 3 需要时通过 Windows 显示拓扑 API（`SetDisplayConfig`，非管理员）挂载；监控退出（托盘「退出」/`IsolationControl stop`/服务停止/监控进程退出）/最后一个 VDD 会话释放或崩溃恢复时从活动拓扑移除，避免平时鼠标滑入虚拟桌面。`always` 保留旧行为（不改拓扑、不操作设备），`visible` 为可选增强（窗口隐藏到托盘即移除）；
- **VDD 设备门控（默认 `WMIS_VDD_DEVICE_GATE=auto`）**：MttVDD 驱动只要 PnP 设备启用就至少枚举 1 个虚拟显示器（驱动源码/管道无 unplug 命令），只做 `SetDisplayConfig` detach 时用户按 `Win+P → 扩展` 或重启会再次把虚拟屏拉回活动拓扑。安装受限 helper 后，IsolCUA 全生命周期接管 `ROOT\DISPLAY\0000`（`Virtual Display Driver`）：空闲/最后一个 VDD 会话结束时按 **先还原迁移窗口 → 再验证拓扑 detach → 最后禁用 PnP 设备** 的顺序停用；`VirtualDesktop(request)` 前先启用设备并等待 `Status=OK` + 子显示器枚举就绪，再挂载拓扑（兼容启用后 Windows 自动激活 VDD 与目标 ID 变化后的动态重建）。`restore_failed` 或 `.runtime/vdd-journal.json` 仍有未还原失败条目时**绝不静默 detach/禁用设备**，保留 VDD 与设备启用可重试并暴露错误。helper 未安装/未运行时 `auto` 退回旧拓扑行为并暴露 `device_gate.gate_mode="topology-fallback"` + `hint`；`WMIS_VDD_DEVICE_GATE=helper` 强制要求 helper（否则 `VDD_UNAVAILABLE` 含安装提示）；`topology`/`off` 不探测/不操作设备；`always` 不操作设备。安装命令（仅一次，管理员 PowerShell）：`powershell -ExecutionPolicy Bypass -File scripts\install-vdd-device-helper.ps1`；卸载 `scripts\uninstall-vdd-device-helper.ps1`（默认先恢复设备 Enabled，`-Status` 只读检查）；
- 在 Windows 设置中配置一块**非主屏、扩展模式、与物理屏不重叠**的虚拟显示器（推荐 1920x1080 @ 60Hz、100% 缩放）；`monitor` 模式下监控启动时会按保存的拓扑自动挂载/恢复位置（如 `2560,0`）；
- `VirtualDesktop(action='request', scope='observe'|'interact', window_id=可选, window_ids=[...]=可选)`：监控窗口自动唤起并显示 **10 秒倒计时**与“允许使用虚拟桌面 / 拒绝虚拟桌面”；初始权限仍需用户批准（AI 不能自行批准）；若无窗口参数则授权空虚拟桌面，若带 `window_id` 或批量 `window_ids`（与 `window_id` 互斥，也接受 JSON 列表字符串）则同时迁移这些窗口：全部候选先校验（任一非法整体失败且不产生 pending），监控审批提示列出多窗口标题/exe/PID 摘要，批准后逐窗迁入并返回逐窗结果（个别失败不回滚已成功窗口，不阻塞其他窗口）；批准后整个虚拟桌面即为 AI 授权工作区：
  - `VirtualDesktop(action='attach_window', window_id=... | window_ids=[...])` **免二次确认、立即生效**，可将任意用户窗口（任意进程）迁入 VDD；最小化/隐藏窗口会直接还原并放到 VDD，原始最小化/隐藏状态与原位置保存在 journal，释放/收回时按原状态还原；`window_ids` 批量返回 `windows:[{window_id,hwnd,ok,status,error,code}]` 与 `attached_count/already_allowed_count/failed_count`，单窗旧格式保持不变；
  - `VirtualDesktop(action='detach_window', window_id=... | window_ids=[...], session_id=可选)` 可把**已迁入窗口**（`moved_windows`）单个/批量返还到原物理位置而不结束 VDD 会话：仅接受由 `attach_window`/`request` 从物理桌面迁入的窗口；AI `launch` 的窗口或本就在 VDD 上的窗口明确报 `UNSUPPORTED_INTERACTION`（提示用 `close_window` 或整收回）；返还成功的窗口记入会话 `returned_windows`/`returned_window_ids`，同 PID 多窗口时该窗口不会被自动采纳逻辑拉回，也不会误触发 `WINDOW_YIELDED`，后续显式 `attach_window` 重新迁入会清除标记；审计 `VirtualDesktop:detach_window`（`source=ai|user_click`）并发出 `vdd_detach_window` 事件；监控窗口在 VDD 会话激活时显示「返还窗口」下拉与「返还所选窗口」按钮（仅列 `moved_windows` 不含 launched；失败显示常驻错误条），「收回虚拟桌面」仍整收回全部；
  - VDD 上所有非 shell 窗口（其他进程的已有/新窗口同样）自动 allowed，可观察并接收 z-order 路由的 posted 输入，不再因 foreign 窗口让位；
  - `minimize_window` / `maximize_window` / `restore_window` / `close_window` 对 VDD 窗口执行窗口级操作（posted `WM_SYSCOMMAND` / `WM_CLOSE`）；
  - 迁入窗口若被用户/系统最小化或隐藏，AI 会在评估/操作前自动将其重新显示到 VDD（AI 通过 `minimize_window` 主动最小化的窗口除外，直到 `restore_window`/`maximize_window`/`close_window`）；
  - 同 PID 新窗口在物理桌面打开时自动迁入 VDD；
  - `VirtualDesktop(action='launch', executable|name|folder_path, args, cwd, wait_timeout, session_id)` 在已批准且 `scope='interact'` 的活动会话内直接于 VDD 开窗：优先以 `STARTF_USESHOWWINDOW + SW_HIDE` 启动、在创建后立即放到 VDD、再用 `SW_SHOWNOACTIVATE` 无激活显示（不调用 `SetForegroundWindow`/物理输入）；应用无视隐藏自行显示时如实返回 `flash_observed=true`；新进程的 Job 仅在启动超时/放置失败时清理，**不设 kill-on-close**，收回/释放时不关闭已成功启动的窗口/进程（Explorer 目录启动复用 shell，绝不杀 `explorer.exe`）；`launched_windows`/`launched_pids` 记录在会话 `status` 中，不写入 journal 的还原列表。
- **收回/释放语义（`release` / 监控「收回虚拟桌面」 / `shutdown` / 托盘退出）**：收回 = 先还原迁移窗口 → 再立即关闭虚拟显示器（detach，验证通过后）→ 最后禁用 VDD PnP 设备（helper 门控激活时）+ 同步收回控制权限；无活动 VDD 会话/待审批即 detach+禁用设备（即使隔离桌面或监控窗口仍在运行，下次 `request` 自动启用设备并重新 attach）；被迁移窗口仍按保存的原 placement/rect 还原原位置；AI `launch` 启动的窗口/进程**不主动关闭**，detach 后由 Windows 自动挪到物理桌面继续存在；还原失败的会话保留为 `restore_failed`（journal 保留、approval 记录 `released_at/release_reason`，**虚拟显示器与 VDD 设备保持启用/挂载不 detach/不禁用**），可再次 `release`/`revoke` 重试；`VirtualDesktop(action='release')` 在 `ok=false` 时抛 `VDD_RESTORE_FAILED`，HTTP `revoke_vdd` 返回 409 + `details`，监控错误条显示失败详情并保留「收回」按钮供重试；启动 reconcile 在 journal 仍有未还原失败条目不静默 detach/禁用设备，`doctor --vdd-attach-probe` 探测后恢复探测前的设备启用状态。
- 采集使用 `WgcMonitorSession`（`monitor_index` 1-based EnumDisplayMonitors 顺序，按设备名映射并校验 rect 与帧尺寸）抓整屏，Screenshot/Snapshot/预览同源；同一虚拟显示器只保留一个虚拟桌面会话；整屏捕获不可用时审批失败（不迁窗口、不抓主屏）。
- 结果暴露 `route="shared-vdd"`、`route_name="虚拟桌面 (Route 3, VDD 整屏共享)"`、`share_mode="virtual-display"`、`capture_backend="wgc-monitor"`、`display`（device/rect/work_rect/attached/monitor_index）、`allowed_pids`、`allowed_windows`、`moved_windows`、`approved_by`、`limitations`；`IsolationStatus.virtual_desktop` 同步返回审批审计（`approval`）与 VDD 生命周期状态（`vdd.lifecycle`）。
- 释放/收回时恢复所有被迁移窗口的 `WINDOWPLACEMENT`/原矩形并清理 `.runtime/vdd-journal.json`（多窗口记录按 session 存多条，崩溃恢复逐窗还原，部分失败保留失败记录与 `restore_failed` 会话供下次重试）；`VirtualDesktop(action='launch')` 启动的窗口/进程不会被主动关闭，detach 后由 Windows 落到物理桌面。
- 输入：`target="vdd"` 支持 `Click(..., hold_ms)`、修正后的双击序列 `DOWN→UP→DBLCLK→UP`、`Move(..., drag=True, from_loc, button, steps, hold_ms, duration_ms)` 通用左/中/右拖动（同顶层窗口/VDD 边界校验、每步更新监控逻辑指针、越界先发 button-up）、`Type(..., mode="insert"|"char", interval_ms)`（EDIT/RichEdit 用 `EM_REPLACESEL`+`EM_GETSEL/GETTEXT` 回读；非编辑/自定义控件逐 UTF-16 `WM_CHAR` unverified）、`Shortcut(target="vdd", action="press"|"down"|"up", repeat, hold_ms, loc, label, window_id, method="auto"|"thread_state"|"posted")`（`auto`/`thread_state` 对 Chromium/Edge 与 EDIT/RichEdit 使用瞬态目标线程焦点+键盘状态+同步消息，经典 EDIT 的 `Ctrl+A` 以 `EM_SETSEL` 回读补充；`posted` 保留 VK/scan-code/extended lParam、跨调用 `pressed_keys`）、`Clipboard(target="vdd", mode="get"|"set"|"paste", use_system_clipboard=False)`；能力矩阵与限制见上文「已知边界」。
- `isolcua-mcp shutdown` CLI：见「快速开始」；与托盘退出等价，不终止 `isolcua-mcp serve` 进程。
- 已知边界：整屏共享只针对 VDD 虚拟显示器且绝不抓取物理主屏；批准后 VDD 上所有非 shell 窗口（含其他进程）都可观察和接收 posted 输入（这是“整个虚拟桌面权限”的语义，不再有 `foreign_window_on_display` 让位）；同 PID 新窗口迁移失败返回 `WINDOW_YIELDED`（`app_window_opened`）；最小化/隐藏窗口迁入后直接显示在 VDD，AI 主动最小化的 VDD 窗口不会自动恢复直到调用 `restore_window`/`maximize_window`/`close_window`；空虚拟桌面仍可观察/截图；IME 候选窗可能可见但不支持 posted 点击；Windows 虚拟桌面切换（窗口 cloaked，不能迁入 VDD）、`WDA_EXCLUDEFROMCAPTURE`/DRM/独占全屏仍受限；虚拟显示器不是输入/焦点隔离，后台输入仍以 posted/sent 消息为主（不碰物理键鼠/系统剪贴板，不做 UIA 写入，不抢物理屏前台焦点）；唯一经用户批准的边界例外是 `Shortcut` 的 `thread_state/auto` 目标线程瞬态焦点与键盘状态（`AttachThreadInput + SetFocus + SetKeyboardState + SendMessageTimeout`，`finally` 恢复并 detach）。

相关环境变量：`WMIS_VDD_MODE`（`off`/`prefer`/`require`，默认 `prefer`）、`WMIS_VDD_LIFECYCLE`（`monitor`/`always`/`visible`，默认 `monitor`）、`WMIS_VDD_DEVICE_GATE`（`auto`/`helper`/`topology`/`off`，默认 `auto`）、`WMIS_VDD_DEVICE_ENABLE_TIMEOUT`（默认 `10` 秒）、`WMIS_VDD_DEVICE_REQUIRE_CHILD`（默认 `true`）、`WMIS_VDD_DISPLAY_DEVICE`（默认空 = 自动选择安全虚拟显示器）、`WMIS_VDD_WIDTH`、`WMIS_VDD_HEIGHT`。`isolcua-mcp doctor` 输出 `vdd`（显示器探测）、`vdd.lifecycle`（`attached`/`attach_supported`/`detached_supported`/`lifecycle_mode`/`last_error`/拓扑快照）、`vdd.device_gate`（`gate_mode`/`configured_mode`/`fallback`/`helper_installed`/`helper_online`/`instance_id`/`status`/`disabled`/`enabled`/`child_monitor_present`/`hint` 等）与 `wgc`；`--vdd-attach-probe` 可做可恢复的挂载/移除探测（结束后同时还原探测前设备启用状态；默认不改变用户拓扑）。`isolcua-mcp shutdown` 在门控生效时会等待 `vdd_attached=false` 且设备已禁用并返回 `device` 摘要；`topology/off` 或 `topology-fallback` 跳过设备等待。`windows-capture` 是 Python 依赖（由 `uv sync` 安装），但**虚拟显示器驱动必须另行手动安装**；受限 VDD 设备 helper 也需用户一次性以管理员 PowerShell 运行 `scripts\install-vdd-device-helper.ps1` 安装（详见 `docs/deployment.md`）。