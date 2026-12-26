# 项目约定（IsolCUA / isolcua-mcp）

## 项目定位（硬约束）

- 本项目是一个**独立开源、面向 GitHub 公开发布的 MCP Server**：对外名称 **IsolCUA**，发行名与命令 `isolcua-mcp`，Python 导入包名仍为 `windows_mcp_isolated`。
- 项目**仍在构建中**（`0.1.0`，接口与行为可能变化）：
  - **服务本体保持在项目目录**：核心验收已通过，允许在本机用户级 OpenCode 全局配置（`~/.config/opencode/opencode.json`）中以绝对路径引用项目 `.venv\Scripts\isolcua-mcp.exe serve`（配合绝对 `cwd` 与 `WMIS_RUNTIME_DIR`）；**仍不写入系统级 PATH、不做 `uv tool` 全局安装、不写系统计划任务/启动项**；
  - 项目级 `opencode.json` 保留为公开仓库的本地开发/示例配置（优先于全局同名条目）；临时隔离环境验证后必须清理；
  - 不修改已安装的 `windows-mcp` 本体、现有 relay 或系统设置（仅允许向用户级 OpenCode 全局配置追加 `isolcua` 条目）。
- 我们**借用** Windows-MCP（CursorTouch/Windows-MCP，MIT，参考基线 `windows-mcp 0.9.1`）的工具语义与部分实现，但**不是它的 fork、补丁或官方项目**。上游更新只作为参考来源选择性同步，由本项目自己的代码吸收。
- 新 MCP 在导入与运行时不得依赖已安装的 `windows_mcp` 包，必须能在自己的 `.venv` 中独立运行。
- 任何从上游移植/改编的代码，必须：记录来源版本与文件、放入本包命名空间、保留 MIT 版权声明；来源与许可证记录在 `third_party/windows-mcp/` 与根目录 `THIRD_PARTY_NOTICES.md`。

## 公开推送项目约定

本项目按**公开仓库**标准维护，所有进入 Git 的内容都视为公开可读：

- 禁止提交本机绝对路径（如 `C:\Users\<name>`、`D:\...`）、个人用户名/邮箱、私有目录与 relay 名称、访问 token、会话日志、截图或 `.runtime/` 运行产物；
- 文档与代码示例中的路径一律使用相对路径、`~` 或通用占位符；
- 保持对外名称一致：`IsolCUA` / `isolcua-mcp` / MCP server 名 `isolcua`；MCP 配置示例默认项目级，文档可提供用户级 OpenCode 全局配置章节（示例使用 `<repo>` / `%USERPROFILE%` 等通用占位符，不得出现本机绝对路径或用户名）；
- 保留根目录 `LICENSE`（MIT）、`THIRD_PARTY_NOTICES.md`、`third_party/windows-mcp/LICENSE.md` 与借用台账；修改借鉴范围时必须同步更新署名；
- 提交前必须完成脱敏检查（`git grep` 不得命中本机路径/私有名称）、`uv run pytest -q` 与 `uv build` 检查；
- 公开 Git 历史必须保持干净（当前公开起始提交为清理后的单个提交；本地备份分支不推送）。

## 产品目标与边界

- 目标：让 AI 在**独立的隐藏 Win32 桌面**（`CreateDesktop`）内操作，不影响用户的鼠标、键盘、前台焦点与屏幕画面；用户通过独立的 PySide6 原生监控窗口与系统托盘查看 AI 屏幕、批准控制申请、接管操作、切换预览分辨率并退出会话。项目统一使用三条路线的口径：**路线 1 隔离桌面**（隐藏 `CreateDesktop` 桌面，AI 新开自己的窗口）、**路线 2 共享桌面**（`ShareWindow` 借用用户真实桌面已有窗口，`PrintWindow` 直抓，零安装默认）、**路线 3 虚拟桌面VDD**（VDD 虚拟显示器 + WGC 整屏抓帧；文档中可写“虚拟桌面（VDD）”，首现须注明指虚拟显示器 VDD，非 Windows 任务视图虚拟桌面）。**监控 UI 口径**：工具栏“画面路线”下拉固定三项、顺序固定为 `隔离桌面 / 共享桌面 / 虚拟桌面VDD`，非活跃路线置灰不可选；`窗口` 下拉仅在隔离桌面/共享桌面显示（隔离桌面跟随 `active_hwnd`，共享桌面列出全部 Route 2 会话并跟随 `last_action_at`/AI 动作；用户手动选择保持到 AI 活动窗口真正变化），`虚拟桌面VDD` 模式隐藏整个窗口 label+combo；用户手动选择的画面路线不被 AI 动作抢走，仅当前路线失效时按 `隔离桌面 → 共享桌面 → 虚拟桌面VDD` 固定优先级回退。路线 1 与 2/3 解决不同问题（新开隔离环境 vs 实时接管用户正在用的窗口）；**路径分层**：路线 2 `ShareWindow` 只做窗口级共享（`placement="keep"`；`auto`/`virtual` 显式报错并提示 `VirtualDesktop`，不静默路由/回退），路线 3 由独立工具 `VirtualDesktop` 申请**虚拟桌面权限**（权限与操作单元是整个虚拟显示器，不是窗口；`target="vdd"`），初始权限经用户批准后整个虚拟桌面为 AI 授权工作区：所有非 shell 窗口（含其他进程）自动可观察/接收 posted 输入；`attach_window` 免二次确认即时迁入任意用户窗口（含最小化/隐藏窗口直接还原并放到 VDD，原位置/状态记录 journal 并还原）；支持 VDD 窗口最小化/最大化/还原/关闭；2 仍是窗口级（独立顶层弹窗不被捕获/点击）；2 的缺点（遮挡下 Chromium/视频可能停止刷新、GPU/DRM 表面、Qt 自绘输入未验证、独立弹窗不可捕获/点击）须如实写明并推荐有条件时用 3。
- 强制验收：
  1. **隐藏桌面不影响用户使用**：隐藏桌面 worker 中禁止调用 `SetCursorPos`、`mouse_event`、`keybd_event`、`SendInput`、`BitBlt(GetDC(NULL))` 等依赖输入桌面/活动桌面的原语。
  2. **可预览 AI 屏幕**：预览由隐藏桌面内逐窗 `PrintWindow` 等合成帧提供，不向用户默认桌面注入输入。
  3. **共享真实窗口的用户优先规则**：真实屏幕、物理键鼠、前台焦点、窗口位置/显隐都归用户；AI 对共享窗口禁止激活/置顶/移动/缩放/隐藏/cloak（唯一例外：路线 3 经用户批准/倒计时同意虚拟桌面权限后，AI 可在已授权 VDD 会话内迁移/还原/显示最小化或隐藏窗口、在 VDD 内移动/调整窗口及执行最小化/最大化/还原/关闭；释放/收回/失败回退时必须恢复全部被迁移窗口的原 `WINDOWPLACEMENT`/原矩形，包括随后通过 `attach_window` 或自动迁入的窗口；仍不抢物理屏前台焦点）、禁止物理输入、禁止系统剪贴板、禁止 UIA 写入（`ValuePattern.SetValue` 实测会抢前台），输入仅限 posted/sent 窗口消息；路线 2 共享必须经用户在监视窗口（或受 token 保护的本地控制接口）逐窗批准；路线 3 初始虚拟桌面权限必须经用户批准（监控窗口/本地控制接口，AI 不能自行批准）；批准后整个虚拟桌面为授权工作区：`attach_window` 免二次确认即时生效（可将任意用户窗口迁入 VDD），VDD 上所有非 shell 窗口（含其他进程）均可观察与接收 posted 输入，AI 可还原/显示最小化或隐藏窗口并直接迁入 VDD，可对 VDD 窗口执行最小化/最大化/还原/关闭（posted `WM_SYSCOMMAND`/`WM_CLOSE`），迁移/关闭窗口的原位置与状态记录 journal 并在释放/收回时还原；路线 2 下用户一碰窗口、有最近物理输入、目标（或同进程）窗口在前台、窗口几何变化、窗口隐藏/最小化或动作后同进程出现新的顶层可见窗口（重新 `Snapshot` 确认后解除）时 AI 自动让位（`WINDOW_YIELDED`）。路线 3 整屏共享下不因物理键鼠/主屏前台让位：同 PID 新顶层弹窗出现在共享屏内直接纳入 allowed 与画面；同 PID 新窗口出现在主屏自动迁到共享虚拟屏并记入 `moved_windows`；虚拟桌面上的其他进程窗口也属于授权工作区（不再有 `foreign_window_on_display` 让位）；只抓 VDD 虚拟显示器，绝不抓取主屏；空虚拟桌面仍可观察/截图；迁入窗口被最小化/隐藏时自动重新显示到 VDD（AI 主动 `minimize_window` 的除外），WGC 整屏采集不可用时重建一次，仍失败明确报 `CAPTURE_UNAVAILABLE`，不抓主屏、不回退窗口级/PrintWindow。路线 3 输入命中边界：落点在共享虚拟显示器 rect 内按 z-order 命中顶层非 shell 窗口（整个虚拟桌面为授权工作区，任意进程窗口均可命中），再下钻自身子窗口树并跳过 `WS_EX_TRANSPARENT`；覆盖点是桌面/任务栏/空白时显式返回 `UNSUPPORTED_INTERACTION`，仍只操作客户区（标题栏/窗口按钮不走点击，改用 `minimize_window`/`maximize_window`/`restore_window`/`close_window`）；Chromium 独立菜单通常无 UIA 节点，按整屏截图坐标点击；IME 候选窗可能出现在整屏帧中但不支持 posted 输入。**被其他窗口遮挡不阻止 AI 观察或后台输入**：输入只校验落点在共享窗口自己的客户区内，只遍历共享窗口自己的子窗口树（不查桌面 z-order，跳过 `WS_EX_TRANSPARENT` 子窗，如 Chromium `Intermediate D3D Window`），`PrintWindow` 抓取不受遮挡影响；共享窗口仍不允许被 AI 最小化/隐藏，也绝不激活或置前。共享模式只在控制器的真实桌面进程实现（隐藏桌面进程实测无法访问真实桌面 HWND）。
- **绝不静默回退**：不支持的应用/操作（GPU 直绘、部分 WPF、Store/UWP、需要真实指针/输入法的控件等）必须显式返回错误，不允许退回用户默认桌面执行。共享真实窗口是用户显式批准的独立通道，不是回退；对无 UIA 树的自绘应用（如 Qt/微信）能力预检如实提示“只能观察，消息输入未验证”。
- 隐藏桌面不是安全沙盒：同一账号、同一文件系统与网络；文档中不得把它描述为沙盒。
- 已验证环境：Windows 11 家庭版 Build 26200.9168（无 child session / RDP 宿主）；不要规划依赖 Pro/Enterprise 或虚拟机的路线。

## 工程约定

- Python `>=3.14`，用 `uv` 管理环境与锁文件（`uv.lock` 提交），源码布局 `src/windows_mcp_isolated/`。
- 常用命令（项目 `.venv` 内，不全局安装）：
  - `uv sync` — 安装依赖
  - `uv run isolcua-mcp serve` — 启动 MCP（stdio，默认开启本地预览）
  - `uv run isolcua-mcp doctor --probe` — 隐藏桌面探针（写 `.runtime/probe.png`）
  - `uv run pytest -q` — 运行全部单元/集成测试
  - `uv build` — 构建 sdist/wheel（检查许可证声明是否打入包内）
- 当前状态：核心能力与**单一来源渲染**已实现（18 个工具；路线 2 `ShareWindow` 保持窗口级 `PrintWindow` + posted 消息共享并新增 10 秒同意倒计时/异步审批审计；路线 3 `VirtualDesktop(action=request|attach_window|detach_window|minimize_window|maximize_window|restore_window|close_window|list|status|release)` 以虚拟桌面会话为中心：初始权限经用户批准后整个虚拟桌面为授权工作区（VDD 上所有非 shell 窗口含其他进程自动可观察/posted 输入），`attach_window` 免二次确认即时迁移任意窗口（含最小化/隐藏窗口直接还原到 VDD），支持 VDD 窗口最小化/最大化/还原/关闭，`target="vdd"` 用于 `Screenshot/Snapshot/Click/Type/Scroll/Move`；审批改为服务端立即确认 `approving` + 后台执行，记录 `approved_by`（`user_click`/`user_api`/`auto_countdown`）与分阶段耗时到 `.runtime/logs/controller.log`，监控点击后立即禁用按钮显示“正在共享…”并常驻错误条；PySide6 原生监控窗口/托盘只保留**单一窗口**，“画面路线”下拉固定三项（隔离桌面 / 共享桌面 / 虚拟桌面VDD，非活跃置灰，手动路线不被 AI 抢占，失效按固定优先级回退）；`窗口` 下拉只在隔离桌面/共享桌面显示（隔离桌面跟随 worker 帧元数据 `active_hwnd`，共享桌面列出全部 Route 2 共享窗口并跟随 AI 最近动作；VDD 模式隐藏 label+combo），共享/VDD 画面复用同一 `VideoWidget` 的 AI 逻辑指针、30/10/5 帧率上限与 1080p/720p/480p 分辨率框；viewer 订阅协议显式携带 `route`/`share_id`（兼容旧 `source`），VDD 预览循环按 `VirtualDesktopSession.share_id` + `VirtualDesktopManager.preview_raw` 派发帧且异常限流告警，VDD-only 场景不启动隐藏桌面 broker；VDD 整屏采集用 `WgcMonitorSession`（`monitor_index` 1-based EnumDisplayMonitors 顺序，按设备映射并校验 rect 与帧尺寸），Snapshot 对虚拟屏所有可见允许窗口合并只读 UIA 标注；多窗口迁移记录写入 `.runtime/vdd-journal.json` 并由 `VirtualDesktopManager` 释放/收回/崩溃恢复逐窗还原；**VDD 按需挂载**（`WMIS_VDD_LIFECYCLE` 默认 `monitor`，`controller/display_lifecycle.py` 通过 `QueryDisplayConfig`/`SetDisplayConfig` 非管理员 attach/detach 并校验物理屏布局不变，监控进程存活期间挂载、停止/退出/崩溃看门狗/启动 reconcile/监控本地兜底移除（监控窗口仅在隐藏桌面 `stopped/failed` 且无 pending/approving/share/VDD 会话时自动退出，修复 stopped 下发起 VDD request 被新监控自动退出触发的 release_all 取消）、`always` 保留旧行为，`visible` 可选；`IsolationStatus.vdd.lifecycle*` 与 `doctor --vdd-attach-probe` 可观测）；监控窗口工具栏不再有退出按钮，退出统一走托盘「退出」（运行/暂停或仍有共享/虚拟桌面会话/待处理申请时置顶确认并 `post_control("stop")` 先释放还原再 detach 最后退出）；实测普通方式启动的 Edge 在路线 3 虚拟屏整屏共享下同应用独立弹窗可点（College→上海海事大学）、其他进程窗口在虚拟桌面上同样允许并接收 posted 输入、release 还原原显示器/rect；帧率上限 30/10/5（默认 10，`WMIS_PREVIEW_FPS` 1–30，运行时 `set_preview_fps`）；完整部署链路见 `docs/deployment.md`；**2026-12-26 路线 3 操作能力与可靠性增强**：`VirtualDesktop(action='launch', executable|name|folder_path, args, cwd, wait_timeout)` 在 VDD 直接开窗（先隐藏→放置 VDD→`SW_SHOWNOACTIVATE`；`flash_observed` 如实标注；Job 仅启动失败/超时清理，不设 kill-on-close，Explorer 不杀进程；`launched_windows`/`launched_pids` 登记但不入 journal `moved_windows`）；收回/释放持 `_op_lock` 等待审批串行，失败保留 `restore_failed` 会话与 journal 可重试、approval 记录更新 `released_at/release_reason`；无 VDD 活动/待审批即立即 detach 虚拟屏但保留监控窗口（隔离桌面/路线 2 继续可用），迁移窗口恢复原 placement/rect，AI launched 窗口/进程不主动关闭、随 Windows 自动落到物理桌面；鼠标 `Click(hold_ms)`、`Move(target='vdd', drag=True, from_loc, button, steps, hold_ms, duration_ms)` 通用左/中/右拖动引擎（posted down→分段 move + MK_*→up、指针每步更新、同顶层窗口且点在 VDD 内校验、越界先发 button-up；`hold_ms>0` 的 `Click`/带 `hold_ms` 的 `drag` 先按下再发带 MK_* 的 keep-alive move，不先发零按键悬停 WM_MOUSEMOVE，避免 Chromium 在 TrackMouseEvent(TME_LEAVE) 后因物理指针不在 VDD 立即收到 WM_MOUSELEAVE 取消页面长按计时器；真实 B 站公开视频页冒烟确认旧序列按下后几毫秒即 mouseleave，新序列长按计时器在抬起前触发），双击修正为 `down→up→dblclk→up`；`Type(target='vdd')` 默认 `mode='insert'` 用 `EM_REPLACESEL` + `EM_GETSEL/GETTEXT` 回读（禁止 `WM_SETTEXT`），`mode='char'`/非编辑控件逐 UTF-16 `WM_CHAR`（unverified）；`Shortcut(target='vdd')` 支持 action/repeat/hold_ms/loc/label/window_id（VK/scan-code/lParam、修饰键顺序、pressed_keys；真实冒烟确认普通字符/方向键/Backspace/Enter 生效，但 posted 消息不更新目标线程 `GetKeyState` 修饰状态——fixture 实测 control/shift/alt 均 false，Notepad/EDIT 中 posted Ctrl+A 被当作普通字符 `a` 而非全选，因此修饰键快捷键不保证并带限制说明，浏览器 Ctrl+L/T/W 未验证，游戏/DirectInput/Raw Input 不可靠且绝不物理兜底）；`Clipboard(target='vdd')` 会话内私有内存剪贴板默认绝不碰系统剪贴板，仅 `mode='paste', use_system_clipboard=True` 显式 opt-in 时临时保存/写入/恢复系统剪贴板文本（非文本格式不保留，恢复失败明确告警）；`isolcua-mcp shutdown` 复用 loopback `/api/control stop`（不终止 `isolcua-mcp serve`，退出码 0/1/2/3，`--json/--no-wait/--timeout`，审计 `IsolCUA:cli_shutdown`，status 暴露 `monitor.running/pid`）；新增模块 `controller/vdd_input.py`、`controller/vdd_launcher.py`、`controller/system_clipboard.py`、`cli_control.py`；Win11 Explorer 桌面弹出菜单 `Microsoft.UI.Content.PopupWindowSiteBridge` 不支持 posted 鼠标（文档明确限制，Edge 右键保持支持），posted 键鼠对 DirectInput/Raw Input/游戏/反作弊不保证/不支持且绝不物理输入兜底；项目仍在构建中。
- 预览约定：仅当预览查看者（原生监控窗口或调试预览页）可见且在线时渲染；**实际帧率 = 隐藏桌面渲染速度或共享窗口抓取速度**，无最低帧率保底、不复用旧帧（`WMIS_PREVIEW_MIN_FPS` 已废弃，仅保留解析），目标帧率上限由界面/运行时 `30 / 10 / 5` 三档选择（默认 10；`WMIS_PREVIEW_FPS` 可配置 1–30，项目 `opencode.json` 设为 10），同一上限作用于隔离桌面、共享桌面与虚拟桌面VDD预览，且只是上限不保证 30；预览永远完整显示单一画面源（隔离桌面完整屏、虚拟桌面VDD完整屏，或只读共享窗口完整窗口，按 1080p/720p/480p 最大框等比适配，不裁剪不拉伸不放大）；**每个像素只来自窗口自己的 `PrintWindow` 位图**（无 CDP 叠加层、无内容接受启发式）；控制权默认属于用户，AI 必须经 `IsolationControl(action='request_control')` 申请，用户可允许/拒绝，倒计时（默认 10 秒）结束且用户未拒绝/未操作桌面时自动允许 AI 接管，AI 控制无租约超时，人工接管后需重新申请；原生窗口默认只显示画面、固定宽度信息区（帧率 · 新画面 / 画面未更新 / 降级窗口）与工具，调试信息/日志默认隐藏。
- MCP 框架为 FastMCP 4.x；工具名与 schema 尽量对齐 Windows-MCP（如 `Screenshot`、`Snapshot`、`Click`、`Type`、`WaitFor`），便于复用既有提示词与工作流。
- 工具注解要诚实：只读工具标 `readOnlyHint=True`；未实现能力必须返回明确状态或错误，不得伪造成功。
- **按需自行提交**：完成一个可验证的阶段后按需自行 `git commit`，无需逐次请示；提交信息保持简洁英文、与既有风格一致，提交前完成脱敏检查与相关测试。
- **完成后自行冒烟**：所有任务完成后务必自行冒烟验证（真实启动/运行并检查关键行为与端到端路径），不得只跑单测就宣布完成；冒烟结果如实记录，无法验证或失败时明确说明。
- 预览与门控只绑定 `127.0.0.1`；运行时产物放 `.runtime/`（已忽略），不要提交密钥、日志或临时帧。
- 路线 3 虚拟桌面（VDD）权限模式：`WMIS_VDD_MODE` 默认 `prefer`（`prefer/require` 在安全 VDD+WGC 可用时允许 `VirtualDesktop`，不可用返回 `VDD_UNAVAILABLE` 并提示路线 2；`off` 禁用路线 3）；`WMIS_VDD_LIFECYCLE` 默认 `monitor`（监控进程存活期间挂载 VDD，退出/停止/崩溃恢复/启动 reconcile 移除；`always` 不改拓扑；`visible` 可选）；**必须先由用户手动安装签名版 Virtual-Display-Driver（MttVDD）驱动**，项目不打包、不自动安装驱动、不自动提权、不修改 Test Signing/Secure Boot；初始申请时监控窗口自动唤起 + 10 秒倒计时默认同意并明确提示整屏共享/迁移/还原；批准后整个虚拟桌面为授权工作区（所有非 shell 窗口含其他进程均可观察/posted 输入，attach_window 免二次确认即时迁入任意窗口含最小化/隐藏窗口直接还原到 VDD，支持 VDD 窗口最小化/最大化/还原/关闭）；权限/会话/整屏 WGC 抓帧/多窗口 journal 实现见 `controller/virtual_desktop_manager.py`、`virtual_display.py`、`window_mover.py`、`runtime/wgc_capture.py`（`WgcMonitorSession`），拓扑生命周期见 `controller/display_lifecycle.py`，第三方借鉴说明见 `third_party/virtual-display/UPSTREAM.md`；`VirtualDesktop` 结果暴露 `route="shared-vdd"`/`route_name`/`share_mode="virtual-display"`/`capture_backend="wgc-monitor"`/`display`/`allowed_pids`/`allowed_windows`/`moved_windows`/`launched_windows`/`launched_pids`/`approved_by`/`limitations`；`ShareWindow` 仅路线 2 窗口级（`route="shared-desktop"`，`share_mode="window"`）；路线 3 不再有 `foreign_window_on_display` 让位（整个虚拟桌面为授权工作区，仍绝不抓物理主屏）。**收回/释放语义**：收回 = 立即关闭虚拟显示器（detach）+ 同步收回控制权限；迁移窗口（`moved_windows`）仍按保存的原 placement/rect 贴回原位置；AI launch 的窗口/进程不主动关闭，detach 后随 Windows 自动落到物理桌面；还原失败会话保留 `restore_failed` 可重试（journal 保留）；无活动 VDD 会话/待审批即 detach（即使隔离桌面/监控窗口仍在运行，下次 request 自动重新 attach）；`VirtualDesktop(action='release')` 在 `ok=False` 时抛 `VDD_RESTORE_FAILED`，HTTP `revoke_vdd` 返回 409 + `details`。**剪贴板边界**：默认禁止系统剪贴板；唯一显式豁免为 `Clipboard(target='vdd', mode='paste', use_system_clipboard=True)` 按次临时使用并恢复，普通 `Clipboard` 与 VDD 私有模式仍绝不调用系统剪贴板 API。

## 方案交接（`.plan/`）

- **所有方案落盘**：调研结论、设计选型与待实施步骤必须写入项目内 `.plan/` 目录的 Markdown 文件，供跨会话/跨代理交接，不得只留在对话上下文中。
- **文件格式**：文件名沿用 `YYYY-MM-DD-简述.md`；文首写明日期、状态（待实施 / 进行中 / 已完成）、基线（当前 HEAD 与已实现内容），正文按任务列出背景/根因、实施方案、测试与文档更新、验证方式。
- **及时更新**：任务推进后同步更新状态与已完成项；部分完成时保留未完成部分并写清续接点。
- **全量完成后清理**：计划全部完成后立即删除 `.plan/` 中对应文件，不留存陈旧或已完成的计划。
- `.plan/` 为本地交接目录，不提交到公开 Git 仓库。

## 文档索引

- `README.md` — 公开项目概览、快速开始、配置与限制
- `CONTRIBUTING.md` — 开发环境、测试与提交规范
- `SECURITY.md` — 安全问题报告与边界说明
- `LICENSE` / `THIRD_PARTY_NOTICES.md` — 本项目 MIT 许可与第三方声明
- `docs/feasibility-analysis.md` — 调研与可行性分析（历史依据，已脱敏）
- `docs/implementation-plan.md` — 实施方案与里程碑
- `docs/deployment.md` — 完整部署指南（环境、uv、MttVDD 手动安装/验证/回滚、OpenCode 项目级 MCP 配置、验收清单与故障排查）
- `third_party/` — 上游来源、许可证与借用记录
