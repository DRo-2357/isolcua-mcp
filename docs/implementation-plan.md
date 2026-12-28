# 详细完整落地方案：IsolCUA（isolcua-mcp）

- **日期**：2026-12-22
- **状态**：M0–M4 已实现并通过自动化测试（2026-12-22，第二轮增加按需全屏预览 / 最低 1 fps 保障 / 预览端接管操控，见 §12）；第三轮增强（原生监控窗口、1080p、AI 指针、Windows-MCP 式控制同意）已实现，见 §13；M5 为可选上游同步维护项。实施中与本文档略有差异的地方已同步更新（双单向管道、Worker 串行处理、CDP 浏览器支持等）
- **依据**：`docs/feasibility-analysis.md`（调研结论与实测数据）
- **已拍板前提**：
  1. 定位是**一份独立的新 MCP**：借用 Windows-MCP 的内容，但**不影响、不修改 Windows-MCP 本体**；
  2. 技术栈为 Python 3.14 + FastMCP 独立包；
  3. 运行环境为 Windows 11 家庭版 Build 26200.9168，不做 VM、不重装系统。

---

## 1. 目标、边界与验收

### 1.1 产品目标

构建独立的新 MCP Server `isolcua-mcp`（对外名称 IsolCUA）：

1. AI 在**隐藏 Win32 桌面**（`CreateDesktop`）内操作应用，默认桌面上的窗口、截图、鼠标键盘、前台焦点不受影响；
2. 用户在本地预览页面查看 AI 桌面的实时合成画面，并可 **Pause / Resume / Stop**；
3. 对外提供与 Windows-MCP 对齐的工具名与参数语义，尽量复用已有的提示词和工作流；
4. **绝不修改、不依赖已安装的 Windows-MCP 本体**。

### 1.2 技术边界

- 本机：Windows 11 家庭版 Build 26200.9168，无 child session / RDP 宿主。
- 不采用：虚拟机、重装系统、升级 Pro、RDPWrap。（初版也不采用虚拟显示器；后续路线 3 在用户手动安装签名版 MttVDD 的前提下可选启用虚拟显示器，见 §16。）
- 隐藏桌面不是沙盒：同账号、同文件系统、同网络。
- 输入不是真实键鼠，而是 **UIA Patterns → 窗口消息 → 浏览器 CDP**。
- 不支持的应用或操作必须显式返回错误，**不允许静默回退到用户默认桌面**。
- MVP 不提供 `PowerShell` / `FileSystem` / `Registry` / `Process` / `Scrape` / `Notification` 等主机级工具，这些继续由原版 windows-mcp 提供。

### 1.3 验收标准

| 编号 | 验收项 | 判定方式 |
|---|---|---|
| A1 | 不影响用户 | AI 操作期间默认桌面光标位置、前台窗口 HWND/标题、剪贴板序列号保持不变；静态检查 worker 不含禁止 API |
| A2 | 可预览 | 预览页持续收到合成帧（默认 1–3 fps，可配到 5 fps）；画面随 AI 操作变化 |
| A3 | 可暂停/停止 | Pause 后新的 mutating 工具立即被拒；Resume 恢复；Stop 后 worker 与隐藏桌面清理干净 |
| A4 | 不破坏本体 | `windows-mcp` 安装目录、`windows-mcp.exe`、relay、全局 OpenCode 配置无任何变化；本项目 `.venv` 不含 `windows-mcp` 发行包 |
| A5 | 不静默回退 | 不支持的窗口/应用/交互返回明确错误码与原因，工具不得返回“假成功” |
| A6 | 可维护 | 上游代码借用有台账；MCP 协议、门控、路由、标签解析均有自动化测试 |

---

## 2. 总体架构

### 2.1 进程与组件图

```text
OpenCode
   │ stdio MCP
   ▼
┌─────────────────────────────────────────────────────────────┐
│ controller：isolcua-mcp（用户默认桌面）                     │
│                                                             │
│  ├─ FastMCP Server（工具注册、参数校验、工具错误映射）       │
│  ├─ IsolationSession（状态机、串行执行、门控、超时）         │
│  ├─ WorkerManager（CreateDesktop / CreateProcess / Job）     │
│  ├─ SnapshotCache（label ↔ 元素/坐标、snapshot epoch）       │
│  ├─ Preview Server（Starlette + Uvicorn + WebSocket）        │
│  │    127.0.0.1 随机端口，token 保护，静态页面无外链          │
│  └─ Bridge（命名管道客户端/服务端、RPC、二进制帧）           │
└──────────────────────────┬──────────────────────────────────┘
                           │ 命名管道 IPC
                           ▼
┌─────────────────────────────────────────────────────────────┐
│ worker：windows_mcp_isolated.runtime.worker                 │
│ 运行在隐藏桌面 WinSta0\WmIsolated-<pid>-<session>           │
│                                                             │
│  ├─ Win32 封装（ctypes，显式 argtypes/restype）              │
│  ├─ WindowRegistry（EnumWindows、Z 序、PID、类名、标题）     │
│  ├─ CaptureComposer（PrintWindow + 内存 DC + 合成画布）      │
│  ├─ UiaService（STA 线程，comtypes，树遍历、元素定位）       │
│  ├─ InputRouter（UIA Pattern → PostMessage → CDP）           │
│  ├─ AppLauncher（CreateProcess、UWP 拒绝、浏览器 profile）   │
│  └─ PrivateClipboard（进程内文本剪贴板）                     │
└─────────────────────────────────────────────────────────────┘

原版 windows-mcp 0.9.1（独立进程、独立安装目录、独立配置条目）
```

### 2.2 线程模型

**Controller：**

- 主线程 / FastMCP：处理 MCP 请求与工具调用，sync 工具由 FastMCP 线程池执行；
- `IsolationSession` 用互斥锁串行化 mutating 操作，读操作可并发但受门控与超时约束；
- Bridge 读线程：读管道响应、分发给对应 request future；写操作加锁；
- Preview 线程：Uvicorn 事件循环，通过 `loop.call_soon_threadsafe` 接收帧和状态广播；
- 不把 Windows 命名管道强行接进 asyncio（Windows asyncio 对命名管道支持有限），用阻塞管道 + 线程队列更稳。

**Worker：**

- `ui` 线程：STA，初始化 COM/UIA，串行处理窗口枚举、UIA、输入、启动、Wait 探测等；
- `capture` 线程：按需或周期执行 `PrintWindow` 合成，避免预览截帧长期占用 UI 线程；
- `pipe` 读线程：读取请求并投递到 ui 队列；
- 所有跨进程 `SendMessage` 必须使用 `SendMessageTimeoutW`（如 500–2000 ms，`SMTO_ABORTIFHUNG`），绝不无限阻塞。

### 2.3 会话状态机

```text
Idle
 │ start / 首次桌面工具调用
 ▼
Starting ──失败──▶ Failed
 │ 成功
 ▼
Running ◀──resume── Paused
 │  pause            ▲
 └───────────────────┘
 │ stop / controller 退出 / 致命错误
 ▼
Stopping ──▶ Stopped
```

- `Paused`：立即拒绝所有 mutating 工具（`IsolationPausedError`）；已开始的单步最多执行到完成，随后不再开启新操作；预览显示最近一帧并标记 `stale`。
- `Stop`：取消在途请求 → 通知 worker 退出 → 超时则杀进程 → 关闭管道 → 关闭桌面句柄 → 清理 `.runtime` 中会话临时文件（浏览器 profile 可配置保留/清理）。
- 默认单 worker 会话；同一 MCP 进程内并发请求串行执行，避免输入竞态。

---

## 3. 模块与文件落点

在现有骨架上扩展为以下布局：

```text
src/windows_mcp_isolated/
├─ __init__.py                 # 版本、UPSTREAM_BASELINE
├─ __main__.py                 # CLI：serve / doctor / --version
├─ config.py                   # Settings（环境变量 WMIS_*）
├─ errors.py                   # WMISError + 错误码 + FastMCP 映射
├─ models.py                   # SessionState、Frame、WindowInfo、Snapshot、ToolResult
├─ server.py                   # build_server，instructions
├─ tools/
│  ├─ __init__.py              # register_all
│  ├─ isolation.py             # IsolationStatus / IsolationControl
│  ├─ snapshot.py              # Screenshot / Snapshot
│  ├─ input.py                 # Click / Type / Scroll / Move / Shortcut / Wait / WaitFor
│  ├─ app.py                   # App
│  ├─ display.py               # DisplayInventory
│  ├─ multi.py                 # MultiEdit / MultiSelect
│  └─ clipboard.py             # Clipboard（私有虚拟剪贴板）
├─ controller/
│  ├─ session.py               # 状态机、execute(method, params, mutating)
│  ├─ worker_manager.py        # CreateDesktopW / CreateProcessW / Job Object
│  ├─ gate.py                  # 门控状态与暂停标志
│  └─ snapshot_cache.py        # label → 元素/坐标，epoch 校验
├─ bridge/
│  ├─ protocol.py              # 帧格式、消息 schema、编解码
│  ├─ pipe.py                  # 命名管道 server/client
│  └─ rpc.py                   # request id、超时、取消、事件
├─ runtime/
│  ├─ worker.py                # worker 入口与主循环
│  ├─ desktop_api.py           # ctypes Win32 封装
│  ├─ windows.py               # 窗口枚举、Z 序、过滤、窗口注册表
│  ├─ capture.py               # PrintWindow + DIBSection + 合成
│  ├─ uia.py                   # comtypes UIA 树/元素/patterns
│  ├─ input_router.py          # 输入路由与回读
│  ├─ launch.py                # 应用启动、UWP 拒绝、浏览器 profile
│  ├─ clipboard.py             # 私有剪贴板
│  └─ cdp.py                   # [M4] Chromium/Electron CDP
├─ preview/
│  ├─ server.py                # Starlette app、WS、token 校验、控制 API
│  └─ static/index.html        # 内嵌 CSS/JS，零外链
└─ compat/
   ├─ snapshot_format.py       # 借/改上游响应格式、缩放、region 处理
   ├─ input_args.py            # _as_loc / _as_bool / 参数校验
   ├─ wait_for.py              # WaitFor 条件匹配
   ├─ screenshot_file.py       # save_path 保存逻辑
   └─ text.py                  # 文本清洗（代理字符/私有区字符）

tests/
├─ fixtures/win32_test_app.py  # 纯 ctypes 标准控件测试窗口
├─ unit/                       # 协议、门控、路由选择、解析、预览鉴权
├─ integration/                # 隐藏桌面生命周期、截帧、工具闭环、A1–A4
└─ test_smoke.py

third_party/windows-mcp/       # 上游 LICENSE、UPSTREAM.md 借用台账
scripts/upstream_diff.py       # [M5] 可选：只读对比上游版本
```

### 3.1 新增依赖规划

- 运行依赖：`comtypes`（UIA）、`Pillow`（合成/缩放/编码）、`starlette` + `uvicorn`（预览）、必要时显式声明 `websockets`；
- 开发依赖：`pytest-asyncio`（如需）；
- **禁止加入**：`dxcam`、`mss`、`windows-mcp`、`fuzzywuzzy`（不需要）；
- `pywin32` 若 fastmcp 传递依赖已有，不主动使用其全局输入/剪贴板 API；Win32 调用以 ctypes 为主。

---

## 4. 关键技术设计

### 4.1 Worker 生命周期（WorkerManager）

1. 生成 `session_id`（8 位随机 hex）和唯一桌面名 `WmIsolated-<controller_pid>-<session_id>`；
2. `CreateDesktopW` 创建隐藏桌面（只申请本会话需要的访问权限，不调用 `SwitchDesktop`）；
3. 创建两条单向命名管道 `\\.\pipe\wm-isolated-<pid>-<session_id>-c2w`（controller→worker）与 `-w2c`（worker→controller），服务端由 controller 创建、首实例模式；原因：Windows 同步（非 OVERLAPPED）管道句柄上同一句柄的并发 ReadFile/WriteFile 会互相阻塞，拆成两条单向管道后读线程常驻阻塞也不会阻塞写；
4. 创建 Job Object，设置 `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`（嵌套 Job 失败时记录并降级为管道 EOF 监控 + 显式 kill）；
5. 用 ctypes `CreateProcessW` 启动：
   - 可执行：项目 `.venv\Scripts\python.exe`（或 `sys.executable`）；
   - 参数：`-m windows_mcp_isolated.runtime.worker --read-pipe ... --write-pipe ... --token ... --session-id ... --desktop-name ... --runtime-dir ...`；
   - `STARTUPINFOW.lpDesktop = WmIsolated-...`；
   - 标志：`CREATE_NO_WINDOW | CREATE_UNICODE_ENVIRONMENT`；
   - 环境块：最小白名单（`SYSTEMROOT`、`WINDIR`、`PATH`、`TEMP`、`TMP`、`USERPROFILE`、`LOCALAPPDATA`、`APPDATA`、`PROGRAMFILES` 等），不把无关密钥变量传给 worker 及它启动的应用；
6. 等待 worker 通过管道发 `hello`（启动超时 15s）：校验 token、协议版本、返回 PID/桌面尺寸/DPI/能力列表；
7. 全部失败路径必须：杀进程、关管道、关桌面、删除临时文件、记录 `last_error`。

**Worker 启动初始化顺序：**

1. 设置 DPI 感知：`SetProcessDpiAwarenessContext(PER_MONITOR_AWARE_V2)`；
2. 校验自身桌面名（`GetThreadDesktop` + `GetUserObjectInformation`）等于期望值，防止误落默认桌面；
3. 连接管道、发送 hello；
4. 启动 pipe 读线程；worker 主线程初始化为 STA，所有 RPC（窗口/UIA/输入/启动/截帧）在主线程串行处理，保证输入顺序与 COM 线程安全；
5. 收到 shutdown 或管道 EOF 退出，退出时 `CoUninitialize`、关闭所有窗口/句柄。

### 4.2 命名管道协议

**帧格式：**

```text
[4 字节大端长度][1 字节类型：1=JSON / 2=二进制][payload]
```

- JSON 帧：UTF-8 JSON；
- 二进制帧：payload 前带 4 字节 JSON 长度 + JSON 元数据（`id`、`width`、`height`、`origin_x/y`、`scale`、窗口列表等）+ PNG/JPEG 字节；
- 单帧上限：JSON 8 MiB、二进制 32 MiB，超限断开并报错。
- `PipeTransport` 支持分离的 read/write 句柄；关闭时先调用 `CancelIoEx` 取消阻塞读，再 `CloseHandle`，避免 stop 时卡在关句柄。

**消息类型：**

| 类型 | 格式 | 说明 |
|---|---|---|
| hello | `{type:"hello", protocol:1, token, pid, session_id, capabilities}` | 握手 |
| request | `{id, method, params, timeout_ms, mutating}` | controller → worker |
| response | `{id, ok, result}` 或 `{id, ok:false, error:{code,message,details,retryable}}` | worker → controller |
| cancel | `{id, cancel:true}` | 协作取消 |
| event | `{event:"state"/"frame_meta"/"log", data}` | 可选事件 |
| binary | `{id, meta, bytes}` | 截图/预览帧 |

**主要 RPC 方法：**

- `ping`
- `session.info` / `session.shutdown`
- `display.inventory`
- `windows.list`
- `capture.compose {display?, region?, scale?, max_image_size?}`（CDP 已附加时自动叠加浏览器页面截图）
- `uia.snapshot {window_ids?, include_tree, max_nodes, timeout_ms, use_dom?}`（`use_dom=True` 返回浏览器 DOM 元素）
- `input.click {x,y,button,clicks,window_hint?}`
- `input.type {x,y,text,clear,caret_position,press_enter,window_hint?}`
- `input.scroll {x,y,type,direction,wheel_times,window_hint?}`
- `input.move {x,y,drag,from_loc?,duration?}`
- `input.shortcut {shortcut,window_hint?}`
- `state.probe {condition,text?,window_name?,use_dom?}`（供 WaitFor 轮询）
- `app.launch {name?|executable?,args?,cwd?}`
- `app.control {mode:"switch"|"resize", window_id, window_loc?, window_size?}`
- `clipboard.get` / `clipboard.set`
- `cdp.status` / `cdp.attach` / `cdp.detach`（浏览器启动后自动附加）

### 4.3 窗口枚举与截帧合成

**窗口枚举（worker 内）：**

- 仅 `EnumWindows`，天然只枚举 worker 所在隐藏桌面；
- 过滤：`IsWindowVisible` 为 false、`GetWindowRect` 宽高 ≤ 0、`DwmGetWindowAttribute(DWMWA_CLOAKED)` 为 true；
- 采集：HWND、窗口标题、类名、PID、进程路径（`QueryFullProcessImageNameW`）、`GetWindowRect`、是否最小化、Z 序索引；
- 维护 `window_id`（会话内稳定编号）与 HWND 映射；每次请求前验证 HWND 仍存在且属于本桌面；
- 最小化窗口保留在列表但默认不参与合成，并在结果中标记 `minimized: true`。

**合成算法：**

1. 计算隐藏桌面虚拟屏：`SM_XVIRTUALSCREEN`、`SM_YVIRTUALSCREEN`、`SM_CXVIRTUALSCREEN`、`SM_CYVIRTUALSCREEN`（本机单屏 2560×1600，只读，不改显示设置）；
2. 按 `EnumWindows` 返回的 Z 序（顶层在前）逐窗：
   - `CreateCompatibleDC` + `CreateDIBSection`（32 位 top-down）；
   - `PrintWindow(hwnd, hdcMem, PW_RENDERFULLCONTENT)`；失败时尝试不带 `PW_CLIENTONLY` 的其他标志组合；
   - 用 Pillow 从 BGRA buffer 生成图像，按 `rect - origin` 贴到画布；
3. 输出 PNG；若某窗失败，继续合成其他窗口并在元数据返回 `failed_windows`；若所有窗口都失败或输出全黑/全白但桌面存在窗口，报 `CaptureUnavailableError`（不回退 DXGI/mss/ImageGrab）；
4. 支持 `region` 裁剪与 `display` 选择；返回 `origin`、`scale` 与像素尺寸，保证 label/坐标换算成立；
5. 空桌面（没有可见窗口）返回空白画布 + `windows: []`，视为合法结果。

**避免踩坑：**

- 所有 Win32 函数在 `desktop_api.py` 中显式设置 `argtypes` / `restype`，64 位句柄用 `ctypes.c_void_p`；
- 不使用 `BitBlt(GetDC(NULL))`、`GetDC(NULL)` 截屏、`ImageGrab`、`dxcam`、`mss`；
- 截帧线程与 UI 线程通过 `window_registry` 共享只读快照，mutating 操作后触发一次刷新。

### 4.4 UIA 与输入路由

**UIA 服务（`runtime/uia.py`）：**

- 在 STA 线程中 `comtypes.client.GetModule("UIAutomationCore.dll")` 并创建 `CUIAutomation`；
- 对每个顶层窗口调用 `ElementFromHandle(hwnd)`，按树遍历收集：
  - 交互元素：Button、Edit、ComboBox、CheckBox、RadioButton、MenuItem、TabItem、ListItem、Hyperlink、TreeItem、Slider 等；
  - 文本节点：用于 `WaitFor(text_exists)` 与 Snapshot 文本摘要；
  - 属性：`Name`、`AutomationId`、`ClassName`、`ControlType`、`BoundingRectangle`、`IsEnabled`、`IsOffscreen`、`ValuePattern.CurrentValue`；
- 过滤不可见/离屏/无尺寸元素；每个窗口限制节点数（如交互元素 ≤ 200、文本节点 ≤ 100），限制总超时；
- 失败重试仅针对 `UIA_E_ELEMENTNOTAVAILABLE`、`RPC_E_CALL_REJECTED`，最多 2 次，退避 100–300 ms；
- 返回节点携带内部 `runtime_id` 或路径，便于后续定位元素，不直接把 COM 指针跨进程传递。

**输入路由（`InputRouter`，按优先级）：**

1. **UIA Patterns**
   - Click：`InvokePattern.Invoke`、`TogglePattern.Toggle`、`SelectionItemPattern.Select`、`ExpandCollapsePattern.Expand/Collapse`；
   - Type：`ValuePattern.SetValue`，必要时 `TextPattern` / `TextEdit`；
   - Scroll：`ScrollPattern.SetScrollPercent` / `Scroll`；
   - Selection：`SelectionItemPattern`、`SelectionPattern`。
2. **窗口消息**
   - 坐标点击：解析目标 HWND（`WindowFromPoint` → `ChildWindowFromPointEx` 递归 / UIA `ElementFromPoint`），向目标 `PostMessage`：`WM_MOUSEMOVE`、`WM_LBUTTONDOWN/UP`、`WM_RBUTTONDOWN/UP`、`WM_MBUTTONDOWN/UP`，`lParam` 用客户区坐标，`wParam` 带 MK 标志；
   - 双击：按下/抬起后间隔 50–100 ms 再发送一次；
   - 输入：`WM_SETTEXT`、`EM_REPLACESEL`、逐字符 `WM_CHAR`；必要时发送 `WM_KEYDOWN/UP` 做导航/删除；
   - 滚动：`WM_MOUSEWHEEL` / `WM_MOUSEHWHEEL`（注意 wParam 高位为带符号 delta，lParam 为屏幕坐标）；
   - 拖拽：`WM_LBUTTONDOWN` → 若干 `WM_MOUSEMOVE(MK_LBUTTON)` → `WM_LBUTTONUP`，中间加短暂 sleep；
   - 快捷键：解析 `ctrl+shift+esc` 为修饰键+VK，向逻辑焦点窗口 `PostMessage(WM_KEYDOWN/UP)`；`Win`/`Alt+Tab`/`Win+R`/`Win` 等 shell 全局快捷键直接返回 `UNSUPPORTED_INTERACTION`。
3. **浏览器 CDP 兜底（M4）**
   - 仅针对 worker 自己启动并持有 `--remote-debugging-port=0` + 独立 `--user-data-dir` 的 Chromium/Edge/Electron 实例；
   - 读取 `DevToolsActivePort` 文件建立回环 WebSocket；
   - 点击/输入/滚动/截图走 `Input.dispatchMouseEvent`、`Input.insertText`、`Input.dispatchKeyEvent`、`Page.captureScreenshot`。
4. **其余情况**：返回 `UnsupportedInteractionError`，包含目标进程、类名、控件类型与原因；不做系统级输入注入，不切回默认桌面。

**输入回读：**

- `Type`：执行后用 UIA `ValuePattern` 或 `WM_GETTEXT` / `GetWindowTextW` 读取目标控件值；若可读且不包含输入文本 → 报 `INPUT_NOT_VERIFIED`；不可读 → 返回 `verified: "unverifiable"` 并附警告，不伪造成功；
- `Click`：校验目标窗口仍存在/未崩溃，并记录命中 HWND；
- `Scroll`：可读取滚动条位置时校验位置变化，否则标记未校验；
- `Move`/拖拽：通过截帧前后对比可选校验。

### 4.5 应用启动、浏览器与私有剪贴板

**`App` 工具模式与隐藏桌面适配：**

- `launch_executable`：严格按绝对路径启动，校验文件存在、`.exe`，禁止 `ShellExecute`/`cmd /c start`/`explorer.exe` 方式启动；
- `launch`（按名称）：只允许解析到经典 exe 路径（PATH 或注册表 `App Paths`），无法解析或指向打包应用时返回 `UNSUPPORTED_APPLICATION`；不做 Start Menu/Shell 激活；
- 识别并拒绝：路径在 `\WindowsApps\` 下、`%LOCALAPPDATA%\Microsoft\WindowsApps\` 下的执行别名（重解析点）、`explorer.exe`；返回预期“可能落到用户桌面”的说明；
- 启动后轮询隐藏桌面窗口（按 PID/标题）直到超时（默认 15s）；超时或进程已退出 → 结束进程树并报 `APPLICATION_LAUNCH_FAILED`；
- `resize`：对隐藏桌面内 HWND 用 `MoveWindow`/`SetWindowPos`；
- `switch`：隐藏桌面无真正前台概念，用内部“逻辑活动窗口”+ `SetWindowPos(HWND_TOP)` 调整 Z 序，并记录为逻辑焦点；
- 浏览器启动：为 Chrome/Edge/Brave 附加 `--user-data-dir=<runtime>/profiles/persistent-<browser>`（跨会话保留）、`--remote-debugging-port=0`、`--no-first-run`、`--no-default-browser-check`、`--new-window about:blank`；启动后读取 profile 下 `DevToolsActivePort` 并连接回环页面 WebSocket（`runtime/cdp.py`）。profile 位于 `.runtime` 下，Stop 时重试清理该 session 的 profile 目录；
- 单实例应用若把新窗口送到已有用户实例（默认桌面）：隐藏桌面超时检测不到窗口 → 结束子进程并报错，不接管默认桌面窗口。

**CDP 集成：**

- `capture.compose`：若 CDP 已附加且浏览器窗口位于 Z 序顶层，抓取 `Page.captureScreenshot` 并按 `window.screenX/screenY/outerHeight-innerHeight/devicePixelRatio` 计算物理内容区，叠加到 PrintWindow 合成画布上；Edge 实测与浏览器顶栏对齐；
- `Snapshot(use_dom=True)`：返回页面 DOM 交互/文本元素（屏幕物理坐标已按内容区+DPr 换算），label 可用于 Click/Type/Scroll；
- 输入：点落在浏览器内容区时，Click/Type/Scroll/Move 走 CDP `Input.dispatchMouseEvent`/`Input.insertText`；Type 通过 `document.activeElement` 回读验证；
- `WaitFor(use_dom=True)`：通过 CDP `document.body.innerText`、元素名/值与 `activeElement` 判断条件。

**私有剪贴板：**

- worker 内存对象，仅支持 Unicode 文本（MVP）；`Clipboard get/set` 工具描述明确写明“这是隔离桌面的私有剪贴板，不是 Windows 系统剪贴板”；
- `Type` 不调用系统剪贴板：优先 UIA `ValuePattern.SetValue`，其次 `WM_SETTEXT`/`EM_REPLACESEL`/逐字符 `WM_CHAR`，浏览器走 CDP `Input.insertText`；
- 应用自己的 Ctrl+C/Ctrl+V 菜单操作仍可能触及系统剪贴板，此限制写入文档。

### 4.6 Snapshot / label / WaitFor 兼容层

**`Snapshot`：**

1. 调用 worker `capture.compose` + `uia.snapshot`；
2. controller 使用 Pillow 在截图上绘制元素框与 label（复用/改编上游 `tools/_snapshot_helpers.py` 的响应构建、缩放、`region`、grid line 逻辑到 `compat/snapshot_format.py`）；
3. 返回格式与 Windows-MCP 保持一致：图像 + 文本摘要（窗口列表、交互元素、滚动元素、文本元素、坐标）；工具描述说明隐藏桌面下 UIA 可能较慢、不支持应用可能缺失；
4. 每次成功 `Snapshot` 整体替换 label 缓存并递增 `snapshot_epoch`；当前实现对已失效/不存在的 label 返回 `LABEL_NOT_FOUND`（提示重新 Snapshot），`LABEL_STALE` 为错误码预留；
5. label → 坐标使用原始未缩放画布坐标；对图像缩放/裁剪通过 `origin` 与 `scale` 换算，保持与上游 “image pixel → screen coordinate” 说明一致。

**`WaitFor`：**

- 保持上游参数：`condition`（`text_exists` / `active_window` / `element_exists` / `element_enabled` / `focused_element`）、`text`、`window_name`、`timeout`、`interval`、`use_dom`；
- controller 循环调用 worker `state.probe`（或 `uia.snapshot` 精简查询），每次轮询前检查门控状态和取消标志；
- 条件匹配逻辑借用上游 `_matches_wait_condition` 思路放到 `compat/wait_for.py`；
- `use_dom=True` 在无 CDP 时返回明确错误 `UNSUPPORTED_INTERACTION`；浏览器 CDP 已附加时走 DOM 快照/页面文本；不假装成功。

### 4.7 预览与门控

**Preview Server：**

- 启动于 `127.0.0.1` 随机空闲端口（`port=0`），仅回环；
- 每次进程启动生成 32 字节随机 token；访问需要 `?token=` 或 `X-Preview-Token`；
- 启动后把完整 URL 输出到 stderr，并写入 `.runtime/preview-url.txt`；`IsolationStatus` 只返回 `preview_ready`、`preview_port`，不把 token 暴露进模型工具结果；
- 端点：
  - `GET /?token=...` → 内嵌单页 HTML（无 CDN/外链）；
  - `WS /ws?token=...` → 文本事件（state/action/frame_meta）+ 二进制 JPEG 帧；
  - `POST /api/control`（`X-Preview-Token`）→ `pause | resume | stop`；
- 帧率：默认 2 fps（`WMIS_PREVIEW_FPS`，范围 1–10）；Running 时周期截帧，Paused 显示最后一帧并标记 stale，Idle/Stopped 显示状态占位；
- 页面内容：画面 img、状态徽标、最近 50 条动作记录（时间、工具、参数摘要、结果、耗时）、Pause/Resume/Stop 按钮、帧元信息（含 stale）；不显示敏感 token 之外的秘密。

**「接管」的范围：**

- MVP：只提供 `Pause / Resume / Stop`（暂停 AI、停止、恢复）；
- 未实现（可选增强）：预览页面在 Paused 状态下的“页面内接管”；当前只提供 Pause / Resume / Stop，不切换用户桌面、不捕获物理键鼠。

### 4.8 错误体系、超时与配置

**错误码（`errors.py`）：**

```text
ISOLATION_NOT_STARTED
ISOLATION_PAUSED
ISOLATION_STOPPED
ISOLATION_BUSY
WORKER_START_FAILED
WORKER_CRASHED
IPC_TIMEOUT
IPC_PROTOCOL_ERROR
UNSUPPORTED_APPLICATION
UNSUPPORTED_INTERACTION
CDP_UNAVAILABLE
CAPTURE_UNAVAILABLE
UIA_UNAVAILABLE
ELEMENT_NOT_FOUND
LABEL_NOT_FOUND
LABEL_STALE
WINDOW_NOT_FOUND
INPUT_NOT_VERIFIED
APPLICATION_LAUNCH_FAILED
TIMEOUT
INVALID_ARGUMENT
```

- 统一抛出 `WMISError(code, message, details=None, retryable=False)`，在工具层转换为 FastMCP `ToolError`，消息格式 `Error[CODE]: ...`；
- 校验类错误保留 `ValueError` 兼容上游（如 loc/label 同时缺失、clicks < 0）。

**默认超时/配置（环境变量前缀 `WMIS_`）：**

| 配置 | 默认 | 说明 |
|---|---|---|
| `WMIS_TRANSPORT` | `stdio` | MCP transport |
| `WMIS_PREVIEW` | `on` | 预览开关 |
| `WMIS_PREVIEW_PORT` | `0` | 0 = 随机空闲端口 |
| `WMIS_PREVIEW_FPS` | `2` | 1–10 |
| `WMIS_PREVIEW_MAX_WIDTH` | `1280` | 预览帧最大宽度（px） |
| `WMIS_CAPTURE_TIMEOUT` | `15s` | 单次合成截帧 |
| `WMIS_UIA_TIMEOUT` | `30s` | 单次 UIA 快照 |
| `WMIS_STEP_TIMEOUT` | `30s` | 单次 mutating 工具 |
| `WMIS_LAUNCH_TIMEOUT` | `15s` | 启动后等待窗口 |
| `WMIS_IDLE_STOP_SECONDS` | `0` | 预留（当前会话不会自动空闲停止） |
| `WMIS_SCREENSHOT_SCALE` | `1.0` | 对应上游截图缩放，但使用自有前缀避免污染原版 |
| `WMIS_MAX_IMAGE_SIZE` | `1920x1080` | 图像上限 |
| `WMIS_BROWSER_CDP` | `auto` | `off/auto/on` |
| `WMIS_RUNTIME_DIR` | `.runtime` | 日志/临时文件/浏览器 profile |
| `WMIS_LOG_LEVEL` | `INFO` | 日志级别 |

---

## 5. 工具面详细规划

### 5.1 隔离管理工具

| 工具 | 参数 | 行为 |
|---|---|---|
| `IsolationStatus` | 无 | 只读：阶段、状态、worker PID、桌面尺寸/DPI、preview 端口、最近错误、能力矩阵、上游基线、`upstream_body_modified: false` |
| `IsolationControl` | `action: start \| pause \| resume \| stop \| cleanup` | 驱动状态机并返回状态快照；与预览按钮共用同一会话对象 |

### 5.2 Windows-MCP 兼容工具

| 工具 | 参数（对齐上游） | 隐藏桌面实现 | 明确不支持/降级 |
|---|---|---|---|
| `Screenshot` | `use_annotation`, `width_reference_line`, `height_reference_line`, `display`, `region`, `save_path` | worker 合成帧；controller 保存文件/返回图像 | 空白/不可渲染窗口返回 `failed_windows` 元数据 |
| `Snapshot` | `use_vision`, `use_dom`, `use_annotation`, `use_ui_tree`, `width_reference_line`, `height_reference_line`, `display`, `region`, `save_path` | 合成帧 + UIA 树 + label 缓存 | `use_dom=True` 无 CDP 时明确报错；有 CDP 时走 DOM |
| `Click` | `label`, `loc`, `button`, `clicks` | UIA Pattern → 窗口消息 | 无法接受消息的 GPU/特殊控件报 `UNSUPPORTED_INTERACTION` |
| `Type` | `text`, `loc`, `label`, `clear`, `caret_position`, `press_enter` | UIA Value → `WM_SETTEXT`/`EM_REPLACESEL`/`WM_CHAR`，回读校验 | 无可用输入/回读不符明确报错 |
| `Scroll` | `loc`, `label`, `type`, `direction`, `wheel_times` | UIA ScrollPattern → 滚轮消息 | 无滚动接口的窗口报错 |
| `Move` | `loc`, `label`, `drag`, `from_loc`, `duration` | 逻辑指针消息 / 消息拖拽 | 依赖真实光标的 hover/drag 报错或标记未校验 |
| `Shortcut` | `shortcut` | 应用级快捷键消息 / UIA；维护逻辑焦点 | `win+r`、`win`、`alt+tab`、`ctrl+shift+esc` 等全局快捷键报错 |
| `Wait` | `duration` | controller 侧等待，可取消 | — |
| `WaitFor` | `condition`, `text`, `window_name`, `timeout`, `interval`, `use_dom` | 轮询 worker `state.probe`，每次检查门控 | 无 CDP 时 `use_dom` 报错；有 CDP 时走 DOM |
| `App` | `mode`, `name`, `window_loc`, `window_size`, `executable`, `args`, `cwd` | worker 内启动/调整窗口/逻辑切换 | `launch` 无法解析或 UWP/Store/explorer → 明确报错 |
| `DisplayInventory` | 无 | 返回隐藏桌面显示器/虚拟屏/DPI 元数据 | — |
| `MultiEdit` | `locs`, `labels` | 组合 `Type`，逐步检查门控与回读 | 任一步失败即返回失败并说明已完成步骤 |
| `MultiSelect` | `locs`, `labels`, `press_ctrl` | 组合点击 / UIA 选择 | 同上 |
| `Clipboard` | `mode: get\|set`, `text` | **私有虚拟剪贴板**；描述明确写非系统剪贴板 | 不支持富文本/文件格式 |

**不镜像的工具**：`ControlStatus`（所有权语义不同，由隔离管理工具取代）；`PowerShell` / `FileSystem` / `Registry` / `Process` / `Scrape` / `Notification`。

---

## 6. 与 Windows-MCP 的借用与同步机制

### 6.1 借用原则

- 本项目是**独立发行包**，不导入已安装的 `windows_mcp`，不从原安装目录运行时加载任何模块；
- 只选择性移植“纯逻辑/接口定义/响应格式/参数校验”，不搬运依赖默认桌面的桌面服务、输入注入、截屏后端和控制钩子代码；
- 每个借用文件在 `third_party/windows-mcp/UPSTREAM.md` 台账记录：上游路径、版本、本地目标、改动说明；
- 复制文件头部/目录保留 MIT 版权声明，`third_party/windows-mcp/LICENSE.md` 保留上游 LICENSE。

### 6.2 具体借用映射

| 上游文件（0.9.1） | 本地目标 | 处理方式 |
|---|---|---|
| `tools/_snapshot_helpers.py` | `compat/snapshot_format.py` | 保留 scale、MAX_IMAGE_SIZE、region、grid line、响应文本结构；去掉 `Desktop/DesktopState` 依赖和遥测 |
| `tools/input.py` 的 `_as_loc`/`_as_bool`/WaitFor 校验与匹配 | `compat/input_args.py`、`compat/wait_for.py` | 提取纯函数；`desktop` 调用替换为 `IsolationSession` 路由 |
| `tools/snapshot.py` 工具签名/描述 | `tools/snapshot.py` | 保持工具名、参数名与 schema；说明隐藏桌面限制 |
| `tools/input.py`、`tools/app.py`、`tools/multi.py`、`tools/display.py` 工具描述/参数 | 对应 `tools/*.py` | 重写执行体，保留对外契约 |
| `desktop/screenshot_file.py` | `compat/screenshot_file.py` | 沿用 save_path 规则（不覆盖已有文件等） |
| `desktop/utils.py` 文本清洗 | `compat/text.py` | 提取无依赖纯函数 |
| `tree/service.py` | `runtime/uia.py` | **仅作为 UIA 遍历/过滤/节点裁剪的参考思路**，按 worker 环境重写，不直接整文件复制 |
| `desktop/service.py`、`uia/core.py`、`desktop/screenshot.py`、`control*.py` | `runtime/*` | **不复制**，由隐藏桌面实现替代 |
| `tools/clipboard.py` | `tools/clipboard.py` | 保留模式，但执行改为私有剪贴板 |

### 6.3 上游更新流程（M5）

1. 固定 `UPSTREAM_BASELINE = "windows-mcp 0.9.1"`；
2. 上游新版发布时，由 `scripts/upstream_diff.py`（可选）把指定 tag 源码只读到系统临时目录（不安装、不覆盖原版），对比基线与新版；
3. 人工判断是否影响借用模块或工具 schema；
4. 手工移植改动到 `compat/` 或 `tools/`，更新台账并跑兼容测试；
5. 通过后更新 `UPSTREAM_BASELINE` 与 `UPSTREAM.md`，提交独立 commit；
6. 原版 windows-mcp 的安装目录、可执行文件、relay、全局配置永远不在操作范围内。

---

## 7. 分里程碑落地方案

### M0 — 工作区骨架（已完成）

已具备：Git 仓库、`pyproject.toml`、uv 环境、FastMCP server、`IsolationStatus`、冒烟测试、`third_party` 来源记录、`opencode.json`（新 MCP 条目 `disabled: true`）。

### M1 — 隐藏桌面运行时与生命周期探针（已完成）

**任务：**

1. `errors.py`、`models.py`、`config.py`；
2. `bridge/protocol.py` + `bridge/pipe.py`：长度前缀帧、JSON/二进制帧、服务端/客户端；
3. `controller/worker_manager.py`：ctypes `CreateDesktopW` + `CreateProcessW(lpDesktop)` + Job Object + 管道握手；
4. `runtime/desktop_api.py`、`runtime/worker.py`、`runtime/windows.py`；
5. `runtime/capture.py` 最小版：单窗 `PrintWindow` + 整屏合成；
6. 扩展 `IsolationStatus` / 新增 `IsolationControl(start/stop)`；
7. CLI `doctor --probe`：在隐藏桌面启动 worker，合成一帧写 `.runtime/probe.png`，输出诊断 JSON；
8. `tests/fixtures/win32_test_app.py`：纯 ctypes 创建含 `STATIC`、`EDIT`、`BUTTON`、`LISTBOX` 的标准 Win32 窗口；
9. 单测 + 集成测试：协议编解码、worker 生命周期、默认桌面隔离不变量。

**验收：**

- `doctor --probe` 成功：worker 运行在隐藏桌面，默认桌面 `FindWindowW` 找不到测试窗口；
- 默认桌面光标/前台窗口在探针期间不变；
- 合成图非空、尺寸正确；
- `stop`、controller 异常退出、worker 被杀三种路径均无残留进程/桌面句柄；
- `.venv` 中不存在 `windows_mcp` 包。

### M2 — 最小可用 POC（已完成）

**任务：**

1. `runtime/uia.py`：STA UIA 树、元素属性、节点裁剪、超时/重试；
2. `runtime/input_router.py` 基础路由：UIA Patterns + 窗口消息（Click/Type/WaitFor 所需）；
3. `controller/snapshot_cache.py` + `compat/snapshot_format.py` + `compat/input_args.py` + `compat/wait_for.py`；
4. 工具：`Screenshot`、`Snapshot`、`Click`、`Type`、`Wait`、`WaitFor`；
5. `preview/server.py` + `preview/static/index.html` + `controller/gate.py`；
6. `IsolationControl` 的 pause/resume/stop 接入门控与预览 API；
7. 集成测试：对 `win32_test_app.py` 完成“启动测试窗口 → Snapshot → label 点击 → Type 输入 → 回读 → WaitFor”闭环；
8. 预览测试：WebSocket 收到帧、Pause 拒绝后续操作、Stop 清理。

**验收：**

- 自建 Win32 测试窗口全流程通过；
- 预览页 1–3 fps 展示测试窗口画面与动作日志；
- 默认桌面 A1 不变量采样全部通过；
- 所有不支持路径返回 `WMISError`，不出现静默成功。

### M3 — Windows-MCP 兼容工具面 MVP（已完成）

**任务：**

1. 补齐 `Scroll`、`Move`（含消息拖拽尝试）、`Shortcut`、`App`、`DisplayInventory`、`MultiEdit`、`MultiSelect`、`Clipboard`；
2. `runtime/launch.py`：可执行启动、App Paths/PATH 解析、UWP/Store/`WindowsApps`/执行别名/explorer 拒绝、启动后窗口等待与失败回收；
3. `runtime/clipboard.py`：私有剪贴板；`Type` 私有输入路径完成；
4. 错误码全接入，日志与 `.runtime/logs`，工具描述写清限制；
5. `third_party/windows-mcp/UPSTREAM.md` 补齐借用台账；
6. 测试矩阵：自建测试窗口、简单 WinForms/Win32 第三方程序、Explorer 本地文件夹、不可支持应用（预期显式失败）；
7. 项目级 `opencode.json` 的 `isolcua` 条目在验收通过后启用，并在 README 给出配置方式（仅项目级，不部署到全局）。

**验收：**

- 工具名/参数与目标列表一致；模型可通过 `Snapshot` label 完成交互；
- 不支持应用/操作全部有明确错误码；
- 系统剪贴板序列号在 `Type`/`Clipboard` 操作期间不变；
- `App launch` 不会使用 Shell/Start Menu，Store 应用被提前拒绝；
- 原版 windows-mcp 仍可按原方式独立工作。

### M4 — 浏览器 CDP、硬化与生产化（已实现，可选增强未做）

**任务：**

1. `runtime/cdp.py`：Chromium/Edge 独立 profile 启动、读取 `DevToolsActivePort`、回环 WebSocket 连接、截图/点击/输入/滚动/快捷键；
2. `capture.py`/`Snapshot` 集成：对已连接 CDP 的浏览器页面可用 CDP 截图/输入；无 CDP 时维持显式降级；
3. 稳定性：请求取消、超时、worker 崩溃恢复、Job Object 兜底、并发压力、内存/帧率预算；
4. 预览增强：动作时间线、stale 状态、可选页面内接管（Paused 下经同一输入路由）、断线重连；
5. 安全：最小环境变量、token、日志脱敏、`.runtime` 清理策略、异常输入校验；
6. 性能与长稳：重复 start/stop、长时间预览、多窗口合成、UIA 慢应用超时；
7. 打包与文档：`uv build`、`uv tool install` 独立安装验证、README/使用说明/兼容矩阵/故障排查；
8. 可选 `scripts/upstream_diff.py` 与基线同步说明。

**验收：**

- Edge/Chromium 在独立 profile 下完成页面点击、输入、滚动、截图；
- 连续运行与异常路径无残留进程、无管道泄漏、无默认桌面输入；
- 预览 1–10 fps 稳定，Pause/Resume/Stop 响应及时；
- 全部自动化测试通过，A1–A6 验收通过。

### 时间估算汇总

- M1：1–2 天
- M2：4–7 天
- M3：5–8 天
- M4：1–2 周
- 总计约 **4–6 周**（单人，与调研结论 3–6 周一致）

---

## 8. 测试与验收方案

### 8.1 单元测试

- 协议：帧编解码、半包/粘包、超长帧拒绝、二进制帧元数据；
- RPC：request id 对应、超时、取消、worker 崩溃；
- 门控：状态迁移表、Pause 立即拒新请求、在途操作结束、Stop 幂等；
- SnapshotCache：label 解析、epoch 失效、缩放/裁剪坐标换算；
- 输入参数：`_as_loc`、`_as_bool`、WaitFor 参数校验与条件匹配；
- 应用解析：WindowsApps、执行别名、App Paths、禁止 Shell 启动；
- 预览：token 校验、仅 127.0.0.1、控制 API token 校验；
- 静态检查：AST/字符串扫描 `runtime/`/`bridge/` 不含 `SetCursorPos`、`mouse_event`、`keybd_event`、`SendInput`、`BitBlt` 禁配调用。

### 8.2 集成测试

测试用 `tests/fixtures/win32_test_app.py`（纯 ctypes Win32 标准控件）作为回归基线：

1. **隐藏桌面隔离**：启动 worker 和测试窗口；从默认桌面进程 `FindWindowW` 查不到；默认桌面光标、前台 HWND/标题、剪贴板序列号在操作前后不变；
2. **截帧**：测试窗口包含按钮/编辑框/列表，合成图像素非空且窗口区域颜色/尺寸符合预期；
3. **闭环**：`Snapshot` → 拿 label → `Click` → `Type` → 读回 → `WaitFor(text_exists)`；
4. **预览**：连接 WebSocket 收帧事件/二进制帧；POST `/api/control` pause 后下一次 `Click` 返回 `ISOLATION_PAUSED`；resume 后恢复；stop 后 worker 退出；
5. **清理**：正常 stop、controller 进程被强制结束、worker 进程被结束三种场景，检查无残留 `windows_mcp_isolated.runtime.worker` 进程，连续 5 次 start/stop 正常；
6. **独立**：确认 `.venv` 无 `windows-mcp` 发行包；原版安装目录文件清单/核心文件哈希前后不变；
7. **MCP stdio 端到端**：用 FastMCP `Client(StdioTransport)` 启动 `isolcua-mcp serve`，调用工具并校验返回结构与错误码。

### 8.3 手工验收矩阵

| 类别 | 示例 | 预期 |
|---|---|---|
| 自建标准控件窗口 | 按钮/编辑框/列表/滚动条 | 全部工具通过（回归基线） |
| 经典 Win32/WinForms | 第三方小工具、对话框 | 支持范围内通过 |
| 资源管理器 | 打开文件夹、选择、查看菜单 | 基础操作通过；部分 shell 交互报错 |
| Edge/Chrome | 独立 profile 页面 | M4 通过 CDP 支持 |
| 记事本/WPF/Store 应用 | 实测判定 | 可用则通过；不可用或可能落到用户桌面则明确报错，不影响用户 |
| 游戏/GPU/Canvas | 不投入支持 | 明确 `UNSUPPORTED_INTERACTION` |

### 8.4 性能与资源目标

- Worker 启动（含隐藏桌面 + 握手）：目标 < 3 s；
- 自建测试窗口 `Screenshot` 合成：目标 < 500 ms（2560×1600 单窗口可接受至 1.5 s）；
- UIA `Snapshot`（小测试窗口）：目标 < 5 s；硬超时 30 s；
- 预览帧率：默认 2 fps，最大 5 fps，帧宽限制 ≤ 1280 px；
- Worker 空闲内存：目标 < 150 MB（不含启动的应用与浏览器 profile）。

---

## 9. 风险清单与应对

| 风险 | 影响 | 应对 |
|---|---|---|
| 隐藏桌面不渲染 WPF/UWP/GPU 窗口 | 截图空白、无元素 | 明确兼容矩阵；`PrintWindow` 多标志尝试；检测异常帧并报错；浏览器走 CDP；不静默降级 |
| UIA 在隐藏桌面慢/超时 | Snapshot/输入慢 | 节点裁剪、缓存、超时、有限重试；避免对整树无限重试 |
| 窗口消息输入与真实键鼠差异 | 菜单/拖拽/快捷键失败 | 分控件/应用选择路由；操作后回读；失败报错并提示不支持 |
| Store/UWP/单实例应用落到用户桌面 | 破坏隔离承诺 | 启动前识别路径并拒绝；`CreateProcess` 直接启动，不用 ShellExecute；启动后只接受隐藏桌面内窗口，超时清理进程 |
| `SendMessage` 被无响应窗口阻塞 | worker 卡死 | 一律 `SendMessageTimeoutW`；UI 操作串行 + 总超时 + 取消 |
| 预览服务内存/端口泄露 | 资源占用 | 随机回环端口 + token；单页零外链；停止时关闭 server；帧尺寸限制 |
| 16 GB 内存偏紧 | 与用户应用争资源 | worker 轻量；浏览器按需；Stop 彻底回收；长稳内存测试 |
| 隐藏桌面不是沙盒 | 安全误判 | 文档明示同账号/文件/网络；不暴露主机级工具；最小环境变量；后续可加应用/目录白名单 |
| 与上游 Windows-MCP 语义漂移 | 提示词/工作流失效 | 固定基线 + 借用台账 + 工具契约测试；上游更新只做选择性移植 |
| 同时启用两个 MCP 引起模型混用 | 操作对象混淆 | 两个 server 名称不同、作用桌面分离；MVP 前新 MCP 保持禁用；文档建议同一任务只用其一 |

---

## 10. 默认选择

以下按推荐默认确定，如有不同可在进入 M1 前调整：

1. **单 worker 会话**：一个 controller 进程内同一时间只服务一个隐藏桌面会话，mutating 操作串行；
2. **OpenCode 启用**：M2/M3 验收通过后，已把项目级 `opencode.json` 中的 `isolcua` 启用（去掉 `disabled`）；
3. **浏览器 CDP**：已在 M4 实现 Edge/Chromium 独立 profile + CDP 截图叠加/DOM/输入；
4. **不把 `PowerShell`/`FileSystem` 等主机工具搬进新 MCP**：继续由原版 windows-mcp 提供，减少新 MCP 的安全面；
5. **默认预览端口随机、帧率 2 fps**：URL 写 `.runtime/preview-url.txt` 并输出到 stderr，不把 token 暴露进工具返回值；
6. **直接在现有 `main` 上按里程碑提交**：每个里程碑单独 commit，便于回滚。

---

## 11. 实施结果（2026-12-22）

**已完成（M0–M4）**

- Git 仓库与文档、OpenCode V2 项目配置（新 MCP 条目已启用）、项目 `AGENTS.md`、`third_party` 上游许可证与借用台账；
- `bridge/`：长度前缀 JSON/二进制帧、双单向命名管道（c2w/w2c）、RpcClient 超时/关闭处理（CancelIoEx）；
- `controller/`：隐藏桌面 `CreateDesktopW`、`CreateProcessW(lpDesktop)`、Job Object、WorkerHandle 清理与 profile 回收、门控状态机、隔离会话、Snapshot label 缓存；
- `runtime/`：Win32 ctypes 封装、隐藏桌面窗口枚举、`PrintWindow` 合成（含 Z 序与 region/scale/标注）、UIA（comtypes/FindAll）、输入路由（UIA Pattern → 窗口消息 → CDP）、应用启动与 UWP/Store/explorer 拒绝、私有剪贴板、浏览器 CDP；
- `preview/`：127.0.0.1 随机端口 + token、WebSocket 帧流（JPEG）、动作时间线、Pause/Resume/Stop API、静态页面（零外链）；
- `tools/`：16 个 MCP 工具（IsolationStatus/Control、Screenshot/Snapshot、Click/Type/Scroll/Move/Shortcut/Wait/WaitFor、App、DisplayInventory、MultiEdit/MultiSelect、Clipboard）；
- `__main__.py`：`serve`（可选预览/`--no-preview`）、`doctor --probe`（隐藏桌面探针写 `.runtime/probe.png`）；
- 自动化测试：`tests/unit` + `tests/integration` 共 18 项通过，覆盖协议、门控、缓存、快照格式、静态禁止 API 检查、隐藏桌面隔离/截帧、MCP 工具闭环/Pause、预览鉴权与 WS 帧、Edge CDP 快照/截图/点击/输入、profile 清理；
- 原版 windows-mcp（0.9.1）、relay、全局 OpenCode 配置与系统设置保持未改动；本项目 `.venv` 不含 `windows_mcp`。

**未做 / 可选维护项（M5 及增强）**

- M5：`scripts/upstream_diff.py` 只读上游 diff 辅助脚本与系统化同步流程；
- 预览页 Paused 状态下的“页面内接管”UI；
- 更多应用兼容矩阵实测与更细的按应用输入路由；
- 空闲自动停止（`WMIS_IDLE_STOP_SECONDS` 当前仅保留配置字段）。


---

## 12. 第二轮预览与监控改造（已实现，2026-12-22）

### 12.1 目标

1. 监控只在**前端可见且在线**时渲染；无查看者/标签页隐藏时不截帧、不推流；
2. 前端在线期间保持目标帧率（默认 2 fps，可配 1–10），任何情况下不低于下限 1 fps；
3. 监控端永远显示**完整虚拟屏幕**（所有窗口按 Z 序合成），不是单窗口裁剪；
4. 监控端可**接管并操控**隔离桌面（页面历史旧称“虚拟桌面”，现统一为隔离桌面）：鼠标移动/点击/拖拽/滚轮/键盘/中文 IME 文本，接管期间 AI 操作暂停；
5. 不修改原版 windows-mcp；现有工具与测试回归通过。

### 12.2 实际架构

```text
预览页（可见性上报 + 输入捕获）
  │ WS：viewer.active / input(pointer/wheel/key/text)
  │     state / action / frame_meta / 完整屏幕 JPEG
  ▼
PreviewServer + PreviewBroker（controller）
  ├─ ViewerRegistry：viewerId→active；仅 active>0 时启动管线，宽限 400ms 后停止
  ├─ Capture 线程：循环 session.preview_capture（超时 0.5–0.9s），保存最新帧
  ├─ Emit 线程：绝对时间调度按目标 fps 广播；无新帧时重发最近成功帧（stale=true）保底 ≥1 fps
  └─ Input 队列线程：仅在 control_owner=user/state=paused 时调用 session.preview_input
        │ preview.start/stop/capture（独立队列，不占 AI 工具 RPC 锁）
        ▼
Worker
  ├─ PreviewCaptureThread：fullscreen compose_frame（region=None）→ JPEG（960 宽等比）
  ├─ CDP 后台读线程 + Page.startScreencast/stopScreencast：最新页面帧缓存，不再轮询 captureScreenshot
  ├─ 主 UI 线程：preview.input → InputRouter（CDP 页面或 UIA/窗口消息）
  └─ 每窗 Z 序合成：PrintWindow 底图 + 该浏览器窗口自己的 CDP 页面图层
```

### 12.3 按需渲染与帧率保障

- `PreviewServer.start()` 不再启动常驻帧循环；仅写 URL、启动 HTTP/WS；
- 前端 WS 连接后发送 `{"type":"viewer","active": <document.visibilityState==="visible">}`；
- `PreviewBroker` 在 `active_count==0` 时：`rendering=false`，不调用 `session.preview_capture`，停止 CDP screencast，清除缓存帧；
- 第一个 active viewer 到达时：创建 capture/emit 线程；capture 线程先调用 `preview.start`；
- emit 线程以绝对截止时间每 `1/WMIS_PREVIEW_FPS` 发送一帧：有新帧则 `stale=false`，没有则重发上一帧并标记 `stale=true`（`seq` 不变），因此即使 capture 慢/失败也持续达到目标帧率且 ≥1 fps；
- 最后一个 active viewer 隐藏/断开后宽限 `WMIS_PREVIEW_GRACE_MS`（默认 400ms）再停止管线；
- 预览 capture 请求走 worker 独立 `preview.*` 队列与 `PreviewCaptureThread`，不进主线程工具队列、不占 `Session._rpc_lock`；worker reader 对堆积的 `preview.capture` 做队列上限保护（qsize≥2 丢弃新的，由 stale 兜底）。

### 12.4 完整屏幕与 CDP screencast

- `compose_frame` 新增 `window_overlays: {hwnd: {data, rect}}`：逐窗从底到顶绘制，先贴 PrintWindow 底图，再在同一 Z 位置贴该窗口的 CDP 页面帧；不再在所有窗口之后统一贴 overlay，也不再有 `z_index==0` 限制；
- `preview.capture` 固定 `region=None, display=None`，输出 JPEG：`fullscreen=true, origin_x/y, capture_width/height, width/height`，宽高比与原虚拟屏一致；
- `CdpSession` 改为后台 WebSocket 读线程 + pending 响应表：命令超时不阻塞连接与后续命令（旧响应按 id 忽略）；`Page.screencastFrame` 事件解码后缓存最新 JPEG 并回 Ack；`Page.captureScreenshot` 仅工具按需调用且超时缩短为 2.5–3s；
- 浏览器启动增加 `--disable-backgrounding-occluded-windows`、`--disable-renderer-backgrounding`、`--disable-background-timer-throttling`、`--disable-features=CalculateNativeWinOcclusion`；
- `_browser_window(geo)` 按与 CDP 页面内容区的最大重叠选择浏览器主窗口，避免选中同进程空白辅助窗口。

### 12.5 接管与预览输入

- `IsolationSession` 新增 `control_owner`（`ai`/`user`）、`takeover()`、`release_control()`：
  - `takeover`：保存原状态，切 `Paused + owner=user`；AI mutating 工具返回 `ISOLATION_USER_TAKEOVER`；`pause/resume` 在接管期间同样拒绝；
  - `release`：`owner=ai` 并恢复接管前状态（Running/Paused）；
  - 非接管时 `preview_input` 返回 `ISOLATION_TAKEOVER_REQUIRED`；
- HTTP `POST /api/control` 支持 `pause|resume|stop|cleanup|takeover|release`；
- WS 上行协议：
  - `{"type":"viewer","active":bool}`
  - `{"type":"input","action":"pointer","event":"down|move|up","nx":0..1,"ny":0..1,"button":...,"buttons":...,"clicks":...,"modifiers":[...]}`
  - `{"type":"input","action":"wheel","nx":...,"ny":...,"dx":...,"dy":...}`
  - `{"type":"input","action":"key","event":"down|up","key":"Enter","code":"Enter","modifiers":[...]}`
  - `{"type":"input","action":"text","text":"上海海事大学"}`
  - 下行：`input_ack` / `input_error`（pointer move 不返回 ack 以减少干扰）；
- 坐标：前端发送相对完整帧的归一化 [0,1] 坐标；worker 用隐藏桌面虚拟屏物理 metrics 映射；
- 前端：`contain` 等比定位 `img`（不裁剪），指针捕获拖拽、右键/中键、滚轮、隐藏 textarea 捕获 IME 组合输入，`compositionend`/`input` 发送最终文本；「接管控制」「释放控制」按钮；
- Worker `InputRouter.preview_input`：
  - 点落 CDP 页面内容区 → CDP `Input.dispatchMouseEvent`/`KeyEvent`/`insertText`/`mouseWheel`；
  - 经典窗口 → `PostMessage`（mouse/key/WM_CHAR）或 `WM_SETTEXT` 文本回读校验（经典 Edit 验证通过）；
  - 记录动作时间线：`Preview:pointer`、`Preview:text`、`Preview:key`、`Preview:wheel`。

### 12.6 新增配置

| 配置 | 默认 | 说明 |
|---|---|---|
| `WMIS_PREVIEW_FPS` | `2` | 目标帧率 1–10 |
| `WMIS_PREVIEW_MIN_FPS` | `1` | 在线期间最低帧率（自动夹到 ≤ 目标帧率） |
| `WMIS_PREVIEW_MAX_WIDTH` | `960` | 完整屏幕预览帧最大宽度 |
| `WMIS_PREVIEW_JPEG_QUALITY` | `70` | 预览 JPEG 质量 30–95 |
| `WMIS_PREVIEW_GRACE_MS` | `400` | 最后查看者隐藏/断开后的停止宽限 |

### 12.7 新增/更新测试（共 21 项）

- `tests/unit/test_preview_broker.py`：无查看者不采集；active 后快速出帧；capture 失败时 stale 重发保持 ≥1 fps；隐藏后停止；
- `tests/integration/test_isolated_runtime.py::test_preview_on_demand_fps_fullscreen_and_controls`：无查看者/未上报 active 不出帧；active 4 秒内 ≥1 fps 且最大帧间隔 ≤1.05s；JPEG 全屏 640×400（capture 2560×1600，非单窗口裁剪）；隐藏后停止出帧；Pause/Resume/Stop 与 403 鉴权；
- `test_preview_takeover_and_input_classic_window`：未接管拒绝输入；接管后 AI 返回 `ISOLATION_USER_TAKEOVER`；预览指针点击测试按钮、点击输入框并键入中文 `上海海事大学` 回读验证；释放控制后状态恢复且动作时间线含 `Preview:pointer`/`Preview:text`；
- `test_browser_cdp_preview_fps_and_takeover_input`：Edge 预览 4.5 秒 ≥1 fps 且最大间隔 ≤1.05s；全屏元数据；接管后通过预览点击页面按钮并输入中文，释放后 DOM 文本 `Clicked`、输入框值 `上海海事大学`；
- 其余单元/集成/冒烟测试回归通过（协议、门控、缓存、快照格式、静态禁止 API 扫描、隐藏桌面生命周期/隔离、MCP 工具闭环、CDP）。

**未做的可选增强**：预览页仅在页面可见时渲染已实现；空闲自动停止（`WMIS_IDLE_STOP_SECONDS`）与 M5 上游 diff 脚本仍为可选项。


## 13. 第三轮增强：原生监控窗口、1080p、AI 指针与控制同意（已实现，2026-12-23）

> 本节记录最新实现；与 §4.7、§12 中“960 宽 / 秒级租约 / Paused 接管”等旧描述冲突时，以本节为准。

### 13.1 目标与验收

1. 预览默认 **1080p**（保持 16:10，2560×1600 → 1728×1080），可手动切换 720p（1152×720）/ 480p（768×480），不裁剪、不变形。
2. 目标帧率 10 fps（`WMIS_PREVIEW_FPS`，1–10）；在 Edge + CDP 页面下实测 1080p 约 10.0 fps、平均单帧合成 34 ms（静态）/ 56 ms（动态），约 95%+ 帧为新鲜帧；不足时仍以 `stale` 帧保底 ≥1 fps。
3. 监控界面改为**独立的 PySide6 原生窗口 + 系统托盘**，不再是浏览器标签页：
   - 隔离桌面启动时自动弹出（`WMIS_MONITOR=on`，默认开启）；
   - 关闭窗口仅隐藏到托盘，托盘可重新唤起；单实例（`QLocalServer` named pipe，第二次启动只通知已有窗口）；
   - 窗口内不再提供退出按钮；托盘菜单唯一的「退出」项是唯一退出入口：隔离桌面运行/暂停，或仍有共享桌面/虚拟桌面VDD会话/待处理申请时先弹置顶顶层确认框（始终 parentless + topmost，窗口隐藏到托盘也可见），确认后停止会话/收回共享（还原被迁移窗口）并整体退出窗口与托盘（带防重入）；没有任何活动时直接退出监控；关闭监控窗口 X 只隐藏到托盘、保持虚拟桌面与服务运行且可由托盘恢复；外部停止会话或连接断开时自动退出；
   - 主窗口默认只保留画面与工具（控制状态、允许/拒绝、接管、分辨率、帧率上限、共享审批/收回）；FPS/seq/timings/pointer 调试信息仅在 `WMIS_MONITOR_DEBUG=1` 时出现诊断开关且默认隐藏；日志仅写 `.runtime/logs/monitor-<port>.log`，不弹控制台。
4. AI 持有控制权时在监控窗口叠加**逻辑指针**（箭头 + 点击波纹 + “AI”标签），坐标为隐藏桌面虚拟屏坐标，只在客户端绘制，不写入截图；用户持有控制权时隐藏。
5. 控制权改成与 Windows-MCP 真实桌面一致的**控制同意（consent）模型**：
   - 隔离桌面启动后默认 `control_owner=user`；
   - AI 调用 `IsolationControl(action='request_control', reason='...')` 申请；监控窗口显示原因、倒计时（`WMIS_CONTROL_CONSENT_SECONDS`，默认 10 秒）、允许/拒绝；
   - 用户允许立即生效；倒计时结束且用户没有拒绝、也没有在预览画面中操作桌面时，**默认自动允许 AI 接管**（`last_end_reason=request_timeout_grant`）；若用户在倒计时期间操作了桌面，则自动放行取消，控制权继续归用户；
   - **AI 控制没有租约、不会超时**，长期保持直到用户 `takeover` 或会话结束；
   - 人工接管后 AI 再次操作返回 `CONTROL_REQUIRED`，必须重新申请；`release` 不会自动把控制权交还 AI；
   - 批准/拒绝只能由本地受 token 保护的窗口接口触发，AI 工具无法自行批准；AI 的 `request_control` 不接收可操纵的时长参数。

### 13.2 架构变化

```text
PreviewServer（controller，127.0.0.1）
  ├─ GET /, /api/status；POST /api/control（新增 approve_control / deny_control / set_resolution / stop）
  ├─ WS：viewer / input / resolution / frame_meta / 二进制 JPEG / state
  └─ 会话进入 running 时以 DETACHED_PROCESS 启动独立 monitor 进程：
       stdin/stdout/stderr = DEVNULL；WMIS_MONITOR_PORT/TOKEN 经环境变量传入；
       单会话只启动一次；会话停止/服务停止时终止遗留进程。

monitor（PySide6，独立进程，用户默认桌面）
  ├─ client.py：websockets.sync 回环客户端（自动重连、队列发送输入）、urllib 控制请求
  ├─ app.py：VideoWidget（JPEG 显示、AI 指针 QPainter 叠加、鼠标/滚轮/键盘/IME 路由）
  │          MonitorWindow（工具条、倒计时、托盘图标与菜单、关闭到托盘、退出逻辑）
  └─ __main__.py：文件日志、单实例 QLocalServer、应用入口

worker（隐藏桌面）
  ├─ InputRouter：AI 逻辑指针状态（x/y/down/seq/press_seq/press_ts/action/source）+ 预览输入
  ├─ CaptureResult.pointer → 帧元数据 pointer
  ├─ 预览按档位 max_image_size（1920×1080 / 1280×720 / 854×480）等比适应
  └─ CDP 叠加层：OpenCV imdecode/resize/cvtColor + 最近一帧缓存；窗口粘贴与 JPEG 编码用 Pillow
```

### 13.3 关键实现点

- **1080p 合成热路径**：`compose_frame` 按输出分辨率直接合成；窗口底图/缩放结果缓存；CDP 叠加层用 OpenCV（`INTER_AREA` 下采样）解码缩放，按 `data` 对象身份与目标尺寸缓存最近结果，静态页面不再重复解码；JPEG 编码保留 Pillow（实测比 OpenCV 编码快）。Windows 上 OpenCV 默认线程池开销大，不启用 `setNumThreads(1)` 反而更快。
- **分辨率切换**：WS `{"type":"resolution","resolution":"720p"}` 或 HTTP `set_resolution`；会话更新 `preview_resolution`，下一帧 `preview.capture` 使用新边界框；帧元数据带 `resolution` 与实际宽高；浏览器调试页与原生窗口下拉框同步。
- **AI 指针**：`InputRouter._pointer_update()` 在 AI 的 click/type/scroll/move/drag 中更新；click 用 `try/finally` 清除按下态；拖拽逐步更新；`ai_pointer_state()` 随预览帧返回。监控窗口只在 `control_owner=ai` 时显示。
- **控制申请状态**：`IsolationSession` 维护 `owner ∈ {user, ai}`、`pending_request {id, reason, requested_at, expires_mono, user_active}`、`last_end_reason`、`control_timer`；`_refresh_control_locked()` 在到期时执行“自动允许 / 用户活跃则不放行”；定时器与 `status()` 双重刷新，定时器总是广播权威状态。
- **用户输入与自动允许**：`preview_input` 在用户操作时把 `pending_request.user_active` 置真，确保倒计时结束不抢走控制；用户点击窗口按钮不经过隐藏桌面输入。
- **多窗口 CDP 跟随**：`_browser_window()` 无 geo 时改为选择 z 序最顶层无 owner 浏览器窗口；新增 `_switch_cdp_to_active_window()`（`App switch` 同步调用）与 `InputRouter.cdp_follow_window`（AI CDP 路由发现顶层为另一浏览器窗口时先切换目标），修复双 Edge 窗口切换后 CDP 仍操作旧窗口页面的问题。
- **AI Computer Use 窗口选择**：AI `_click_action` / `move(drag)` 复用窗口命中测试（标题栏拖动/双击最大化/最小化/最大化/关闭按钮）、点击可见区域置前激活；新增 `_cdp_ai_point` 在 CDP 路由前校验最顶层窗口避免跨窗口穿透；`App(mode='switch')` 恢复最小化窗口并支持 `window_id` 精确选择；实测 AI 通过 MCP 工具完成拖动、最小化、恢复、重叠窗口切换。
- **窗口手动操控**：`InputRouter` 通过 `WM_NCHITTEST` 识别标题栏/边框/系统按钮，实现预览内窗口拖动、边框缩放、双击标题栏最大化/还原、最小化/最大化/关闭按钮处理；点击背景窗口自动置前激活；新增预览输入 `window` 动作（activate/minimize/maximize）支持监控窗口下拉列表还原最小化窗口（隐藏桌面无任务栏）。`show_monitor` 显式清除最小化状态并临时置顶带前，修复托盘/任务栏恢复不可见。
活动标签页跟随只在 worker 请求队列空闲时执行（间隔 ≥1.5s、UIA 超时 0.2s），不再在 `preview.input` 热路径同步调用 UIA；预览服务端输入队列只合并无按键的悬停 move，拖拽 move（`buttons != 0`）全部保序送入 worker；双窗口 + 每 50ms 连续移动 20 次后点击 ack 延迟实测平均 46.7 ms、最大 98.2 ms（修复前秒级）。人工接管补充：CDP 页面几何在浏览器窗口矩形变化/超时后刷新；带标题浏览器气泡不再按模态弹窗拦截；UIA 回退支持地址栏/工具栏聚焦与 ValuePattern 文本/退格输入；`takeover` 时重置预览输入手势状态。
- **多标签/多窗口渲染管线**：主线程每 ~1 秒用 UIA `selected_tab_name` 读取当前选中标签页标题并与 CDP target 匹配，自动切换到活动目标；同一浏览器进程的多个无 owner 顶层窗口全部缓存底图（修复第二个窗口每帧 `PrintWindow` 约 50 ms 导致 1080p 掉到 4 fps）；捕获超时立即开始下一次捕获而非空睡一个间隔；监控 FPS 仅统计新画面帧。
- **CDP 稳定输入**：`CdpSession` 增加独立 writer 线程与出站队列，reader 线程不再同步发送 `Page.screencastFrameAck`，避免发送阻塞导致所有命令超时；输入命令超时从 4s 缩短到 1.8s 并触发重连（`InputRouter._cdp_retry` → `WorkerRuntime._reconnect_cdp` 重新附着页面目标后重试一次）。
- **实时帧率**：监控窗口工具条始终显示最近 1 秒实际收到的帧数（`帧率 xx.x fps`）；此前该指标属于隐藏调试信息，按用户要求改为常显。
- **协议健壮性**：`encode_json_frame` / `encode_binary_frame` 递归替换 UIA 文本中偶发的孤立 UTF-16 代理项，避免偶发 UIA 名称导致 JSON 编码失败。
- **错误码**：`CONTROL_REQUIRED`、`CONTROL_PENDING`、`CONTROL_REQUEST_NOT_FOUND`；移除租约到期错误。
- **配置**：新增 `WMIS_PREVIEW_RESOLUTION`（默认 `1080p`）、`WMIS_MONITOR`（默认 `on`）、`WMIS_MONITOR_DEBUG`（默认 `0`）、`WMIS_CONTROL_CONSENT_SECONDS`（默认 `10`）；`WMIS_PREVIEW_MAX_WIDTH` 默认改为 `0`（不限制，仅可选上限）；移除租约相关配置。
- **依赖**：新增 `PySide6-Essentials`（原生窗口/托盘）、`opencv-python-headless` + `numpy`（叠加层加速）。

### 13.4 测试与实测（50 项）

- `tests/unit/test_control_consent.py`（8 项）：默认用户持有、申请不自动授权、AI 控制无超时、倒计时空闲自动允许、用户操作时不自动允许、拒绝/错误 id、人工接管后重新申请、分辨率校验、预览悬停不取消自动允许而真实输入会取消。
- `tests/unit/test_monitor.py`（5 项，offscreen）：默认只显示工具且无诊断入口、调试面板默认隐藏、VideoWidget 绘制/隐藏 AI 指针、`PreviewServer` 每个会话只启动一次 monitor 且传参/禁用正确、PreviewClient 正确解包 `frame_meta.meta`（含 pointer）。
- `tests/integration/test_isolated_runtime.py`：新增 `test_preview_default_1080p_resolution_switch_and_ai_pointer`，校验默认输出 1728×1080、AI 点击后帧元数据指针坐标、切换 720p 后输出 1152×720；既有按需预览/接管/CDP/弹窗/细窄浮层回归全部通过。
- 监控窗口冒烟补充：Edge 卡住场景（输入 CDP 超时）修复后，监控工具条显示 `帧率 10.0–11.0 fps`。
- 1080p 10 fps 实测（Edge + 本地页面，10 秒目标，60 帧采样）：
  - 静态页：平均合成 34.4 ms/帧，avg_fps≈10.0，stale 3/69（含启动首帧与一次底图刷新），max_gap≈0.109 s；
  - 持续 DOM 重绘页：平均合成 56.4 ms/帧，avg_fps≈10.0，stale 3/69，max_gap≈0.123 s，720p 切换后下一帧 1152×720。
- 监控窗口手动冒烟：自动弹出；点击“允许”后 `control.owner=ai`；点击“接管控制”后 `control.owner=user, last_end_reason=takeover`；关闭窗口后 WS viewer 变 inactive 且进程驻留托盘；再次执行 monitor 单实例只通知已有窗口显示；停止会话后 monitor 进程退出。

---

## 14. 第四轮：渲染管线重构（已实现，2026-12-23）

> 本节记录渲染管线重构；与 §12/§13 中“每帧全量 PrintWindow / preview.capture 轮询 / 单管道传输”冲突时，以本节为准。

### 14.1 起因（日志与代码证据）

- 旧日志（`.runtime/logs/`）中 10 次 `capture.compose` 耗时 **15.34–15.45 s**（控制器 15 s 已超时，worker 仍卡在 `PrintWindow`）；
- `PrintWindow` 无超时/无预检/无隔离；工具捕获跑在 worker 主 STA 线程，一次挂死即让所有工具与接管输入停摆；
- 预览线程在发送异常时静默死亡且不恢复，之后 `preview.capture` 被静默丢弃，预览永久失效；
- 每帧对所有可见窗口重采集、每帧 4+ 次全量枚举（含每窗口 `OpenProcess`）、两次整幅拷贝；
- 采集使用枚举时的旧矩形 → 窗口切换/缩放/弹窗瞬间撕裂、错位、拉伸；CDP overlay 几何变化时整层消失；
- 大帧与工具响应共用一条管道（队头阻塞、无写超时）；监控端在 GUI 线程同步解码、Qt 队列无上限；
- 预览帧此前完全没有日志，无法测量。

### 14.2 目标架构

```text
worker（隐藏桌面）
 ├─ 主 STA 线程：UIA / 输入 / 生命周期 / 短 RPC        ← 永不执行 PrintWindow
 ├─ CaptureService：预检 + 请求 helper + 超时杀进程重拉 + 窗口隔离退避 + 槽位管理
 ├─ RenderPipeline：快照 diff → 脏判定/遮挡剔除/预算调度 → numpy 合成 → 未变化短路 → 编码
 ├─ 帧推送线程 ──▶ 独立帧通道（w2c-frames，带写超时）
 │                    ▲
 │        命名管道（JSON 控制）+ 共享内存（位图零拷贝）
 │                    ▼
 └─ capture_helper（独立进程，隐藏桌面，继承 Job Object，仅 ctypes）
      校验窗口 → rect(before) → CreateDIBSection(hSection) → PrintWindow → rect(after)
      before≠after → ok=false(geometry_changed)

controller
 ├─ FrameChannelReader（后台读线程，只保留最新帧）
 ├─ PreviewBroker（保留 preview_capture(timeout=1.2) 契约，语义改为“等下一帧”）
 ├─ PreviewServer（每客户端 size-1 最新帧槽 + 独立 drain 任务）
 └─ Monitor（FrameDecoder 后台解码 + 最新帧合并 + stale 跳过；GUI 只绘制）
```

### 14.3 关键实现点

- **采集子进程（`runtime/capture_helper.py` + `capture_ipc.py` + `capture_service.py`）**
  - helper 由 worker 用 `CreateProcessW(lpDesktop=<隐藏桌面>)` 拉起，继承 Job Object（worker/控制器退出必定回收，无孤儿进程），`CREATE_NO_WINDOW`（不产生会被枚举到的控制台窗口），只依赖 ctypes（启动约 230 ms）。
  - 位图走共享内存：`CreateDIBSection(hdc, bmi, DIB_RGB_COLORS, &bits, hSection, offset)` 直接把 DIB 建在 section 上（实测 `dib_on_section=true`，零拷贝）；不可用时回退私有 DIB + 一次 `memmove`，协议不变。
  - 控制走一对命名管道，worker 侧复用 `RpcClient`；单窗口超时（预览 0.25 s / 工具 1.5 s）→ `TerminateProcess` + 后台重拉 + 该窗口**指数退避隔离**（0.5→8 s），隔离期沿用缓存帧并在 meta `degraded_windows` 标注。
  - 预检 `IsHungAppWindow`（不发消息）；helper 侧同样校验 `IsWindow`/可见/非最小化/未挂死。
  - **几何一致性**：采集前后各读一次窗口矩形，不一致即 `geometry_changed`（worker 丢弃本次位图、沿用缓存），彻底消除切换/缩放/弹窗瞬间的撕裂与拉伸。
  - 调试开关 `WMIS_CAPTURE_HELPER=off` 退回进程内 `PrintWindow`（无隔离，仅排障用）。
- **缓存与调度（`runtime/capture.py::RenderPipeline`）**
  - 脏判定：新增/几何变化/标题变化/尺寸变化/输入 epoch 变化/年龄超限；被上方不透明窗口完全遮挡且已有缓存的窗口本帧跳过（低频兜底刷新）；单帧时间预算（预览 = 0.6 × 帧间隔）用尽后剩余窗口复用缓存。
  - 菜单（`#32768`）、tooltip、Chromium owned popup 等瞬态窗口低优先级且失败不计入 `failed_windows`；`SysShadow` 直接跳过。
  - 自适应：持续超预算时按 `capture_pressure` 放宽后台窗口刷新年龄；几何变化但未及重采时用缓存位图缩放过渡（`WMIS_PREVIEW_ADAPTIVE=off` 可关）。
  - 合成改为 numpy RGB 画布 + OpenCV 缩放（去掉两次整幅拷贝）；帧签名（窗口指纹 + 位置 + overlay）未变时复用上一帧 JPEG，跳过合成与编码。
  - CDP overlay 在几何刷新失败时沿用上一帧（最多 1 s）而不是整层消失；预览帧 meta 不再携带 `displays`。
- **可观测性（`runtime/diagnostics.py`）**：worker 每帧耗时/慢帧/丢弃/采集超时计数与 p50/p95；`preview.diagnostics` RPC；`IsolationStatus.preview.diagnostics` 输出计数器、延迟分位数、helper 状态与隔离窗口列表。
- **独立帧通道（`bridge/frames.py`）**：worker 在 preview 激活期间按 fps 自主推送帧；`FrameChannelWriter` 写超时即 `CancelIoEx`+`CloseHandle` 自毁（不再无限阻塞 worker 线程）；`FrameChannelReader` 只保留最新帧；`session.preview_capture` 优先消费通道，不可用时自动回退 `preview.capture` RPC。新增 `preview.configure` RPC 让分辨率切换实时下推到推送流；`WMIS_FRAME_CHANNEL=off` 可一键回退。
- **端到端最新帧**：`PreviewServer` 每客户端 size-1 槽 + 独立 drain 任务（慢客户端不拖累他人）；`Monitor` 新增 `FrameDecoder`（后台线程解码、只保留最新帧），重复 stale 帧跳过解码与重绘；`VideoWidget.set_frame` 保持兼容并新增 `set_image`。
- **不变量**：禁用 API 守卫（新模块均在 `runtime/`、`bridge/` 顶层）、只用 `EnumWindows`+`PrintWindow`(+CDP)、空桌面合法、全部窗口失败仍 `CAPTURE_UNAVAILABLE`、按需渲染 + 400 ms 宽限 + stale 保底、档位与帧 meta 键不变、预览不占 `Session._rpc_lock`。

### 14.4 测试与实测

- `tests/integration/test_capture_helper.py`（4 项）：隐藏桌面零拷贝采集、挂死窗口超时隔离 + helper 重拉、shutdown 回收 helper 进程、几何不符/超大请求拒绝。
- `tests/integration/test_render_pipeline.py`（2 项）：完整会话中挂死窗口不阻塞预览与工具路径（并被隔离、helper 存活）；窗口缩放/切换期间帧持续输出。
- 全量 `uv run pytest -q`：**56 项通过**（单元 43 + 集成 13）。
- 实测：helper 拉起约 230 ms；`dib_on_section=true`；620×420 窗口单次采集往返平均 24.7 ms；帧通道 3 秒 28 帧（10 fps 目标，单帧 p50 3 ms / p95 44 ms）；静态桌面 20 帧总耗时 80 ms（19 帧命中未变化短路）。

### 14.5 画面周期性闪烁修复（2026-12-23）

**现象**：预览画面在“已有画面”与“更新画面”之间来回跳动，周期 1–2 s。

**复现手段**：完整链路复现脚本（PreviewServer + WS 查看者 + Edge/CDP + 多个窗口 + 每秒一次工具截图），逐帧解码后做图片指纹，检测真正的 `A→B→A` 回跳，并记录叠加层目标、降级窗口、预算推迟与忙帧。

**根因（四个独立缺陷）**：

1. **帧签名使用对象身份**：未变化短路靠“签名与上一帧相同”复用上一帧 JPEG，而 CDP 叠加层签名写的是 `id(data)`。旧 screencast 帧回收后新帧常复用同一内存地址 → 签名相同 → 把更早的 JPEG 当作“未变化”发出；窗口层的 32×18 降采样指纹同样会误判。→ 改为内容校验（CRC32+Adler32，整幅位图约 1 ms；叠加层对原始字节）。
2. **工具路径与预览共用同一缩放缓存**：每次 `Screenshot` 都让预览层尺寸失配，预算用尽时预览贴出“工具分辨率缩放”的旧位图（`stale_scaled`），与下一次新鲜采集交替出现。→ 按输出几何隔离缓存（layers / overlay cache / JPEG 复用状态各自独立，`MAX_OUTPUT_STATES=4`）。
3. **冷启动/重置后的缺窗口帧**：`preview.start` 会 `pipeline.reset()` 清空缓存，预算用尽时“还没有缓存层的窗口”被推迟 → 那一帧缺窗口（黑洞），下一帧补齐。→ 无缓存层的窗口不受预算限制（`MAX_MUST_CAPTURES=6`），且 `preview.start` / `preview.configure` 不再清空缓存；缺窗口在 `degraded_windows` 以 `no_bitmap` 标注并计数。
4. **WS 查看者身份错配**：监控窗口重连复用 `vid=monitor-<port>`，旧连接的 `finally` 会误删新连接的帧状态并调用 `viewer_disconnected`（管线被停 → `preview.stop/start` → 再次触发第 3 点），旧 drain 任务发送失败还会把新连接踢掉，形成断开重连循环（重连退避 0.4–1.5 s，正对应 1–2 s 周期）。→ 帧状态绑定具体 websocket；清理/踢人只作用于自己那条连接；`PreviewBroker.viewer_connected` 在重连时保留查看者可见性状态。

**加固**：CDP 几何刷新失败时不再按 1 s 宽限期丢弃叠加层——只要浏览器窗口仍在且未移动，就持续贴上一帧页面（标记 `stale`），避免页面区域在“实时叠加层”与“PrintWindow 底图（旧页面）”之间切换。

### 14.6 浏览器外框周期性消失（真实根因）与采集质量守卫（2026-12-23）

**现象**：预览画面在「有浏览器外框」与「外框消失」之间来回跳动，周期 1–2 s。

**取证（用户真实会话）**：

- 逐帧分析（WS 只读查看者 + 图片指纹）：整条流只有两张 JPEG 交替（`f4afc027` 有外框 / `bc0acc46` 无外框），翻转间隔 1.0–1.2 s，序列号单调；
- 差异图：变化区域**只有浏览器外框**（标签栏 + 地址栏 + 工具栏按钮），页面区域完全一致；
- 连续两次强制采集同一窗口（`Screenshot region=[0,0,2560,140]`）：一次有完整外框，一次**完全空白**。

**根因**：`PrintWindow(PW_RENDERFULLCONTENT)` 在隐藏桌面上对 Chromium 窗口**间歇性返回未合成的空白表面**；管线把它当作正常位图缓存 ~1 s（旧代码是 5 s，所以以前罕见），于是每 ~1 s 翻转一次。这与帧复用、帧签名、WS 投递顺序都无关。

**修复 — 采集质量守卫**（`runtime/capture.py`）：

- 新位图与上一张按**水平 8 分带**比较亮度标准差；某一带从"有结构"（std ≥ 6）掉到 `< 35%` 即判为空白/未合成；
- 命中后**立即重试一次**；重试仍空白则**保留旧位图**并在 `degraded_windows` 标注 `blank_capture_rejected`，连续 3 次才接受（说明窗口真的变了）；
- 叠加层窗口（页面由 CDP 实时提供）的底图刷新周期从 1 s 回到 **5 s**；
- 开关 `WMIS_CAPTURE_QUALITY_GUARD=off` 可关闭（仅用于对照/排障）。

**A/B 实测**（同一脚本、同一浏览器、独立会话、25 s）：

| | 外框翻转 | 可疑空白采集 | 保留旧位图 |
|---|---|---|---|
| 守卫 off | **4 次**（5.5 / 10.7 / 15.8 / 20.9 s，周期性） | 不检测 | — |
| 守卫 on | **1 次**（仅冷启动） | 36 次，全部被重试救回 | 0 |

空白采集率约 43%（84 次尝试中 36 次可疑），说明该现象在隐藏桌面上是常态。

### 14.7 取消最低帧率与帧复用（2026-12-23）

按需求改为：**实际帧率 = 隐藏桌面渲染速度**；下一帧未渲染时监控端保持上一帧（`VideoWidget` 本来就保留 `_pixmap`）。

- `PreviewBroker` 删除 emit 线程与 `stale` 重发；capture 循环**产出即推送**；
- `WMIS_PREVIEW_MIN_FPS` 保留解析但不再使用（`status().fps_min = 0`、`stale` 恒为 false）；
- 新查看者连接/激活时**立即收到当前最新一帧**（`PreviewBroker.latest_frame()` + `PreviewServer._send_latest_frame`），避免重开监控窗口时黑屏等待；
- 监控端工具条在 **2 s 无新帧**时显示 `画面未更新 Ns`，把"渲染卡死"与"画面本来没变"区分开；
- 连接活性由客户端 2 s 一次 `ping/pong` 保证；
- 测试契约同步更新：broker 单测改为"capture 失败时不再出帧"；集成测试的帧间隔断言从 ≤1.05 s 放宽到 ≤2.0 s（现在测的是真实渲染间隔）。

**不变量**：按需渲染 + 400 ms 宽限保留；帧 meta 键不变（`stale` 字段保留但恒为 false）；禁用 API 守卫不变。

**验证**：`uv run pytest -q` 全量 66 项通过（单元 51 + 集成 15）。

## 15. 第五轮：单一来源渲染（已实现，2026-12-23）

> 本节取代 §14 中与「CDP 页面叠加层 / 采集质量守卫 / 叠加层窗口 5 s 底图刷新」相关的描述；§14 的其余部分（独立采集子进程、缓存与预算调度、独立帧通道、端到端最新帧、取消帧复用）继续有效。

### 15.1 起因与阶段 0 实验

用户反馈：监控里浏览器只剩网页内容，地址栏/收藏栏整块消失；帧率在 9/10 之间波动且左侧按钮跟着移动；画面仍有问题。

阶段 0 在**独立运行时目录**里起隐藏桌面 + Edge（不碰用户会话），对「启动参数 × 采集前置动作 × `PrintWindow` 标志 × 场景」做矩阵采样：

- **进程内 `PrintWindow(PW_RENDERFULLCONTENT)` 对 Chromium 完全确定**：约 3000 次采集、8 个场景（静止 / 持续重绘 / 空闲 30 s / 导航 / 新建并切换标签 / 移动 / 缩放 / 最小化恢复）× 条件（固定窗口 / 最大化 / CDP screencast / 顶部遮挡窗口 / 共享内存 DIB / 经由 helper 子进程），外框空白 0 次、分带结构骤降 0 次。
- **`PrintWindow(flags=0)`（legacy `WM_PRINT`）对 Chromium 返回 TRUE，但外框整块空白**（网页区域正常），耗时仅 3–4 ms——这正是「外框消失」的样子。
- 因此**不需要**软件渲染（`--disable-gpu` 等）或采集前置动作（`RedrawWindow` / `DwmFlush` 等）；浏览器启动参数保持不变。

### 15.2 真实根因：采集子进程的 DIB 槽位缺陷

`capture_helper.DibPool.acquire` 命中已有条目时**没有把该位图重新选入内存 DC**；`PrintWindow` 永远画进「最后创建的那个 DIB」，而 worker 按请求的 `offset` 读另一个槽位，于是读到陈旧或空白像素（首帧、缩放瞬间的纯色）。多槽位 / 多窗口尺寸时必然发生。

- 证据：守卫调试转储显示「第一次尝试」整窗 8 个分带 std ≈ 0.2（纯色），「重试」正常；修复后 `capture_blank_suspected` 从 190/200 降为 **0/60**。
- 上一轮把它误判为「Chromium 在隐藏桌面上间歇性返回未合成表面」，并用「相对上一张比较 + 连续 3 次空白就接受」的守卫去掩盖；该守卫在真实数据上大量误报（工具路径 190/200），而 `strip2.png` / `baidu-check.png` 里的空白外框正是**读错槽位**的结果。

### 15.3 目标架构与不变量

- **单一来源**：每个像素只来自窗口自己的 `PrintWindow` 位图；没有第二个来源（删除 CDP 网页叠加层）。
- **失败永不覆盖有效位图**：采集失败即沿用上一张有效位图，并在 `degraded_windows` 标注；降级在监控窗口可见。
- **内容不做接受/拒绝判断**：没有「连续 N 次就接受」的出口；只有计数观测（`capture_uniform_chromium`）。
- **工具路径与预览路径同源同校验**：AI 的 `Screenshot`/`Snapshot` 与监控画面来自同一套来源与规则。

### 15.4 实现要点

- `runtime/capture_helper.py`：每次请求把该槽位的 DIB **重新选入**内存 DC，渲染后用 `GetCurrentObject(OBJ_BITMAP)` 自检（不一致返回 `dib_mismatch`）；legacy 回退仅限非 Chromium 窗口（Chromium 的 `WM_PRINT` 表面没有浏览器外框）；reply 增加 `flags_used`；销毁位图前先选入 1×1 占位位图。
- `runtime/capture_service.py`：计数 `capture_fullcontent_ok` / `capture_legacy_fallback`。
- `runtime/capture.py`：删除 `window_overlays` / `overlay_max_age` / 叠加层缓存与签名 / `_decode_overlay` / 相对比较守卫 / 3 次放行；所有采集失败统一进 `degraded_windows`（`capture_failed:<reason>`、`geometry_changed`、`gone`、`not_visible`）；顶层窗口年龄 = 0.8 × 帧间隔且**按帧起点计时**（否则一次占满帧间隔的采集会让下一帧被跳过）；后台窗口防饿死下限 1 s；压力信号相对**帧间隔**（`frame_ms`）；`capture_uniform_chromium` 计数（几何未变却整窗纯色，按通道 std 判定）；**刚创建 / 几何刚变化后的纯色采集重试一次**（`capture_uniform_retry`，50 ms 后），重试结果一律采用——既去掉重绘瞬间的空白帧，又不会把真正纯色的窗口永久卡住。
- `runtime/worker.py`：删除 `_window_overlays` / `_sync_cdp_geometry` / `_stale_overlay` / screencast 启停 / `WMIS_CAPTURE_QUALITY_GUARD`；预览单窗口截止时间 0.25 s → **1.0 s**（实测 p95 ≈ 104 ms、偶发离群 >500 ms，避免误杀 helper 与隔离窗口）；向管线传 `top_max_age` / `frame_ms`。
- `runtime/cdp.py`：删除 screencast（`start/stop_screencast`、`latest_screencast`、frame ack）、`screenshot_png`、`_send_no_wait`；CDP 仅用于输入、DOM 快照与导航。
- `controller/session.py` / `worker_manager.py`：能力位 `cdp_screencast` → `single_source_render`；移除守卫相关环境变量透传。
- `monitor/app.py`：工具条左侧恢复为状态点 → 状态文字 → 允许/拒绝，右侧为窗口选择 → FPS 固定宽度信息区（`帧率 x.x · 新画面 y.y fps` / `画面未更新 Ns` / `降级 N 窗口`，宽度按字体度量一次算定）→ 接管控制/分辨率/关闭；FPS 数字位数变化不移动状态、审批或其他按钮，空白的"画面未更新 / 降级"标签隐藏不占位；降级窗口在画面上画橙色虚线描边与文案；「窗口」下拉框改固定宽度。

### 15.5 测试与实测

- 新增 `tests/unit/test_capture_pipeline.py`（6 项：失败沿用上一张有效位图并标注、几何变化标注、内容不被审判且纯色只计数、几何变化后的纯色采集重试一次、内容签名复用/不复用、叠加层参数已移除）；删除 `tests/unit/test_capture_quality_guard.py`；`tests/unit/test_monitor.py` 增加信息区与降级标记用例；`tests/integration/test_isolated_runtime.py` 的浏览器用例改为单一来源断言；新增 `tests/integration/test_browser_render_stability.py`（Edge + 第二个不同尺寸窗口，20 s 脚本化缩放 / 切换 / 工具截图；浏览器**首次绘制之后**外框空白 0 帧、legacy 回退 0、`PrintWindow` 失败 0，创建/缩放瞬间的纯色帧单独统计）。
- 实测（隔离运行时，60 s，最大化 Edge 2586×1626）：外框空白 0、失败 0、legacy 0、降级 0；单帧采集 p50 83 ms / p95 104 ms；约 8.7 fps，**每帧都重新采集顶层窗口**；helper 请求 p50 52 ms / p95 64 ms。
- 双窗口（Edge 顶层 + 被遮挡的测试窗口，30 s）：顶层每帧采集，后台窗口约 0.9 次/秒刷新（防饿死下限生效），无降级。
- 采集耗时偶发离群（>500 ms，约 0.8% 帧）来自 worker 侧大位图处理而非 `PrintWindow`；因此把预览单窗口截止时间放宽到 1.0 s。

## 16. 三路线统一口径与 VDD 默认策略（2026-12-25）

- **路线 1 隔离桌面**：隐藏 `CreateDesktop` 桌面内 AI 新开自己的窗口；保留，不与 2/3 混用——“虚拟桌面”专指路线 3 的 VDD 虚拟显示器，非 Windows 任务视图虚拟桌面。
- **路线 2 共享桌面**：`ShareWindow` 借用用户真实桌面已有窗口，`PrintWindow` 直抓 + posted 输入，零安装；明写缺点（被遮挡 Chromium/视频可能停止重绘、GPU/DRM 表面可能抓不到、Qt 自绘输入未验证、非隔离）。
- **路线 3 虚拟桌面VDD（虚拟桌面（VDD））**：共享窗口经批准临时移到虚拟显示器，WGC 抓帧走真实 DWM/GPU 渲染；依赖用户手动安装的签名版 MttVDD 驱动，推荐在具备条件时使用。
- `WMIS_VDD_MODE` 默认由 `off` 改为 `prefer`（auto）：安全 VDD + WGC 可用时 `ShareWindow(placement='auto')` 默认走路线 3，否则静默回退路线 2 并返回 `fallback_reason`；`off` 强制 2，`require` / `placement='virtual'` 不可用时报 `VDD_UNAVAILABLE`。WGC 建链失败时还原窗口并回退路线 2（`fallback_reason=wgc_unavailable`）。申请沿用监控窗口自动唤起 + 10 秒倒计时默认同意，文案明确迁移/还原。
- 共享会话与状态暴露 `route`（`shared-desktop` / `shared-vdd`）、`route_name`、`limitations`、`fallback_reason`；`opencode.json` 移除硬编码 `DISPLAY9` 与尺寸，依赖自动选择。

## 17. 路线 3 整屏共享改造与监控退出修复（2026-12-25）

### 17.1 任务 A：监控窗口退出统一走托盘

- 删除工具栏 `close_btn`（「关闭虚拟桌面」）、`#danger` 样式及 `_update_controls` / `_on_action_result` 中对它的依赖；窗口 X 仍只隐藏到托盘。
- 托盘「退出」是唯一退出入口：隐藏桌面 `state in {running, paused}`，**或**仍有共享会话 / 待处理共享申请时，弹出始终 parentless + `WindowStaysOnTopHint` 的置顶确认框（窗口隐藏到托盘也可见），确认后 `post_control("stop")`（`IsolationSession.stop()` 的 idle 分支同样会 `shared.release_all()`，回收共享并还原窗口）再整体退出；没有任何活动时直接 `_finish_quit()`。本地 `_exit_in_progress` 防重入，停止失败时复位。
- `tests/unit/test_monitor.py` 更新并新增 idle 无共享直接退出、idle 有共享会话/待处理申请弹确认并 stop、可见窗口确认框仍置顶等用例。

### 17.2 任务 B Phase 0：PoC 结论（已实测）

1. **整屏采集**：`.venv` 的 `windows_capture.WindowsCapture(monitor_index=N)` 的 `monitor_index` 是 **1-based 的 EnumDisplayMonitors 顺序**（本机 index 1 = 主屏 2560×1600，index 2 = `\\.\DISPLAY5` 1920×1080）；`probe_virtual_display` 选中的 `\\.\DISPLAY5` 映射为 index 2，抓到的帧尺寸 1920×1080，画面为虚拟显示器桌面（壁纸/任务栏/应用窗口）。`monitor_index_for_display` 按设备名映射、校验 rect；`WgcMonitorSession` 再校验帧尺寸等于显示器 rect，绝不硬编码顺序或尺寸。
2. **弹窗采集与输入**：在 `\\.\DISPLAY5` 上用临时 Edge 配置打开收藏夹栏，posted 点击「College」后，Chromium 弹出独立顶层 popup（`Chrome_WidgetWin_1`、无标题、owner=主窗口、同 PID、170×76）；该 popup 完整出现在整屏 WGC 帧中，并向该 popup HWND 发送 posted `WM_MOUSEMOVE / WM_LBUTTONDOWN / WM_LBUTTONUP` 成功点击「上海海事大学」触发主窗口跳转，popup 随即销毁。标准 Win32 文件对话框/经典控件沿用既有 posted 消息与 `WM_SETTEXT` 实测路径；Chromium 菜单通常无可用 UIA 节点，此时按整屏截图坐标点击；**IME 候选窗**可能出现在整屏帧中，但项目不支持向其发送 posted 输入，文档与 `limitations` 如实标注，不静默声称成功。
3. **只共享 VDD**：仅采集虚拟显示器；主屏窗口即使 DWM 不可见边框略微越过虚拟屏左缘（实测宿主终端 rect 右缘越过 11 px），按窗口中心是否在共享屏内判定，避免误判为共享屏窗口或 foreign 窗口。

### 17.3 任务 B Phase 1/2：实现摘要

- `runtime/wgc_capture.py`：新增 `WgcMonitorSession`（`monitor_index` 1-based、`cursor_capture=False`、事件驱动保存最新 owned BGR 帧、`health()` 暴露 `monitor_index`）。
- `controller/virtual_display.py`：新增 `monitor_index_for_display(display)`（按设备名映射 + rect 校验）；`VddJournal.window_records(entry)` 兼容新 `windows: [...]` 多窗口记录与旧单窗口记录。
- `controller/window_mover.py`：新增 `restore_window_records(records, restore_fn=...)` 逐窗恢复；`restore_window` 同时校验“回到原显示器 + 原 rect”（容差 2 px），对 Edge 等 per-monitor-DPI 应用在 `WM_DPICHANGED` 覆盖尺寸时用显式 `SetWindowPos` 复原原物理矩形（实测恢复后 rect 与分享前完全一致）。
- `controller/shared_desktop.py`：
  - `SharedSession` 新增 `share_mode`（`virtual-display` / `window`）、`allowed_pids`、`root_windows`、`moved_windows`、`adopt_failed`、`baseline_pid_windows`、`vdd_monitor_index`、`vdd_topology_before`；`route()` 仅在 virtual 且 capture_backend 为 `wgc` / `wgc-monitor` 时返回 `shared-vdd`；`public()` 暴露 `share_mode`、`display_device`、`display_rect`、`allowed_pids`、`root_windows`、`moved_windows` 摘要。
  - 路线 3 批准后把锚点窗口迁到 VDD，`_start_monitor_wgc` 启动整屏 WGC 并校验帧尺寸；失败先回退既有窗口级 WGC（`share_mode="window"`, `capture_backend="wgc"`），仍失败才还原并回退路线 2（`fallback_reason="wgc_monitor_unavailable"`）。同一虚拟显示器只保留一个整屏会话，后续批准窗口经 `_join_full_display_session` 迁入同一会话并加入 allowed 集合；多窗口记录同一 journal 条目。
  - 采集：整屏 WGC 帧作为 Screenshot/Snapshot/预览同源帧，meta 为 `width/height=1920×1080`、`origin=(2560,0)`、`route="shared-vdd"`、`route_name="虚拟桌面 (Route 3, VDD 整屏共享)"`、`share_mode="virtual-display"`、`capture_backend="wgc-monitor"`、`display_device`、`monitor_index`、`allowed_windows`；文字输出列出路线/模式/共享显示器/允许窗口。monitor WGC 会话关闭时降级为锚点窗口 PrintWindow（`fallback_reason="wgc_monitor_closed"`）。
  - 输入：`_target_at` 在共享虚拟显示器 rect 内按 EnumWindows z-order 命中顶层窗口，只允许批准 PID 及其 owner/owned 链，再下钻自身子窗口树（跳过 `WS_EX_TRANSPARENT`）；非允许进程窗口覆盖、空白/任务栏、标题栏非客户区、越界都返回明确 `UNSUPPORTED_INTERACTION`，不向非允许窗口发送消息。
  - Snapshot：对共享屏内所有可见允许顶层窗口（含同 PID popup/菜单/对话框）逐一调用只读 UIA 遍历并合并、按屏幕坐标统一标注；节点预算 400 共享，node_id 带窗口前缀避免冲突；文本列出允许窗口列表。
  - 让位：整屏共享不因物理键鼠/主屏前台让位；已有同 PID popup 在共享屏内直接允许并纳入 root_windows；同 PID 新窗口出现在主屏时 `_adopt_new_pid_windows` 自动迁到共享虚拟屏并记入 `moved_windows`（审批前已存在的同 PID 窗口记入 baseline 不迁移）；迁移失败或新窗口仍在主屏时以 `app_window_opened` 让位；其他进程窗口出现在共享屏时 `foreign_window_on_display` 让位且永不点击；锚点 `geometry_changed`/`window_hidden`/`window_lost` 规则保留。
  - 释放/收回/`release_all`/失败回退/启动 `_reconcile_vdd_journal` 逐窗还原所有迁移窗口；部分失败保留 journal 中 `phase="restore_failed"` 与 `restore_failure` 供下次恢复重试。
- 监控窗口/工具描述：共享申请文案改为“共享虚拟桌面整屏（含同应用弹窗/菜单/对话框），新窗口自动迁入，释放/收回全部还原，只共享虚拟显示器绝不抓主屏”；画面源 tooltip 路线 3 标注「整屏共享」；`tools/share.py`、`tools/snapshot.py`、`tools/input.py` 描述同步。

### 17.4 Phase 3：测试与验收

- 单元测试：`tests/unit/test_shared_capture.py` 新增整屏元数据、z-order 弹窗命中/其他进程拒绝/越界/空白/owner 链、foreign click 不发消息、同 PID 新窗口自动迁移与弹窗不让位、foreign 让位、第二窗口加入同一会话 + 多窗口 journal + 双窗口还原、monitor WGC 失败回退窗口级 WGC、monitor WGC 关闭降级 PrintWindow、多窗口 journal 崩溃恢复（全成功/部分失败保留）；`test_virtual_display.py` 新增 `monitor_index_for_display` 映射/校验与多窗口 journal 记录；`test_window_mover.py` 新增多记录逐窗恢复（含部分失败）；`tests/integration/test_wgc_capture.py` 新增真实 `WgcMonitorSession` 抓虚拟显示器帧与尺寸校验。
- 集成测试：新增 `tests/integration/test_vdd_full_display.py`（无安全 VDD / Edge 时自动跳过）：真实 Edge 临时配置分享后为整屏 1920×1080，Snapshot 定位并点击 College → 同 PID 独立 popup 出现在整屏 Screenshot 像素与 allowed 列表且不让位 → 点击「上海海事大学」主窗口跳转、popup 销毁；另一进程 fixture 窗口移到共享虚拟屏后 `foreign_window_on_display` 让位、输入路由拒绝且 fixture 按钮未被点击；release 后恢复原显示器与原 rect、journal 清除。
- 真实冒烟：在 `\\.\DISPLAY5` 上跑完整 Edge 临时配置流程并查看整屏截图确认 popup 与跳转页面；媒体/截图证据本地 `.runtime/` 不入库。现有路线 2（`vdd_mode="off"`）集成测试全部保持通过。
- 全套 `uv run pytest -q` 通过（137 项）；`uv build` 通过；提交前完成脱敏检查。任务 A 与任务 B 分开 commit。

## 18. 下一阶段规划交接（2026-12-25，待实施）

完整交接方案见本地 `.plan/2026-12-25-共享路径分层-审批修复-VDD按需挂载-部署文档.md`（`.plan/` 为本地交接目录，不入公开仓库）。要点：

1. **共享审批点击无响应核实与修复**：`monitor-6407.log` 两次记录 `control action approve_share failed: timed out`，证明点击已触发 loopback HTTP `approve_share`，但 `post_control(timeout=8.0)` 在 8 秒后超时；按钮无禁用/加载态，超时提示仅短暂画面消息。现有日志没有审批来源埋点，无法证明最终成功来自点击还是倒计时。计划：服务端 `approve_share` 改为「立即返回 `approving` + 后台执行迁移/WGC/回滚」；点击后立即取消倒计时并原子占住请求；记录 `approved_by`（`user_click`/`auto_countdown`/`user_api`）与分阶段耗时日志；监控按钮禁用+ loading+ 醒目错误恢复；审批超时提高。
2. **路径分层**：路线 2 `ShareWindow` 保持窗口级共享不变；路线 3 改为基于虚拟桌面的权限模型（推荐新增 `VirtualDesktop` 工具 + `target="vdd"`，`request`/`attach_window`/`status`/`release`），整屏采集、z-order 输入、合并 UIA、allowed 窗口集合、多窗口 journal 还原全部以虚拟桌面会话为中心，不再以锚点窗口为单位；已有用户窗口迁入 VDD 原则保留逐窗批准（`attach_window`）。备选为复用 `ShareWindow(placement='virtual')` 的兼容方案。
3. **VDD 按需挂载**：`WMIS_VDD_LIFECYCLE=monitor`（默认）让虚拟显示器仅在监控进程存活期间通过 Windows 显示拓扑 API（`SetDisplayConfig`/`ChangeDisplaySettingsEx`，先做非管理员 PoC）挂载为 1920×1080 非主屏扩展；监控退出/服务停止/崩溃恢复时从活动拓扑移除并清理 journal，避免鼠标平时滑入；`always` 保留旧行为，`visible` 作为可选增强。
4. **完整部署文档**：新增 `docs/deployment.md`，覆盖 Windows 11 + Python 3.14 + uv 环境、`uv sync`、MttVDD 签名驱动手动安装/1920×1080 非主屏配置/`doctor` 验证/卸载回滚、OpenCode 项目级 `opencode.json` MCP 示例与重启生效、端到端验收清单与故障排查；不同步全局安装或修改系统策略/Test Signing/Secure Boot。
5. 建议实施顺序：Phase 0 审批超时复现埋点 + VDD 拓扑 detach/attach PoC → Phase 1 审批修复 commit → Phase 2 `VirtualDesktop` 路径分层重构 commit → Phase 3 VDD 生命周期 commit → Phase 4 部署文档 commit → 全量 `uv run pytest -q`、`uv build`、脱敏检查并 push；完成后清理 `.plan/` 中该交接文件。

## 19. 下一阶段实施记录（2026-12-25）

### 19.1 Phase 0：审批超时复现与 VDD 拓扑 PoC

- **审批耗时实测（修复前）**：fixture 窗口 + `PreviewServer` `/api/control` 调 `approve_share`：Route 2 响应 12 ms、`_grant_request` 2.5 ms；Route 3 热态（VDD 已在位、WGC 已初始化）响应 235 ms，其中 `_start_monitor_wgc` 195 ms、`move_window` 12 ms、journal 写入 2.5 ms、probe 1 ms。热态未复现 >8 s；根因是旧实现把整条同步审批链（探测/保存/迁移/WGC 首帧/还原/回退）放在 HTTP 请求线程里执行，冷启动或回退链超过客户端 `timeout=8.0` 即误报超时，且没有审批来源与阶段耗时审计，无法区分点击/倒计时完成。
- **VDD 拓扑 PoC（非管理员）**：`QueryDisplayConfig(QDC_ONLY_ACTIVE_PATHS)` 枚举物理主屏 `\\.\DISPLAY1`（2560×1600）和 VDD `\\.\DISPLAY5`（VDD by MTT，1920×1080 @ 2560,0，60/1）；`SetDisplayConfig(SDC_USE_SUPPLIED_DISPLAY_CONFIG | SDC_APPLY | SDC_ALLOW_CHANGES)` 移除 VDD path 后只剩物理屏且分辨率/主屏不变；保存完整 path/mode 结构后同法重新合并 VDD path+source/target mode 可恢复 `DISPLAY5`，`probe_virtual_display` 恢复 `available=true`。结论：非管理员可安全 detach/attach，无需卸载驱动或提权。

### 19.2 Phase 1：共享审批立即确认 + 异步执行 + 来源审计 + 监控 UI

- `SharedDesktopManager.approve_share(request_id, source="user_api")` 原子取走 pending、取消倒计时 Timer、创建 approval 记录并启动后台线程执行 `_grant_request`，立即返回 `{"status":"approving","approval_id":...,"approval":{...},"source":...}`；倒计时到期（`pending_request`/`_on_pending_timer`）走同一异步路径并标记 `source="auto_countdown"`；已在审批中的重复点击/倒计时竞争返回 `already_in_progress`，不会二次批准。
- 审批记录与状态：`status.shared.approval` 暴露 `approval_id/request_id/source/state(approving|approved|failed)/stage/stages/completed_at/duration_ms/error/code/share_id`；会话 `public()` 增加 `approved_by`（`user_click`/`user_api`/`auto_countdown`）；`_grant_request` 分阶段计时 `probe_display/topology/save_state/move_window/journal/adopt_windows/start_capture/total`，写入 `.runtime/logs/controller.log` 并记录 `Share:approve` action（含来源、耗时、阶段）。
- HTTP 控制：`/api/control` 记录 `received/finished/latency_ms`，响应增加 `result`（审批调用返回 `approving`）；监控窗口 `approve_share` 提交 `source="user_click"`，审批/停止类 `post_control` 超时提升到 30 s。
- 监控窗口：点击「允许共享」后立即禁用允许/拒绝按钮、显示「正在共享…」并进入状态机；HTTP ack 成功保持 loading，最终由 WebSocket `state.shared.approval` 确认成功或失败；超时/失败恢复按钮并显示常驻红色错误条（`share_error_label`）+ 8 秒画面提示；同时新增虚拟桌面权限按钮与状态分支（Phase 2 接入后端）。
- 测试：新增 `tests/unit/test_approval_async.py`（立即返回/后台完成/重复点击幂等/倒计时竞态/自动批准来源/失败记录/HTTP 延迟 <1 s 与 controller.log 审计）；`tests/unit/test_monitor.py` 新增 loading、失败恢复、虚拟桌面请求 UI 用例；`tests/integration/test_shared_window.py` 适配异步审批。

### 20. Phase 2：路径分层（Route 2 窗口级 `ShareWindow` / Route 3 虚拟桌面权限 `VirtualDesktop`）

- 新增 `controller/virtual_desktop_manager.py`：`VirtualDesktopSession`（`session_id`、`scope`、`state`、`display`、`allowed_pids`、`allowed_windows`、`moved_windows`、多窗口 journal、`approved_by`、整屏 WGC 会话）与 `VirtualDesktopManager`（`request_virtual_desktop`、`request_attach`/`attach_window`、`detach_window`、`release_session`、`revoke`、`release_all`、status/approval 异步审计、整屏 capture/snapshot/input）。路线 3 会话不再需要锚点窗口：空虚拟桌面可观察/截图，允许窗口集合动态变化，隐藏/最小化迁入窗口只影响该窗口（命中返回 `WINDOW_NOT_RENDERABLE`）；同 PID 新窗口自动迁入，其他进程窗口让位且永不点击；WGC 整屏采集不可用时尝试重建一次，否则明确报 `CAPTURE_UNAVAILABLE`，绝不抓取主屏。
- 新增工具 `VirtualDesktop(action=request|attach_window|detach_window|list|status|release)`；`Screenshot`/`Snapshot`/`Click`/`Type`/`Scroll`/`Move` 新增 `target="vdd"`（或 `vdd:<session_id>`）经 `VirtualDesktopManager` 路由；`target="shared:<share_id>"` 仅用于 `ShareWindow` 路线 2。
- `SharedDesktopManager.request_share` 收敛为路线 2 窗口级（默认/仅接受 `placement="keep"`；`auto`/`virtual` 返回 `INVALID_ARGUMENT` 并提示 `VirtualDesktop`）；不再在初始化时读/恢复 VDD journal（迁移到 `VirtualDesktopManager`），`status.shared` 只返回窗口级会话与审批；`status.virtual_desktop` 返回 VDD 会话、审批与 VDD 信息。
- 监控窗口新增虚拟桌面权限控件（`vdd_allow_btn`/`vdd_deny_btn`/`vdd_revoke_btn`）与 status/pending 分支，加载/失败状态机与服务端审批一致；画面源选择器同时列出 Route 2 共享窗口与 Route 3 虚拟桌面源（显示“虚拟桌面 … · 整屏共享”）；预览循环按来源分派到 `shared.preview_raw` / `virtual_desktop.preview_raw`，`/api/control` 新增 `approve_vdd`/`deny_vdd`/`revoke_vdd`/`resume_vdd`/`request_vdd`/`attach_vdd_window`/`detach_vdd_window`，`_ensure_monitor` 在 VDD 待审批/审批中/会话活动时保持监控窗口。
- 测试：新增 `tests/unit/test_virtual_desktop_manager.py`（权限申请/批准/拒绝/倒计时来源/空桌面/attach_window/detach_window/release/多窗口 journal 崩溃恢复/预览与捕获元数据/z-order 输入与 foreign 拒绝/自动迁入/WGC 失败/观察只读/WGC 关闭重建或明确失败/隐藏窗口错误）与 `tests/unit/test_virtual_desktop_tools.py`（工具路由与 `target="vdd"`）；`tests/unit/test_shared_capture.py` 保留路线 2 用例并新增 `ShareWindow placement=auto|virtual` 显式报错用例；`tests/integration/test_vdd_full_display.py` 迁移到 `VirtualDesktopManager` 并实测通过真实 Edge 整屏流程（College 弹窗 → 上海海事大学跳转 → foreign 窗口让位 → release 还原原显示器/rect、journal 清除）。

### 21. Phase 3：VDD 按需挂载（`WMIS_VDD_LIFECYCLE`，默认 `monitor`）

- 新增 `controller/display_lifecycle.py`：`VddTopologyController` 通过 `QueryDisplayConfig`/`SetDisplayConfig`（非管理员，Phase 0 已验证）管理 MttVDD 虚拟显示器目标：`attach` 合并当前物理活动 path 与保存的 VDD path/source/target mode（无保存配置时按 preferred mode + 当前物理屏右侧自动生成），`detach` 仅保留物理 path 并压缩 mode 数组；两者都校验物理屏分辨率/主屏/布局不变与 `probe_virtual_display` 状态，失败或校验不通过时回滚原活动拓扑并记录 `last_error`；状态/拓扑保存到 `.runtime/vdd-topology.json`（含 `vdd_config`、`device`、`rect`、`original_topology`、`attached`、`lifecycle_mode`）。`WMIS_VDD_LIFECYCLE`：`monitor`（默认，监控进程存活即挂载，退出/停止/崩溃恢复移除）、`always`（兼容旧行为，不改拓扑）、`visible`（仅监控窗口可见且未最小化时挂载）；驱动未安装/不支持时 `supported=false` 并如实报告，不自动提权、不修改驱动。
- 生命周期挂钩：`PreviewServer.start()` 启动时 `reconcile_startup()` 清理上次崩溃残留 VDD，并注册 `atexit` 清理；`_ensure_monitor` 在监控进程成功启动后才 `session.set_monitor_running(True)`（attach），状态停止/空闲无共享活动时先 detach 再终止监控进程；新增 0.5s 监控进程看门狗线程，监控进程崩溃/异常退出时自动释放虚拟桌面会话（还原迁入窗口）并 detach；`PreviewServer.stop()`/`atexit` 先释放会话/detach 再结束；监控进程自身 `monitor/__main__.py` 退出时本地兜底 detach（controller 崩溃时避免 VDD 残留）。`VirtualDesktop(action='request')` 通过 `session.prepare_virtual_desktop()` 先挂载 VDD，请求失败时 `cleanup_prepared_virtual_desktop()` 回滚；挂载失败返回 `VDD_UNAVAILABLE`（不抓主屏、不回退路线 2）。`monitor_visibility` 控制动作供 `visible` 模式在窗口显示/隐藏/最小化切换时同步挂载状态。
- 状态/诊断：`IsolationStatus` 顶层新增 `vdd` 生命周期状态，`virtual_desktop.lifecycle`/`virtual_desktop.vdd` 同步 `lifecycle_mode`/`attached`/`attach_supported`/`detach_supported`/`last_error`/`topology_snapshot`；`settings` 暴露 `vdd_lifecycle`；`isolcua-mcp doctor` 输出 `vdd.lifecycle*` 字段并新增 `--vdd-attach-probe`（临时切换并恢复原状态的可恢复探测）；`opencode.json` 增加 `WMIS_VDD_MODE=prefer`、`WMIS_VDD_LIFECYCLE=monitor`。
- 测试：新增 `tests/unit/test_display_lifecycle.py`（fake DISPLAYCONFIG 后端：attach/detach 幂等、物理屏保持、保存位置恢复、monitor/visible/always/unmanaged 策略、apply 失败与校验失败回滚、启动 reconcile、attach_probe_restore、环境变量解析）；新增 `tests/unit/test_lifecycle_wiring.py`（session prepare/cleanup/失败、monitor exited 释放会话后 detach、PreviewServer 启动后 attach/停止 detach/启动失败不残留、监控本地兜底 detach）；新增真实集成测试 `tests/integration/test_vdd_lifecycle.py`（真实非管理员 detach→物理屏不变→attach→同 rect→真实 WGC 抓帧，并通过）；真实冒烟（`.runtime/smoke_lifecycle.py`，不入库）：监控运行前 reconcile 移除 DISPLAY5、monitor 进程启动后挂载回 2560,0 1920×1080 且 probe/WGC 可用、停止/监控进程崩溃后自动移除、物理屏保持 2560×1600 主屏不变；`doctor --vdd-attach-probe` 实测 `was_attached=true, attach_ok=true, detach_ok=true` 并恢复 attached=true。

### 22. Phase 4：完整部署文档与收尾

- 新增 `docs/deployment.md`：环境要求（Windows 11 家庭版 Build 26200、Python >=3.14、uv、Git、可选 Edge、交互式桌面会话）、`git clone` + `uv sync` 项目级 `.venv`（不全局安装）、MttVDD 签名驱动手动安装（Releases 链接、管理员/UAC、`VirtualDriverControl` 数量=1/1920×1080@60Hz/100%、物理屏主屏、扩展且不重叠、验证 `doctor`/`--vdd-attach-probe`/`--probe`、卸载回滚）、OpenCode 项目级 `opencode.json` 示例与关键环境变量（含 `WMIS_VDD_MODE=prefer`、`WMIS_VDD_LIFECYCLE=monitor`）及重启 MCP 生效方式、端到端验收清单（`pytest -q`、`uv build`、`doctor`、未启动监控 `vdd.attached=false` → 启动监控 attached=true → Edge 路线 3 整屏/弹窗/还原/journal 清除 → 托盘退出 VDD 消失 → 重启恢复 → 路线 2 `WMIS_VDD_MODE=off` 回归）、故障排查表与升级/卸载/安全/许可证说明。文档全部使用相对路径/占位符与 PowerShell 代码块，不含本机用户名或绝对私有路径。
- `README.md`：更新 18 个工具、Route 2/Route 3 分层说明、工具列表新增 `VirtualDesktop`、快速开始加入部署文档链接、配置表新增 `WMIS_VDD_LIFECYCLE` 并修正 `WMIS_VDD_MODE` 描述、文档索引加入 `docs/deployment.md`；路线 3 章节改写为 `VirtualDesktop` 权限模型 + 按需挂载 + 多窗口还原。
- `AGENTS.md`：同步路径分层（路线 2 窗口级 `ShareWindow` / 路线 3 `VirtualDesktop` 虚拟桌面权限与 `attach_window` 逐窗迁移审批）、当前状态（18 工具、异步审批审计、VDD 按需挂载生命周期、监控源选择器/错误条）、文档索引新增 `docs/deployment.md`。
- 最终验证：`uv run pytest -q` 全绿（159 项，含真实 `test_vdd_full_display.py` 与 `test_vdd_lifecycle.py`）、`uv build` 通过、`git grep` 脱敏检查通过；真实冒烟 `doctor --vdd-attach-probe` 与 `.runtime/smoke_lifecycle.py`（监控启动挂载/停止移除/进程崩溃看门狗移除/物理屏保持）通过；`.plan/` 交接计划已清理。

### 23. 规范放宽：虚拟桌面权限覆盖整个虚拟桌面（方案 2，2026-12-25）

- **用户决定**：AI 可以替用户处理窗口（还原/显示/迁移），尽可能全部放到虚拟桌面以减小对用户物理屏的影响；采用方案 2“VDD 权限覆盖整个虚拟显示器”。同步更新 AGENTS/README/部署文档与测试。
- **保留的边界**：初始 `VirtualDesktop(action='request', scope=...)` 仍需用户在监控窗口批准（或 10 秒倒计时自动同意，`approved_by` 审计）；只抓 VDD 虚拟显示器绝不抓物理主屏；输入仅 posted 窗口消息（client area，z-order 命中，跳过 `WS_EX_TRANSPARENT` 子窗），不发物理键鼠、不碰系统剪贴板、不做 UIA 写入、不抢物理屏前台焦点；迁移/调整/关闭窗口的原位置与状态记录 `.runtime/vdd-journal.json`，释放/收回/退出/崩溃恢复逐窗还原；不静默回退。
- **放宽内容**：
  1. `VirtualDesktop(action='attach_window')` 免二次确认即时生效（任意进程/窗口，不区分 PID/baseline），返回 `approved/attached/session/duration_ms/stages`，记录 `VirtualDesktop:attach` action 与 `controller.log`；`detach_window` 仍可单独迁回。`request_virtual_desktop` 在已有会话时带 `window_id` 也直接即时迁入。
  2. `window_mover.move_window_to_display(..., restore_minimized=True)` 支持最小化/隐藏窗口：保存原 `WINDOWPLACEMENT`（保留原最小化/隐藏状态），直接 `SetWindowPlacement` 还原并移动到 VDD 目标位置，失败回滚原 placement；`restore_window` 对原最小化窗口按“回到原显示器 + 恢复最小化状态”校验。
  3. 虚拟桌面内所有非 shell 窗口（含其他进程已有/新窗口）自动 allowed：`_is_window_allowed` 对非 shell 返回 True，`_allowed_display_windows` 动态登记 `added_by="virtual_desktop"`，`_foreign_display_windows` 返回空、不再产生 `foreign_window_on_display` 让位；`_target_at` 不再拒绝其他进程窗口，可按 z-order 向其发送 posted 输入；桌面/任务栏空白仍返回 `UNSUPPORTED_INTERACTION`。
  4. 迁入窗口被用户/系统最小化或隐藏时，`_evaluate` 在 `_op_lock` 内通过 `move_window_to_display(..., restore_minimized=True)` 自动重新显示到 VDD（不覆盖 journal 里的原位置）；AI 通过 `minimize_window` 主动最小化的窗口在记录中标记 `ai_minimized`，不被自动恢复，直到 `restore_window`/`maximize_window`/`close_window`。
  5. 新增 `VirtualDesktop` 窗口操作动作：`minimize_window` / `maximize_window` / `restore_window` / `close_window`（`window_mover` 之外由 `VirtualDesktopManager.window_action` 通过 posted `WM_SYSCOMMAND` `SC_MINIMIZE/SC_MAXIMIZE/SC_RESTORE` 或 `WM_CLOSE` 实现；仅 `scope='interact'` 且窗口位于 VDD/会话允许集合内；`close_window` 后若窗口已销毁则从 moved_windows/journal 清理，不再阻塞释放还原；`_restore_session_windows` 将 `window_lost` 视为无需还原）。
- **代码改动**：`controller/virtual_desktop_manager.py`、`controller/window_mover.py`、`tools/virtual_desktop.py`、`preview/server.py`（`attach_vdd_window` 走即时 attach）、`controller/session.py`（`VirtualDesktop:attach` action）、`controller/shared_desktop.py`（`FULL_DISPLAY_INPUT_NOTE`/`SHARED_VDD_LIMITATIONS` 新语义）、`monitor/app.py`/`server.py` 文案；`AGENTS.md`、`README.md`、`docs/deployment.md` 同步。
- **测试**：`tests/unit/test_virtual_desktop_manager.py` 更新为即时 attach、观察 scope 不可经 attach 升级、其他进程窗口 allowed 并接收 posted 输入、其他进程窗口不让位、迁移最小化窗口 `restore_minimized=True`、自动重新显示/`ai_minimized`/窗口操作/close 清理；`tests/unit/test_virtual_desktop_tools.py` 覆盖 attach_window 即时返回与 4 个窗口操作动作路由；`tests/integration/test_vdd_full_display.py` 更新为另一进程 fixture 窗口在虚拟桌面上被允许且点击按钮生效（“Button clicked”）；真实 Edge 集成测试通过。

### 24. 监控三路线 UI 统一 + 窗口下拉跟随 + VDD 预览空白修复（2026-12-25）

- **Phase 0（VDD 预览空白修复）**：`VirtualDesktopSession` 增加只读 `share_id` property（等于 `session_id`）；`preview/server.py` 新增 `_session_share_id`/`_session_route_is_vdd` 辅助，`_shared_preview_loop` 同时收集 Route 2 与 Route 3 会话并按 route/share_id 过滤目标，修复 manager 映射键与 `s.share_id` 的 `AttributeError`，异常按 sid 限流写 `logger.warning("shared preview failed sid=...")` 而不再静默空转；viewer 订阅协议显式携带 `route="isolated"|"shared"|"vdd"` + `share_id`（兼容旧 `source="desktop"|"shared"`），隐藏桌面 broker 仅在 active 的 isolated viewer 且隐藏桌面运行/暂停时启动（VDD-only 不再触发 `ISOLATION_NOT_STARTED`）；切换订阅置 `_shared_resend` 立即补帧。
- **Phase 1（固定三路线画面下拉 + 统一命名 + 条件窗口下拉）**：`monitor/app.py` 引入 `ROUTE_ISOLATED/ROUTE_SHARED/ROUTE_VDD` 与固定 `ROUTE_LABELS = [(isolated,"隔离桌面"),(shared,"共享桌面"),(vdd,"虚拟桌面VDD")]`；`source_combo` 使用固定 `QStandardItemModel` 三项，宽度按字体度量（≥180px），非活跃项 disable + tooltip，始终显示；当前路线失效时按固定优先级 `隔离桌面 → 共享桌面 → 虚拟桌面VDD` 回退，无可用路线显示中性占位（视频占位“暂无可用画面”）；用户手动选择路线不被 AI 其他路线活动改写；状态栏按当前路线展示（隔离桌面状态、`共享桌面：共享中 N`、`虚拟桌面VDD：共享中 N`），VDD-only 不再误报“正在启动虚拟桌面…”；`窗口` label+combo 仅在隔离桌面/共享桌面显示，VDD 模式全部隐藏；旧 Route 1 “虚拟桌面”文案统一为隔离桌面（monitor/client/server 指令/工具描述/README/AGENTS/docs/deployment）。
- **Phase 2（窗口下拉内容与 AI 活动窗口跟随）**：共享桌面窗口下拉列出全部 Route 2 会话（`共享 N · 标题`，data=`share_id`），手动选择切换预览订阅；状态刷新时按 `last_action_at` 变化识别 AI 活动共享窗口并自动跟随（新共享同样更新；重复状态广播不覆盖手动选择）；隔离桌面 worker 在 `CaptureResult.meta()`/帧元数据增加 `active_hwnd`（`foreground → _last_focus_hwnd → 顶层窗口`，`preview.input` 窗口激活与 `App switch` 同步更新焦点），monitor 仅在 active_hwnd 真正变化时覆盖手动选择；`tests/unit/test_worker_active_hwnd.py` 覆盖选择顺序与元数据传递。
- **测试**：新增 `tests/unit/test_shared_preview_loop.py`（VDD 会话推帧/`VirtualDesktopManager.preview_raw` 派发、shared+vdd 路由隔离、切换共享窗口立即补帧、preview_raw 异常限流日志且不阻塞其他会话、VDD-only 不启动 isolated broker）与 `tests/unit/test_worker_active_hwnd.py`；`tests/unit/test_monitor.py` 新增固定三项顺序/禁用态、VDD-only 状态/渲染/窗口隐藏、三路线手动切换与不抢画面、失效回退、共享多窗口列表/选择/跟随 `last_action_at`、隔离窗口跟随 `active_hwnd` 且保留手动选择、共享无窗口占位、统一文案与 viewer 新协议用例。`uv run pytest -q` 全绿（179 项采集，177 passed / 2 skipped）；`uv build` 成功；`git grep` 脱敏检查无本机路径/用户名命中。
- **真实冒烟（本地证据在 `.runtime/ui-smoke/` 与 `.runtime/ui-smoke-multi/`，均不入库）**：
  - VDD-only 真实监控进程（`smoke_vdd_only.py`，独立 runtime、真实 Edge 窗口迁入 VDD）：隐藏桌面 idle 时 VDD pending 自动拉起真实监控窗口，broker `rendering=false` 且无 `ISOLATION_NOT_STARTED`；批准后监控 viewer 订阅 `route=vdd, share_id=vdd1`，`_shared_seq["vdd1"]` 持续增长、最新帧 `route=shared-vdd/capture_backend=wgc-monitor/1920×1080`，真实桌面截图为整屏 Edge 画面（非空白）、状态 `虚拟桌面VDD：共享中 1`、工具栏固定路线下拉显示 `虚拟桌面VDD` 且无“窗口”下拉；释放后 Edge 窗口恢复原 rect（误差 0）、journal 清除、VDD detach。
  - 真实多开（`smoke_multi_route.py`，offscreen 监控窗口 + 真实 PreviewServer/隐藏桌面/两个隐藏窗口/两个真实共享 fixture/临时 Edge VDD）：隔离桌面帧 `active_hwnd` 随 `App switch` 切到 A 且窗口下拉跟随，用户接管后手动选 B 生效；共享桌面下拉列出 `共享 1 · SMOKE SHARE 1` / `共享 2 · SMOKE SHARE 2`，手动选 s2 切帧，真实 shared Click 更新 `last_action_at` 后监控自动切回 s1；三条路线同时活跃时手动切换各自画面正确（VDD 画面 `1920×1080`、`route=shared-vdd`，窗口 label+combo 隐藏），AI 新共享/VDD 不抢当前路线；VDD 释放时监控从 VDD 回退到隔离桌面，Edge 原 rect 还原、journal 清除，全部会话停止后 VDD 未残留挂载。

### 25. 路线 3 操作能力与可靠性增强（WP0–WP6，2026-12-26）

来源方案：`.plan/2026-12-26-实施-00~03`（完成后已清理）；基线 `b8dd560`。决策 D1–D12 全部按方案落地。

- **WP0 夹具**：`tests/fixtures/win32_test_app.py` 保留控件 100–104/原参数不变，新增 `--events-file PATH`（JSONL 记录鼠标/键盘 `WM_KEYDOWN/UP、WM_CHAR、GetKeyState(VK_CONTROL/SHIFT/MENU)` 修饰状态和 `BN_CLICKED` command 事件）、控件 106 双击计数 `dbl=N`、控件 107 每 100ms 用 `EM_GETSEL`/`WM_GETTEXTLENGTH` 刷新 `sel=start,end len=...` 并在变化时记录 `edit_state`；子类化顶层及子控件不拦截消息。
- **WP1 收回/释放可靠性**：`VirtualDesktopManager` 新增 `_acquire_release_op_lock`（先取消 pending 计时器、等待在途 `approving` 审批线程完成后再持 `_op_lock`，避免死锁/孤儿会话）、`_release_one_locked`/`_release_sessions`：不再先 `pop/clear`，逐会话标记 `restoring` → `_restore_session_windows`（`restore_window_records`/`_close_wgc`/journal 读写异常均转结构化失败，不影响其他会话）→ 成功移出 `_sessions` 并 `state="released"`，失败保留 `state="restore_failed"`、`state_reason`、`vdd_restore_status="failed:<reason>"` 与 `phase="restore_failed"` journal 供重试；`_mark_approval_released_locked` 更新 `approval.session` + `released_at` + `release_reason`（保留历史审计）；`revoke(None)`/`release_session(None)` 幂等返回 `nothing_to_release`/`partial`/`revoked`/`released`/`restore_failed` + `restores/failed_sessions`，`release_all()` 返回报告不吞异常并在 `session.stop()`/`on_monitor_exited()` 记录 `last_release`；`errors.VDD_RESTORE_FAILED` 用于工具层 `release`（`ok=False` 抛错带 `details`）与 HTTP `revoke_vdd`（409 + `details`）；`preview/server.py::_ensure_monitor` 解耦“VDD detach”与“监控进程存活”：`restore_failed` 会话保留监控窗口但不算需要显示拓扑，无 pending/approving/active 会话时调用 `session.sync_virtual_desktop_display(False)` 立即 detach 而监控/隔离桌面/路线 2 继续运行（下次 request 自动 attach）；监控 `_on_action_result` 成功清空 VDD 错误条。测试：`test_virtual_desktop_manager.py` 新增 7 项（失败保留重试、异常不丢其他会话、`release_all`/`stop` 保留并重启 reconcile、approval released、pending 取消、幂等、approving 期间 revoke 串行无死锁）；`test_vdd_release_http.py` 验证 409 `details` 与重试；`test_lifecycle_wiring.py` 验证无 VDD 工作 detach 但监控保留/新 pending 重新 attach/`restore_failed` 保留监控。
- **WP2 VDD 直接开窗**：新增 `controller/vdd_launcher.py`（`resolve_launch_target` 解析 executable/name/folder_path 与参数校验；`launch_on_virtual_desktop` 隐藏创建进程 `STARTF_USESHOWWINDOW+SW_HIDE`、`CREATE_NEW_PROCESS_GROUP|CREATE_UNICODE_ENVIRONMENT`、仅失败清理用的非 kill-on-close Job、轮询新顶层窗口（排除 shell/IME/工具窗）、发现应用自行显示则如实 `flash_observed=true` 并立即隐藏、`place_new_window_on_display` 隐藏放置到 VDD、`SW_SHOWNOACTIVATE` 无激活显示并校验在 VDD；超时 `TIMEOUT` 终止 Job、提前退出 `APPLICATION_LAUNCH_FAILED`、放置失败 `VDD_UNAVAILABLE` 并回收新窗/进程；Explorer 复用 shell 时绝不建 Job/杀进程；返回 `windows/launched_pids/flash_observed/stages/limitations/note`）。`controller/window_mover.py` 新增不保存原 placement 的 `place_new_window_on_display`；`runtime/desktop_api.py` 新增 `SW_SHOWNOACTIVATE`/`CREATE_NEW_PROCESS_GROUP`/`WS_EX_TRANSPARENT`/`WS_EX_TOOLWINDOW`/`WM_PASTE`、`create_job_object(kill_on_close=True)`、`show_window_no_activate`、`send_message_string`、`get_edit_selection`、`map_virtual_key`。`VirtualDesktopSession` 新增 `launched_windows/launched_pids/launched_jobs/focus_hwnd/pressed_keys/clipboard_text` 并在 `public()` 暴露；`VirtualDesktopManager.launch()` 校验活动交互会话（observe → `SHARE_READ_ONLY`，`restore_failed` → `WINDOW_NOT_SHARED`）、登记 `allowed_windows[added_by="launched",launched=True]` 与 `launched_windows/pids`、不写 journal `moved_windows`、`_after_action`/审计事件 `vdd_launch`；释放只摘除登记并向结果附 `released_launched/closed_launched=[]/note`，绝不发 `WM_CLOSE`/`terminate_job`；`_ensure_migrated_windows_visible` 支持重新显示被系统最小化/隐藏的 launched 窗口；`window_action(close_window)` 显式关闭后清 launched 登记；工具 `VirtualDesktop(action="launch", executable|name|folder_path, args, cwd, wait_timeout, session_id)`。测试：新增 `test_vdd_launcher.py` 8 项（解析/校验、隐藏→放置→无激活显示顺序/Job/关闭句柄、多顶层窗口、flash 如实标注、超时/提前退出/放置失败回滚、Explorer 不杀进程）；`test_virtual_desktop_manager.py` 新增 2 项（observe 拒绝、登记与 journal 过滤、release 不发 WM_CLOSE 仅还原迁入窗口、close_window 清理、restore_failed 拒绝）；`test_virtual_desktop_tools.py` 覆盖 launch 路由。
- **WP3 鼠标引擎 / 双击修正**：新增 `controller/vdd_input.py`（`BUTTON_SPECS`、`click_messages` 修正 `clicks==2` 为标准 `DOWN→UP→DBLCLK→UP`，无重复 down/up；`clicks>2` 追加 `DBLCLK→UP`；`interpolate_points/drag_steps/drag_duration_ms`；限制说明常量）。`VirtualDesktopManager.click(hold_ms=..., double_click_interval_ms=60)`：移动/单击/长按（每 ≤100ms 发带 MK_* 的 keep-alive move，指针在按下至抬起期间 `down=true`）/双击三键；`mouse_move`、`hold`；`drag(from_xy, to_xy, button, steps, duration_ms, hold_ms, step_delay_ms)`：端点及全部插值点在按下前校验在 VDD rect 内且同一顶层允许窗口（跨顶层/空白/越界/任务栏拒绝且不发消息），按下后逐点重新校验并 `screen_to_client` 发 `WM_MOUSEMOVE(MK_*)`，每步 `_update_pointer`，中途失效先向最后目标发 `WM_*BUTTONUP` 再抛 `UNSUPPORTED_INTERACTION`；Explorer `CabinetWClass` + `DirectUIHWND/SysListView32/SHELLDLL_DefView` 附 `explorer_ole_file_drag_may_be_ignored` 限制；`_target_at` 下钻沿用 `_child_at_point` 已跳过 `WS_EX_TRANSPARENT`；命中 `Microsoft.UI.Content.PopupWindowSiteBridge` 结果附 `win11_desktop_popup_posted_mouse_unsupported` 限制与 `Shift+F10` 替代说明，不伪装成功。工具 `Click(..., hold_ms)`（仅 VDD；非 VDD 显式报错）、`Move(target="vdd", drag=False)` hover 保持旧行为、`Move(..., drag=True, from_loc, button="left"|"middle"|"right", steps, hold_ms, duration_ms)`（from_loc 缺省用当前逻辑指针；非 VDD 的 button/steps 等显式报错）。测试：新增 `test_vdd_mouse.py` 11 项（三键双击序列严格、hold 时序/指针、三键拖动坐标 wParam 与指针每步、默认步数时长、跨窗/越界/空白按下前拒绝、中途失效 button-up 收尾、透明子窗跳过、Win11 popup 限制、mouse_move/hold）；`test_virtual_desktop_tools.py` 覆盖新参数路由。
- **WP4 文本/键盘/剪贴板引擎**：`type_text(..., mode="insert"|"char", interval_ms=0)` 默认 insert 对标准 EDIT/RichEdit 使用 `EM_SETSEL`/`EM_REPLACESEL`（`SendMessageTimeoutW` 宽字符指针，换行归一化为 `\r`）并 `EM_GETSEL`/`WM_GETTEXT` 回读比对（不符抛 `INPUT_NOT_VERIFIED`，不再调用 `WM_SETTEXT`），`clear`/`caret_position=start/end/idle`/`press_enter` 均支持，Unicode 代理对按 UTF-16 长度校验；非编辑控件与 `mode="char"` 逐 UTF-16 `WM_CHAR`、`interval_ms` 间隔、`verified="unverifiable"` 且 `clear=True`/非编辑 `caret_position` 抛 `UNSUPPORTED_INTERACTION`。`key(shortcut, action, repeat, hold_ms, x/y/window_id)`：`KEY_SPECS` 覆盖字母/数字/F1–F24/导航/修饰键/编辑键/小键盘/符号别名；`parse_shortcut` 校验单主键并按 `ctrl→alt→shift→win` 排序修饰键；`key_lparam` 用 `MapVirtualKeyW` scan code + extended bit24 + keyup `0xC0000000`；press/down/up 消息顺序、`repeat`（N 次 keydown，repeat count 递增）、`hold_ms`（约 40ms 自动重复，与 repeat>1 互斥）、`pressed_keys` 跨调用追踪、目标路由 `loc/label → window_id → focus_hwnd → 顶层允许窗口`、`observe` 拒绝；工具 `Shortcut(target="vdd", action, repeat, hold_ms, loc, label, window_id)`，Route 1 无 target 旧路径不变，shared 键盘明确不支持。剪贴板：`VirtualDesktopSession.clipboard_text` 会话私有；`clipboard_get/set/paste` 默认路径不导入也不调用任何 Win32 剪贴板 API（`paste` 走同一文本插入引擎 + readback，空剪贴板 no-op，附 “never touches the system clipboard” note）；新增 `controller/system_clipboard.py` 仅用于显式 opt-in：`Clipboard(target="vdd", mode="paste", use_system_clipboard=True)` 保存 CF_UNICODETEXT 文本（记录 `non_text_formats` 限制）、写入 VDD 私有文本、对 EDIT 发 `WM_PASTE` readback / 非编辑发 posted Ctrl+V、finally 无条件恢复原文本，返回 `clipboard_mode="system_temporary"`、`restored`、`warning`、`limitations`，恢复失败 `ok=false` + 告警，粘贴异常同样恢复。工具 `Clipboard(mode="get"|"set"|"paste", text, target, loc, label, clear, caret_position, use_system_clipboard)`：非 vdd 的 `use_system_clipboard=True`/`mode="paste"` 显式报参数错，shared 不支持。测试：新增 `test_vdd_text_keyboard.py` 13 项（insert 无 WM_SETTEXT/readback/caret/选区/Unicode/换行归一化、回读不符失败、press_enter scan lParam、非编辑 WM_CHAR 流与限制、组合键顺序/lParam/extended、非法参数、down/up/repeat/hold、focus 路由/窗口销毁、observe 拒绝、默认私有剪贴板零系统剪贴板调用+会话隔离+空粘贴、opt-in 成功/恢复失败/粘贴异常仍恢复/非编辑 Ctrl+V）；`test_virtual_desktop_tools.py` 覆盖 Type/Shortcut/Clipboard 新参数路由。**PoC 结论（WM_CHAR 补发）**：标准 `Shortcut` 只发 `WM_KEYDOWN/WM_KEYUP`，依赖目标消息循环 `TranslateMessage` 生成 `WM_CHAR`；未额外补发（避免双字符），项目不声称对忽略 posted 消息的自绘/游戏控件生效，标准 EDIT/RichEdit 的文本输入走 `EM_REPLACESEL` + readback 路径。
- **WP5 CLI shutdown**：新增 `cli_control.py`（`ControlError`/`read_control_target` 仅接受 HTTP loopback + token、`http_post_control`/`http_get_status` 绕过代理并禁止重定向、错误脱敏不含 token、`wait_until_stopped` 轮询终态含 `vdd.attached`（仅 `monitor` 生命周期要求 false）、`monitor.running`、pending/approval/sessions）；`__main__.py` 新增 `shutdown`（`--timeout`/`--no-wait`/`--json`，幂等 `already_stopped`，退出码 0/1/2/3，输出 token 脱敏）。`preview/server.py`：`stop` action 经 `_share_action`（idle/stopped 也 notify_state），`X-IsolCUA-Source: cli` 记录 `IsolCUA:cli_shutdown` action + `controller.log`（无 token），`/api/status` 顶层暴露 `monitor.running/pid`，错误响应附 `details`。测试：新增 `tests/unit/test_cli_shutdown.py` 27 项（help、缺失/坏格式/非 loopback/https/缺 token、真实 PreviewServer `preview-url.txt` 闭环、401/403/409/500 与脱敏、禁止重定向、代理绕过、真实端到端 shutdown--json/幂等/文本输出/idle notify、audit + 日志无 token、`--no-wait`、超时退出码 3 + 状态摘要、always 生命周期跳过 attached、monitor 生命周期条件、monitor.running/pid）。
- **WP6 验证/文档（含解锁后的真实 VDD 冒烟，2026-12-26 15:50–15:58）**：
  - **自动化**：桌面解锁后 `uv run pytest -q` 全绿（253 tests collected，2 skipped 为既有无 VDD/Edge 环境跳过项，251 passed，包含先前因锁屏 `LockScreenBackstopFrame` 置顶而失败的真实共享窗口遮挡用例）；`uv run isolcua-mcp doctor --probe` 成功；`uv build` 成功（sdist + wheel）；脱敏 `git grep` 无本机路径/用户名/token 命中。
  - **真实 VDD 冒烟（全部限时单会话、短时挂载、WGC 不跑监控预览循环（monitor=False + 手动 attach），结束后自动清理/强制 detach，期间未复现卡死；证据在 `.runtime/smoke-*/result.json`，均不入库）**：
    1. **WP1 Edge 迁入/收回**（`smoke_vdd_edge_revoke.py` → `.runtime/smoke-vdd-edge/result.json`）：真实 Edge 窗口原在 `DISPLAY1`（rect 15,15,1590,1514）→ `attach_window` 到 `DISPLAY5`（rect 2732,0,3782,688，journal 存在且 moved_windows 含该 hwnd）→ `revoke()` 返回 `ok=true/status=revoked/failed_sessions=[]` → 窗口精确回到 `DISPLAY1` 原 rect（误差 0）、窗口仍存活、journal 清除、`sessions=[]`、`approval.session.state="released"`、`release_reason="revoked"`。
    2. **WP2/WP3/WP4 真实 VDD 开窗+输入**（`smoke_vdd_input.py` → `.runtime/smoke-vdd-input/result.json`，截图 `notepad.png`）：`launch` fixture 与真实 Notepad（Win11 Store 版 `Notepad`/`RichEditD2DPT`）均在 `DISPLAY5` 成功显示且 `flash_observed=false`、启动前后物理屏可见顶层窗口集合无新增；fixture 真实事件日志验证双击消息 `LBUTTONDOWN=1, LBUTTONDBLCLK=1`、标签 `Button clicked`/`dbl=1`；通用拖动在 fixture 中记录 `down=1, move_with_MK=6, up=1` 且逻辑指针逐点更新；键盘真实事件记录 `ctrl(17)/shift(16)/s(83)` 的 `WM_KEYDOWN/WM_KEYUP` 与 scan code（29/42/31），`down/up` 跨调用 `pressed_keys` 正确；Notepad 三行严格通过：`Type(mode='insert')` `你好，我是isolcua`（`em_replacesel/readback`，caret `[12,12]`）→ posted Enter → `Type(mode='insert')` `这里是直接键入测试`（readback，caret `[22,22]`）→ posted Enter → `Type(mode='char')` `abcd`（`post_wm_char/readback`，caret `[27,27]`），回读严格为 `你好，我是isolcua\r\n这里是直接键入测试\r\nabcd`；VDD 私有剪贴板多行/中文/emoji 粘贴 readback 正确且 `system_clipboard_untouched=true`；**opt-in 系统剪贴板真实冒烟因当前用户剪贴板含多种非文本格式（formats 49161/2/49334/…）被脚本安全跳过，未覆盖用户非文本格式；成功/恢复失败/异常恢复由 `test_vdd_text_keyboard.py` mock 覆盖**；release 后 launched 窗口/进程未被关闭，detach 后窗口存活并由 Windows 移至 `DISPLAY1`，journal 清除。
    3. **WP2 Explorer 目录开窗**（`smoke_vdd_explorer.py` → `.runtime/smoke-vdd-explorer/result.json`）：`folder_path` 启动 `explorer.exe`（owned_process=false）→ 仅在 `DISPLAY5` 新增 1 个 `CabinetWClass` 窗口，`flash_observed=false`、物理屏无新增可见窗口；revoke 返回 `released_launched=1/closed_launched=[]`，detach 后该窗口仍存活并落到 `DISPLAY1`，journal 清除；脚本只 `WM_CLOSE` 自己创建的窗口，未杀 `explorer.exe`。
    4. **WP5 真实 serve + VDD 会话 + CLI shutdown**（`smoke_serve_vdd_shutdown.py` → `.runtime/smoke-serve-vdd/result.json`，经 FastMCP stdio 客户端驱动真实 `isolcua-mcp serve`，`WMIS_MONITOR=on, WMIS_VDD_LIFECYCLE=monitor, WMIS_PREVIEW_FPS=1`）：`IsolationControl(start)` 后 `VirtualDesktop(request)` 自动批准 `vdd1`，真实物理 fixture 窗口 `attach_window` 到 `DISPLAY5`（journal 存在）；`isolcua-mcp shutdown --json` 退出码 0、`state=stopped/vdd_sessions=0/pending_requests=0/vdd_attached=false/monitor_running=false/mcp_service="running (not terminated)"`；monitor pid/worker pid 均退出、fixture 窗口回到 `DISPLAY1` 原 rect、journal 清除；随后 MCP 工具仍可调用（`IsolationStatus` 返回 stopped、`VirtualDesktop status` sessions=[]）并可 `IsolationControl(start)` 重新拉起，再次 CLI shutdown 成功。另 `.runtime/smoke_shutdown.py`（无预览/独立 serve）验证 `--no-preview` 退出码 2 `CONTROL_UNAVAILABLE` 与幂等 `already_stopped=true`。
  - **真实冒烟发现并修复的缺陷**（已补单测并纳入本次提交）：
    - `vdd_launcher` 曾把 Win11 Notepad 的 `GDI+ Hook Window Class` 1×1 辅助窗口当作主窗口；已排除已知框架辅助类并过滤 ≤1×1 窗口。
    - Win11 内置 `C:\Windows\System32\notepad.exe` 是指向 Store 版 Notepad 的激活存根，可能以 exit code 0 退出并由 broker 拉起新 PID 的隐藏窗口；`vdd_launcher` 现在在根进程 0 退出后按目标 exe 同名校验接管新顶层窗口（仅新窗口、绝不杀已有进程），并加宽/显式 `SetWindowPos` 无激活移动重试，真实 Notepad 连续启动成功且无主屏残留。
    - RichEditD2DPT 的 `EM_GETSEL` 内部位置把段落换行计为 1 个单元而 `WM_GETTEXT` 返回 `\r\n` 2 个单元，导致换行后第二次 `Type` 回读误判；`_expected_after_insert_variants` 同时接受标准 EDIT 与 RichEdit 两种位置映射，真实 Notepad 三行通过且新增单测。
  - **键盘真实限制记录**（`smoke_vdd_keyboard_edit.py` → `.runtime/smoke-vdd-keyboard/result.json`）：普通字符、左右方向键、Backspace、Enter 在 fixture EDIT 与 Notepad RichEditD2DPT 中真实生效（如 `abcd` 左移插入 `X` 得 `abcXd`、Backspace 后 `abcd`；Notepad `abc` 得 `abXc`→`abc`）；但 fixture 真实 `GetKeyState(VK_CONTROL/SHIFT/MENU)` 在处理 posted 消息时全为 `false`，真实 Notepad/EDIT 中 posted `Ctrl+A` 被当作普通字符 `a` 插入（`abcad`/`abac`）而非全选；因此 Ctrl/Shift/Alt 组合快捷键不保证，已在工具结果 `limitations/note`、README、AGENTS、deployment 与本文件如实记录（浏览器 Ctrl+L/T/W 同理未验证/不保证，游戏/DirectInput/Raw Input 不支持且绝不物理兜底）。
  - README/AGENTS/`docs/deployment.md` 与本文件已同步新命令、权限语义、输入能力矩阵与限制、真实冒烟结果与故障排查；`.plan/` 对应交接/实施计划文件已清理（保留未解决的 `2026-12-26-VDD部署后系统卡死问题记录.md` 作为风险记录）。

### 26. 验收问题修复：stopped 下 VDD request 取消与长按一键三连（2026-12-26）

- **问题 1（`state=stopped` 直接 `VirtualDesktop(request)` 被静默取消）**：根因是 `monitor/app.py::_on_state` 在隐藏桌面 `stopped/failed` 时无条件 250ms 后 `_finish_quit()`，而 `PreviewServer._ensure_monitor` 为新 pending VDD 请求启动监控后，监控收到首帧 stopped 状态即退出，看门狗 `_monitor_watch_loop` 判定异常退出并调用 `session.on_monitor_exited() -> release_all()`，以 `pending_cancelled=true` 取消审批并 detach。修复：监控窗口仅在 `stopped/failed` 且无任何 Route 2/3 工作时自动退出（新增 `_has_shared_work()`：share/VDD pending、approving 审批、active 会话；`_has_live_work()` 复用）；`_on_state` 对 pending/approving/session 场景保持监控存活，工作结束后再正常退出。测试：`test_monitor.py` 新增 stopped 下 VDD pending/approving/active 与 shared pending 均不退出、清理后退出，以及 `PreviewServer._ensure_monitor` 在 stopped+VDD pending 时启动监控并 attach 且不触发 `on_monitor_exited` 的回归用例。
- **问题 2（长按点赞未触发 B 站一键三连）**：真实 Edge/B 站公开视频页 CDP 事件记录根因：旧 `Click(hold_ms)`/`drag(hold_ms)` 在按下前先发零按键 `WM_MOUSEMOVE`（hover 悬停），Chromium 对未捕获的 `ET_MOUSE_MOVED` 调用 `TrackMouseEvent(TME_LEAVE)`；由于 posted 输入不移动物理指针、物理指针不在 VDD 上，Windows 立即投递 `WM_MOUSELEAVE`（实测 mousedown 后 2–3ms），页面收到 `mouseleave` 清除长按计时器（B 站 `.video-like` 绑定的 mousedown/mouseup/mouseleave 指令），松开时只剩普通 click。修复：`hold_ms > 0` 的 `VirtualDesktopManager.click` 与 `drag` 改为先 post 按键按下（`WM_*BUTTONDOWN` + MK_*），不先发零按键悬停 move；长按 keep-alive move 保持带 MK_*（无需等待页面重入）；`hold_ms=0` 的单击/拖动序列不变。测试：`test_vdd_mouse.py` 更新长按消息序列断言（首条为 down、无 wParam=0 的 move）并新增 hold 拖动先按下用例。
- **真实冒烟（本地 `.runtime/smoke-fix/result.json`，不入库）**：独立 runtime + 真实 VDD + 真实监控进程。① `state=stopped` 下 `prepare_virtual_desktop + request_virtual_desktop(scope=interact)`：监控保持存活，1.5s 倒计时后 `auto_countdown` 批准生成 `vdd1`，`last_release.pending_cancelled=false`。② 临时 Edge 迁入 VDD 最大化打开 B 站公开视频页，`VirtualDesktopManager.click(hold_ms=2500)` 按住期间（未抬起）未登录登录弹窗即出现（`mousedown=true, mouseup=false, modal_during_hold=true`），证明页面长按计时器不再被 `WM_MOUSELEAVE` 取消；修复前同一页面的旧序列在按下后即 mouseleave、仅松开后出现登录弹窗。释放后会话清空、journal 清除、VDD detach、监控退出。
- **文档**：`AGENTS.md`、`README.md`、`docs/implementation-plan.md` 与交接计划同步。

### 27. 验收修复：idle 下收回 VDD 权限误杀监控进程（2026-12-26）

- **现象**：VDD-only 流程（隐藏桌面从未 `start`，状态为 `idle`）中，用户在监控窗口点击「收回虚拟桌面」后，监控窗口/托盘进程消失，像是整个监控服务不见了。
- **根因**：`preview/server.py::_ensure_monitor` 把 `idle` 与 `stopped/failed/stopping` 同分支处理；无 share/VDD 活动时对 `_vdd_monitor_running` 调用 `_set_monitor_lifecycle(False)`（触发 `session.on_monitor_exited()`）并 `_terminate_monitor()` 强制结束监控进程。VDD-only 会话从未启动隐藏桌面，收回最后一条 VDD 会话后状态回到 `idle`，于是监控被误杀。
- **修复**：`_ensure_monitor` 对 `state == "idle" and not has_shared_activity` 改为只调用 `_sync_vdd_display_lifecycle(False)` 立即 detach 虚拟屏，**保留监控进程/托盘窗口**；下次 VDD request 复用同一监控并重新 attach。显式 `stopped`（`IsolationControl stop`/CLI shutdown/托盘退出 stop）仍终止监控；`monitor` 进程只在 `stopped/failed` 且无 shared/VDD 工作时自动退出。
- **测试**：`tests/unit/test_monitor.py` 新增 `test_preview_server_keeps_monitor_alive_after_vdd_revoke_in_idle_state`（idle 下 revoke 不终止监控且 detach；再次 request 复用同一监控重新 attach；显式 stop 仍终止/触发 `on_monitor_exited`）；既有 stopped/shutdown 用例保持通过。
- **真实冒烟**（`.runtime/smoke-revoke-monitor/result.json`，不入库）：真实 VDD + 真实监控进程，`state=idle` 下 request 经倒计时 auto_countdown 批准；通过 HTTP `/api/control revoke_vdd source=user_click` 模拟监控按钮收回后 `vdd_attached=false`、`sessions=0`、`state=idle`，monitor pid 9620 仍存活且 `_vdd_monitor_running=true`。

### 28. 可选用户级 OpenCode 全局部署（服务本体保留项目内，2026-12-26）

- 核心验收通过后调整部署约定：服务本体与 `.venv` 仍留在项目目录，允许用户级 OpenCode 全局配置（`~/.config/opencode/opencode.json`）通过绝对路径调用 `<repo>\.venv\Scripts\isolcua-mcp.exe serve`，并固定绝对 `cwd` 与 `WMIS_RUNTIME_DIR=<repo>\.runtime`；不做 `uv tool` 全局安装、不写系统 PATH/计划任务。
- 本机全局配置已追加 `isolcua` 条目（保留现有 argus/windows-mcp/rea 与原 `mcp.timeout`；备份 `opencode.json.bak-isolcua-*`）；项目级 `opencode.json` 保留为公开仓库开发/示例配置，同名条目优先于全局配置。
- 文档：`AGENTS.md` 放宽全局部署限制并保留脱敏要求；`README.md` 与 `docs/deployment.md`（新增 §4.2）使用 `<repo>` / `%USERPROFILE%` 占位符说明全局配置、优先级与回滚。
- 验证：全局 `opencode.json` JSON 校验通过，四台服务器齐全；在非项目 cwd 直接以全局 `WMIS_RUNTIME_DIR` 运行 `.venv\Scripts\isolcua-mcp.exe doctor` 确认解析到项目源码、Python 3.14.10 与项目 `.runtime`；`opencode debug config` 在项目与用户目录均加载全局条目；`opencode mcp list` 显示 `isolcua connected`（argus/rea/windows-mcp 不受影响）。

### 29. VDD 设备生命周期门控（受限 helper）与窗口交接增强（2026-12-26）

- **缺陷与根因**：① IsolCUA 退出/清理链路可能在 `VirtualDesktop:release` 后中断（`detach()` 未完成；monitor 兜底只在正常退出执行，服务端 `TerminateProcess` 不走 finally），靠启动 `reconcile_startup()` 兜底；② 更根本的是 MttVDD 驱动只要 PnP 设备启用就始终枚举 ≥1 个虚拟显示器（源码强制 count≥1、管道无 unplug 命令），`SetDisplayConfig` detach 后用户 `Win+P → 扩展` 或重启会把虚拟屏重新拉回活动拓扑；③ `session.on_monitor_exited()` 未检查 `release_all()` 结果，restore_failed 时仍会 detach；④ `preview/server._ensure_monitor` 把 restore_failed 会话排除在“需要 VDD”之外；⑤ 单窗返还 `detach_window` 只支持 `moved_windows`，但同 PID 多窗口时返还的窗口会被 `_adopt_new_pid_windows` 重新迁回或被 `_untracked_pid_windows_outside_display` 判成 `app_window_opened` 导致 yield；launched/本就在 VDD 的窗口被静默只清登记；批量申请/批量返还/监控单窗返还 UI 缺失。
- **方案 A（IsolCUA 全生命周期接管 VDD PnP 设备）**：
  - 新增 `controller/vdd_device.py`：`VddDeviceGate`（`status/is_enabled/is_disabled/ensure_enabled/ensure_disabled`；短 TTL 状态缓存、轮询就绪/回滚、`last_action/last_error` 审计）；`PnpHelperBackend`（`pywin32` 命名管道客户端，15s 上限、`ERROR_PIPE_BUSY`/实例间隙重试、`protocol_error`/`helper_timeout`/`helper_unavailable` 分类、未安装脚本时热路径快速失败）；`PowerShellBackend`（只读诊断：Add-Type + CfgMgr32 `CM_Get_DevNode_Status` + 注册表 Enum 查询，约 0.6s，不调用 `Get-PnpDevice` 慢路径，不用于开关设备）；`NullBackend`。
  - `controller/display_lifecycle.py`：构造器可注入 `device_gate`；`attach()` 前 `ensure_enabled`，失败返回 `VDD_UNAVAILABLE` 细节且不操作拓扑；等待设备/显示目标枚举就绪（最多 2.5s）、处理“启用设备后 Windows 自动激活 VDD”（校验 probe safe + 物理屏布局未变，否则回滚拓扑+设备）与 LUID/target 变化（动态重建并写回）；attach 失败回滚时若本次启用过设备则 best-effort 禁用；`detach()` 按 **拓扑 detach 校验通过（含 already_detached）→ 禁用设备** 执行，detach 失败/校验失败绝不禁用；`reconcile_startup()` 对 attached 走 detach+disable、仅设备启用则 disable、journal 有未还原失败条目时拒绝 detach/disable 并返回 `journal_restore_failed`；`detach()` 自身也拒绝在 journal 存在 restore_failed 时 detach（保护 monitor 本地兜底路径）；`attach_probe_restore()` 恢复探测前设备启用状态；`status()` 增加 `device_gate` 字段（保留 `device` 为显示器设备名向后兼容）；`lifecycle_mode=always`/非托管不操作设备。
  - `controller/session.py` / `preview/server.py`：`_vdd_has_work()` 保护有 pending/approval/活动或 restore_failed 会话时不 detach/disable；`on_monitor_exited()` 检查 `release_all().ok`，restore_failed 返回 `restore_failed=true` 不 detach 且 preview 保持 `_vdd_monitor_running=true`；`_ensure_monitor` 将 restore_failed 计入 `vdd_needs_display`；`stop()` 在释放成功后 detach+disable、失败保留；`cleanup_prepared_virtual_desktop()` 在有监控运行时也清理（仍保护其他 VDD 工作）；`prepare_virtual_desktop` 失败 details 带 `device_gate` + 安装 hint；启动 reconcile 结果记 warning；`monitor/__main__._detach_vdd_on_exit` 兜底走 `detach()`（含 helper 禁用与 journal guard）。
  - 配置/CLI/工具：`config.py` 新增 `WMIS_VDD_DEVICE_GATE`（auto/helper/topology/off，默认 auto）、`WMIS_VDD_DEVICE_ENABLE_TIMEOUT=10`、`WMIS_VDD_DEVICE_REQUIRE_CHILD=true`；`tools/virtual_desktop.py` 的状态/list 透出 `device_gate`，request 失败补 helper 安装 hint；`__main__.py doctor` 输出 `vdd.device_gate` 并使用只读后端；`cli_control.py` 的 `status_summary` 增加 `vdd_device`，`is_terminal_status` 在 helper 门控生效时要求 `disabled=true`（topology/off/fallback 跳过），`shutdown` JSON payload 增加 `device`、文本在 helper 生效时追加 `vdd_device=disabled`。
  - **受限 helper（Windows PowerShell 5.1 单文件脚本 + 计划任务，用户一次性管理员安装）**：新增 `scripts/vdd-helper.ps1`、`scripts/install-vdd-device-helper.ps1`、`scripts/uninstall-vdd-device-helper.ps1`。安装到 `C:\Program Files\IsolCUA\vdd-helper\`，ACL 禁继承（Administrators/SYSTEM FullControl、Users Read+Execute），写入仅管理员可写白名单 `allowed-devices.json`（唯一 `ROOT\DISPLAY\*` Virtual Display Driver 实例），注册计划任务 `IsolCUA VDD Device Helper`（当前用户、交互登录、Highest、AtLogOn、失败重启，仅执行受保护目录脚本）；命名管道 `\\.\pipe\wmis-vdd-device-helper` DACL 仅当前用户 ReadWrite + SYSTEM/Administrators FullControl，`GetNamedPipeClientProcessId`+进程令牌 SID 校验同用户，拒绝远程；协议单行 JSON 白名单命令 `ping/status/enable/disable`；身份校验（`ROOT\DISPLAY\`、Display 类 GUID、设备描述 `Virtual Display Driver`、`Root\MttVDD` 硬件 ID）后使用 CfgMgr32 `CM_Enable_DevNode/CM_Disable_DevNode` + `CM_Get_DevNode_Status` 快速状态轮询（避免 `Get-PnpDevice`/CIM 每次数秒的延迟），日志写受保护 `logs/helper.log` 滚动；安装脚本自检任务/管道 ping/status/ACL；卸载脚本 `-Status` 只读检查，默认先恢复设备 Enabled 再停任务/杀 helper/删任务与目录（`-KeepDisabled` 可跳过）。
  - **提权口径变更**：MCP 服务/监控/`.venv` 仍普通用户运行，运行时不自我提权、不弹 UAC、不执行用户可写目录中的提权代码；仅一次性管理员手动安装的受限 helper 具备开关白名单 VDD PnP 实例的最小权限。`AGENTS.md`、`README.md`、`docs/deployment.md` 同步。
- **轻量窗口交接增强**：
  - `VirtualDesktopSession` 新增 `user_returned_hwnds`，`public()` 暴露 `returned_windows`/`returned_window_ids`，`moved_windows` 补充 `window_id/title`；`_adopt_new_pid_windows` 与 `_untracked_pid_windows_outside_display` 跳过已返还窗口（同 PID 多窗不再被自动迁回/误 yield）；`_attach_window_to_session` 显式重新迁入成功时清除返还标记与 `adopt_failed`。
  - `detach_window(window_id | window_ids, session_id, source="ai")`：只允许 `moved_windows` 中的窗口；AI `launch` 窗口或本就在 VDD 的窗口返回 `UNSUPPORTED_INTERACTION`（`reason=launched_window|not_migrated`，hint 用 `close_window` 或整收回）；返还成功移除 `allowed_windows/root_windows/journal`（含同 PID allowed_pids 判断）、加入 `returned_hwnds`、会话保持 `active`，记录 `VirtualDesktop:detach_window source=... ok=True` 日志与 `vdd_detach_window` 事件/action 审计；批量返回逐窗结果（个别失败继续其他窗口）。
  - `request_virtual_desktop(window_ids=[...])`：与 `window_id` 互斥（`normalize_window_ids` 也接受 JSON 列表字符串，去重、空列表/非字符串报 ValueError）；全部候选先校验再建 pending（任一非法整体失败无副作用）；pending 保留首窗旧字段并新增 `windows`（`window_id/hwnd/pid/exe/title/class_name`）、`window_count`、`will_move_window`；批准后逐窗迁入，个别失败不回滚已成功窗口（新会话仍建立空/部分 VDD 会话并返回逐窗结果，旧单窗失败语义保持）；已有会话时带 `window_ids` 立即批量迁入。
  - `attach_window(window_id | window_ids)`：单窗旧返回形状不变；批量返回 `windows:[{window_id,hwnd,ok,status,error,code,duration_ms?,stages?}]` 与 `status/ok/attached/attached_count/already_allowed_count/failed_count/session_id/session`，已允许窗口幂等 `already_allowed`。
  - 工具 `VirtualDesktop` 新增 `window_ids: list[str] | str | None` 参数并路由到 request/attach_window/detach_window（单窗路径保持旧 kwargs 兼容）；HTTP 控制 `request_vdd`/`attach_vdd_window`/`detach_vdd_window` 通过 `_window_selection_kwargs` 支持 `window_ids`，`detach_vdd_window` 传递 `source=user_click|user_api`。
  - 监控窗口（`monitor/app.py`）：多窗口 pending 审批的 status/tooltip 展示窗口数、标题摘要与逐窗列表（超长截断）；VDD 会话激活时工具栏显示「返还窗口」下拉（仅 `moved_windows`，不含 `launched_windows`）、「返还所选窗口」按钮（无候选置灰），点击发送 `detach_vdd_window {window_ids:[wid], source:"user_click", timeout:30}`，请求中禁用并显示“正在返还…”，失败写入常驻 `_vdd_error` 错误条并可重试，成功按服务器状态重建下拉；「收回虚拟桌面」保持整收回全部。
- **测试**：新增 `tests/unit/test_vdd_device_gate.py`（配置/状态解析/缓存/管道协议/只读后端/auto fallback/helper 强制/NotFound/幂等/等待子显示器/超时/禁用失败/审计）、`tests/unit/test_vdd_lifecycle_device.py`（attach 前启用、失败回滚设备、LUID/target 变化动态重建、detach 顺序与失败不禁用、already_detached 仍禁用、禁用失败、自动激活兼容与物理布局校验、reconcile 三现场与 journal 失败拒 detach、probe 还原设备态、always/非托管不碰设备、fallback、session/preview restore_failed 保护与清理）、`tests/unit/test_vdd_cli_device.py`（status_summary/终端判定/等待设备禁用/shutdown device payload/doctor device_gate+probe）；扩展 `test_virtual_desktop_manager.py`（同 PID 多窗返还不重采纳不 yield、launched/native 拒绝、批量 request/attach/detach、逐窗失败、输入校验、全部候选先校验）、`test_virtual_desktop_tools.py`（window_ids 路由含 JSON 字符串）、`test_vdd_release_http.py`（HTTP window_ids/source 透传）、`test_monitor.py`（多窗口审批摘要、返还所选窗口点击/失败错误条/成功刷新/无候选置灰/隐藏）；更新 `test_lifecycle_wiring.py` restore_failed 保持挂载期望与 `test_vdd_device_gate.py` 只读脚本断言。单测全绿；helper 非提权冒烟：`scripts/vdd-helper.ps1` 用临时管道/白名单启动，Python `PnpHelperBackend` 验证 `ping`/`status`（返回真实 `ROOT\DISPLAY\0000`、`identity_ok=true`、`disabled=false`、`child_monitor_present=true`）及非法 JSON/未知命令/错误版本/缺字段均被拒绝；PowerShell 5.1 语法解析三脚本通过；`uninstall-vdd-device-helper.ps1 -Status` 非管理员只读输出正常。
- **真实 helper 安装与端到端冒烟（2026-12-26，本机 Win11 家庭版 Build 26200 + MttVDD）**：
  - 安装修复：首次安装暴露两个实机问题并修复——① `icacls /T` 携带 `(OI)(CI)` 会把文件 DACL 置空（普通用户及提权复制均 Access denied），安装脚本改为目录/文件分开精确授权（目录 `(OI)(CI)`、文件无继承标志，先保护目录再复制/写白名单，升级前对旧空 ACL 文件 `takeown /A` + `icacls /reset`，安装后自检当前用户可读 helper/白名单）；② Windows PowerShell 5.1 用 `-File` 启动时 `param()` 默认表达式中的 `$PSScriptRoot` 为空（任务退出码 1 且无日志），改为在脚本体解析默认路径。重装成功：计划任务 `Running`、管道 `ping.ok=true`、`status.ok=true`（`ROOT\DISPLAY\0000`、`identity_ok=true`）、目录 ACL 为 Administrators/SYSTEM FullControl + Users RX，文件 ACL 为 Admin/SYSTEM F + Users RX。
  - 设备门控主流程（`.runtime/smoke-device-gate/result.json`，临时 runtime）：`reconcile_startup` 禁用设备（CfgMgr32 `problem=22/disabled=true`）；`DisplaySwitch.exe /extend`（Win+P 扩展等价）后仍仅 1 块 `\\.\DISPLAY1`；`prepare_virtual_desktop` 启用设备并 attach，VDD 以 `\\.\DISPLAY6` 1920×1080 @ (2560,0) 出现（目标随重新启用变化，动态重建生效）；request 批准后 WGC 截图 1920×1080 PNG 成功；release→`_detach_vdd_if_idle` 后 attached=false、设备 disabled=true、显示器回到 1 块；再次 `/extend` 仍只有 1 块；`WMIS_VDD_DEVICE_GATE=topology` 不探测/不操作设备且 reconcile 保持设备禁用；`doctor --vdd-attach-probe`：`was_attached=false/attach_ok=true/detach_ok=true/was_device_enabled=false/restored_device_enabled=false/device_restore_ok=true`，探测后设备仍禁用；真实状态 `is_terminal_status=true` 且 `vdd_device.disabled=true`。
  - 窗口交接与监控控制（`.runtime/smoke-window-handoff/`、`smoke-same-pid/`、`smoke-http-handoff/` result.json）：两个 fixture 窗口 `request(window_ids=[A,B])` 一次批准迁入 VDD（VDD 随重启用变为 DISPLAY9/13 等，动态重建通过）；单窗 `detach_window(source="user_click")` 后 A 回 `\\.\DISPLAY1`、B 仍在 VDD、会话 active、`returned_windows=[A]`、`_evaluate`/`preview_raw` 不把 A 拉回且无 yield；显式 `attach_window` 重新迁入清除标记；同 PID（`--popup-on-click` 产生同 PID 第二窗并自动采纳到 VDD）两窗场景下返还主窗同样不被重新采纳/不 yield/其余同 PID 窗留在 VDD；release_all 后两窗回物理屏、journal 清除、设备禁用。真实 HTTP `/api/control`：`detach_vdd_window {window_ids,source:"user_click"}` 返回 200/`status=detached`，`session.get_actions()` 与 `controller.log` 均记录 `VirtualDesktop:detach_window ... source=user_click`；`revoke_vdd {source:"user_click"}` 后全部窗口还原、attached=false、设备禁用。
  - 异常路径：真实子进程 `os._exit(0)` 强杀（窗口留在 VDD、journal 存在、设备 enabled/OK、显示器 2 块）后，新进程 `VirtualDesktopManager.__init__` 先从 journal 还原窗口到 `\\.\DISPLAY1`，`reconcile_startup()` detach 拓扑并禁用设备（attached=false、设备 disabled=true、journal 清除、显示器 1 块）；真实 PreviewServer 监控进程被 `kill()`（硬终止）后 watch 线程调用 `on_monitor_exited` 完成 release+detach+禁用设备；真实 `isolcua-mcp shutdown --json` 对运行中的 VDD 会话退出码 0、`state=stopped/vdd_sessions=0/vdd_attached=false/monitor_running=false`、`device.gate_mode=helper/device.disabled=true`、外部设备校验 disabled=true、显示器 1 块，二次调用 `already_stopped=true`（`.runtime/smoke-cli-shutdown/result.json`）。
  - 辅助验证：不可达 helper 时 `auto` 返回 `gate_mode=topology-fallback`/`fallback=true`/`ensure_enabled ok+skipped+fallback`，`helper` 模式返回 `VDD_DEVICE_HELPER_UNAVAILABLE` + 安装 hint；当前实机最终状态：helper 在线、`attached=false`、设备 disabled=true（problem 22）、仅 `\\.\DISPLAY1`。**真实重启后复核（2026-12-26，用户重启 Windows 后实测，`.runtime/post-reboot-smoke/result.json`）**：重启（LastBootUpTime 21:31:19）后计划任务在登录时自动启动并保持 `Running`，`doctor` 显示 `gate_mode=helper/helper_online=true/disabled=true/problem=22/attached=false`，外部 CfgMgr32 查询确认 `ROOT\DISPLAY\0000` 仍为 Disabled（problem 22），系统仅枚举 `\\.\DISPLAY1`（2560×1600）；空闲执行 `DisplaySwitch.exe /extend` 后仍仅 1 块物理屏且设备保持禁用；随后 `prepare_virtual_desktop` 启用设备并 attach（VDD 为 `\\.\DISPLAY6` 1920×1080 @ (2560,0)，`enabled=true/disabled=false/status=OK/child_monitor_present=true`），批准创建 `vdd1` 并完成 WGC 1920×1080 PNG 截图，释放后窗口还原、拓扑 detach、设备重新禁用，再次 `/extend` 仍仅 1 块屏；最终状态 helper 在线、attached=false、设备 disabled=true、仅 `\\.\DISPLAY1`。完整 `uv run pytest -q` 亦已运行通过（3 个 VDD 集成用例因空闲设备禁用按预期 skip，其余全部通过）。

### 30. VDD 应用快捷键支持（`Shortcut` 瞬态目标线程键盘状态，2026-12-28）

- **背景与根因**：Route 3 `Shortcut(target='vdd')` 原仅支持 posted `WM_KEYDOWN/WM_KEYUP`；posted 消息不更新目标线程 `GetKeyState`，fixture 实测 `control/shift/alt` 均 false，Notepad/经典 EDIT 中 posted `Ctrl+A` 被当作普通字符 `a` 插入而非全选。真实 Edge 的浏览器级快捷键还要求窗口在目标线程输入队列中有焦点（仅 `SetKeyboardState` 不够）。
- **实现**：
  - `runtime/desktop_api.py` 新增窄 Win32 封装：`get_window_thread_id`、`get_current_thread_id`、`attach_thread_input`、`get_keyboard_state`、`set_keyboard_state`（256 字节）、`get_thread_gui_info`、`set_focus`、`set_active_window`；不引入物理输入/前台激活 API。
  - 新增 `controller/vdd_keyboard.py`：纯函数 `keyboard_state_with_modifiers`（按 Ctrl/Shift/Alt/Win 的通用与左右 VK 索引设置高字节，保留低字节/toggle/其他键）、`modifier_state_indices`、`is_chromium_class`/`is_edit_class`/`is_thread_state_eligible`、`resolve_shortcut_method`；`send_thread_state_shortcut` 在 `try/finally` 中执行 `AttachThreadInput -> 瞬态 SetFocus(target)（不调用 SetForegroundWindow）-> SetKeyboardState(modifiers) -> SendMessageTimeoutW WM_KEYDOWN/UP -> 恢复原键盘状态/焦点 -> detach`，支持 `repeat`/`hold_ms`（仅 `press`），异常/超时/恢复失败均显式报告并保证恢复键盘状态与 detach。
  - `VirtualDesktopManager.key/_send_shortcut_locked` 增加 `method='auto'|'thread_state'|'posted'`（默认 `auto`）：`auto` 仅对 Chromium/Edge（`Chrome_*`）与标准 EDIT/RichEdit 的 `action='press'` 选择 `thread_state`，其他控件及跨调用 `down/up` 保持 `posted`；`posted` 保留旧行为；显式 `thread_state` 不静默回退、仅支持 `press`（`down/up` 报 `UNSUPPORTED_INTERACTION`）。安全预检拒绝 shell/系统窗口、控制器自身进程、同线程、隐藏/最小化/cloaked/不在 VDD 的目标，以及目标/同进程窗口拥有物理前台或最近 `shared_yield_idle_ms` 内有物理输入（`WINDOW_YIELDED` + reasons）。返回新增 `method/requested_method/transport/input_model`（`posted` 或 `posted+thread_key_state`）/`keyboard_state_applied/restored`/`focus_redirected/restored`/`text_select_all_fallback/verified`/`limitations`，始终 `verified="unverified"`。
  - 经典 Win32 `EDIT` 原生不实现 `Ctrl+A`：`thread_state` 在标准 EDIT/RichEdit 的单个 `ctrl+a` press 后检查选区，未全选则以同步 `EM_SETSEL(0,-1)` + `EM_GETSEL` 回读补充并明确返回 `text_select_all_fallback/text_select_all_verified`；Notepad `RichEditD2DPT` 原生全选（选区 `[0,3]`）。
  - `tools/input.py` 的 `Shortcut` 增加 `method: Literal["auto","posted","thread_state"] = "auto"` 并更新描述/返回文本；`tests/fixtures/win32_test_app.py --events-file` 增加 `GetAsyncKeyState`、`GetKeyboardState`、前台/活动窗口/焦点记录，用于验证 `GetKeyState(control)=true` 而 `GetAsyncKeyState(control)=false` 的区别。
- **测试**：新增 `tests/unit/test_vdd_thread_keyboard.py` 14 项（纯函数修饰键状态/恢复/非法长度、method 选择、默认 auto Edit Ctrl+A、Chrome 显式 thread_state、posted 与非 Chromium auto、down/up 与非法 method、repeat/hold、同线程/前台/最近输入/shell/自身进程拒绝、发送超时后恢复键盘状态/焦点/detach、attach/SetKeyboardState 失败显式报错、经典 EDIT `EM_SETSEL` 回退、焦点恢复失败告警且键盘状态恢复、无物理输入/SetForegroundWindow 调用 AST 检查）；扩展 `_vdd_input_fixtures.py` 线程键盘/焦点 fake；更新 `test_vdd_text_keyboard.py`/`test_virtual_desktop_tools.py` 的 posted 对照与 `method` 路由。
- **真实 VDD 冒烟（`.runtime/smoke-vdd-shortcuts-v2/result.json`，不入库，2026-12-28）**：
  - fixture 标准 EDIT：默认 `auto -> thread_state`，事件 `modifiers.control=true`、`async_modifiers.control=false`、`keyboard_state.control=true`，`Ctrl+A` 选区 `[0,4]`（`text_select_all_fallback=true/verified=true`）；posted 对照 `control=false`。
  - 当前用户 Edge（Bilibili 页面）：`Ctrl+T` 新建标签、`Ctrl+W` 关闭回原标签、`Ctrl+L`/`Ctrl+F`（截图确认地址栏/查找框）并 Esc、`F5`、`Ctrl+S` 弹出 `#32770` “另存为”后 `WM_CLOSE` 关闭且 Downloads/Desktop 无新增/修改文件、`Ctrl+A`；全部 `method='thread_state'`、`foreground/cursor/clipboard_seq` 逐项不变；posted 对照 `Ctrl+T`/`Ctrl+F` 不生效。
  - 隔离 Edge profile（本地 page1/page2）：`Ctrl+W` 关闭 PAGE2 回 PAGE1、`Ctrl+Shift+T` 恢复 PAGE2、`Ctrl+W` 回 PAGE1、点击页面链接到 PAGE2 后 `Alt+Left` 返回 PAGE1、`F11` 进入全屏（1050×688→1920×1080）并再次 `F11` 还原、`F5` 重载；全部 `thread_state` 成功、`focus_restored=true`、`foreground/clipboard` 不变。
  - release：`release_all()` 返回 `ok=true/restore_status=restored`，journal 清除、Edge 标题/原显示器 `\\.\DISPLAY1` 恢复、VDD 设备 detach+禁用；**如实记录**：该用户 Edge 原为最小化且 VDD 到物理屏 DPI 不同，release 后 Windows/Edge 将 `rcNormalPosition` 从 1708×1019 缩放为 2560×1600，冒烟脚本按 DPI-aware 原 placement 额外调用 `SetWindowPlacement` 恢复为 1708×1019（产品快捷键盘未改布局；迁移/释放本身存在既有 DPI 缩放问题，另案处理）。
- **实时 MCP 补充实测（2026-12-28，重启加载新实现后）**：
  - 真实 Edge/VDD（Bilibili 视频页）：浏览器打开 DevTools（`F12`），先发送 `Ctrl+S` 时因 DevTools 控制台持焦点被当成字符 `s` 输入；关闭 DevTools 后通过 MCP `Shortcut(target='vdd', 'ctrl+s')` 自动选中 `method='thread_state'`（`input_model='posted+thread_key_state'`、`keyboard_state_applied=True`），Edge 在 VDD 弹出 `#32770`“另存为”对话框；点击“取消”关闭对话框、无保存文件，页面保持不变。证明重启后的新实现已在实际 MCP 工具链路生效。
  - 真实微信（`Weixin.exe`，`Qt51514QWindowIcon`）迁入 VDD：点击输入框后 `Type(target='vdd')` 走 posted `WM_CHAR`，`测试第一行` 成功出现在输入框（`unverified`，无回读）；发送 `ctrl+enter` 时默认 `auto` 因 Qt 不在白名单选择 `posted`，`Ctrl` 不生效被当作普通 `Enter`，直接把消息发送到“文件传输助手”而不是换行；随后显式 `method='thread_state'` 在微信窗口返回 `UNSUPPORTED_INTERACTION`（无法建立瞬态焦点），不静默回退。**边界结论**：Qt/微信等自绘应用不在 `thread_state` 自动白名单，组合键/换行/应用级快捷键不保证；`Type` 文本插入仅作为 posted 尝试且始终 `unverified`，需用截图复核；不能把已验证 Chromium/Edge 与 EDIT/RichEdit 的能力外推到 Qt/微信。
- **边界与限制**：仅影响 `GetKeyState`/目标线程输入队列；`GetAsyncKeyState`、DirectInput/Raw Input、游戏/反作弊仍不支持且绝不物理兜底；`Type` 仍走原插入通道（经典 EDIT 使用 `EM_REPLACESEL` 回读）；`Clipboard` 私有粘贴与非 EDIT 的 opt-in `Ctrl+V` 保持原行为。`AGENTS.md`、`README.md`、`docs/deployment.md` 与本文件已同步；快捷键计划 `.plan/2026-12-28-VDD应用快捷键支持方案.md` 验收完成并清理。

### 31. VDD 预览帧率 30fps 优化（B-WP0–B-WP5，2026-12-28）

- **B-WP0 实测与 Go/No-Go**（真实 VDD 1920×1080@60Hz + 隔离 Edge + Bilibili 动态视频；脚本 `.runtime/bench_vdd_preview.py`，基线报告 `.runtime/logs/vdd-fps-baseline.log`，均不提交）：
  - 原始 WGC 回调（不经过预览/编码，10 s）：`minimum_update_interval_ms=None` 39.1 fps（p50 24.85 / p95 37.95 ms），`16ms` 39.2 fps，`33ms` 23.8 fps，`100ms` 8.9 fps —— `None` ≥30 fps，满足 Go 条件；无后端/驱动/拓扑/物理屏变更。
  - 当前端到端基线（真实 PreviewServer + 离屏真实 MonitorWindow，10 s 平均）：1080p @30 received/new/painted = 7.8/7.5/7.9 fps（p95 148 ms）；720p 15.4/13.6/15.4；480p 19.2/10.8/19.3；静态页 received/painted 10.5、new=0（保活每个 MD5 相同仍重解码重绘）。1080p 分段：`preview_raw` p50 60.9 ms（`_evaluate` 48.4 + allowed 枚举 4.9）、MD5 28 ms（另 tobytes 3.2）、JPEG 编码 24.1 ms、回调双重跨步拷贝在并发下 p50 44.3 ms；监控绘制 p50 11.2 ms。
- **B-WP1 WGC 转换/帧序号/动态节流**：`runtime/wgc_capture.py` 用 `_frame_buffer_to_bgr` 单次 `cv2.cvtColor(BGRA2BGR)`（3 通道 `copy()`、单通道 `GRAY2BGR`；非连续仅一次 `ascontiguousarray`），`WgcFrame.seq` 逐接受帧从 1 递增；回调在转换前做 Python 节流（首帧立即接受，`set_max_fps` 线程安全，容忍 2–6 ms 抖动；`health()` 增 `seq/callback_frames/accepted_frames/max_fps`）。产品路径 `minimum_update_interval_ms=None`；`VirtualDesktopManager`/`SharedDesktopManager` 新增 `set_preview_fps` 同步活动 WGC，`IsolationSession.set_preview_fps` 调用两者（异常隔离）；WGC 启动使用 manager 当前 fps。**实测调整**：30 fps 档让 WGC 保持原生约 39–44 Hz 回调（`set_max_fps(None)`），由 30 fps 发送循环限速；若在回调侧硬限 30，60 Hz 合成器的子帧抖动会令实际仅接受约 27 fps（发送循环相位错过/重复）；10/5 档仍在回调侧按 fps 门限。`set_max_fps(30)` 对合成 60 Hz 序列仍约 30 fps（单测覆盖）。
- **B-WP2 预览热路径与发送循环**：`VirtualDesktopSession` 增 `preview_allowed_windows/preview_last_eval_at/preview_meta_at`；`preview_raw` 首帧与每 0.5 s 才执行 `_evaluate` + `_allowed_display_windows`（缓存浅拷贝返回），新增 `known_seq` 无新帧快速路径（仅元数据、`bgr=None/reused=True`，不 resize/拷贝），返回 `frame_seq/frame_timestamp` 并写入 meta；`SharedDesktopManager.preview_raw` 的 `_evaluate` 同样 0.5 s 节拍，PrintWindow 像素路径保持逐帧直抓。`preview/server.py::_shared_preview_loop` 用 `last_frame_seq` 按 `frame_seq` 去重：同序号复用 `last_jpeg`、`unchanged=true`、跳过 MD5/JPEG；新序号编码一次 `unchanged=false`；无 `frame_seq` 的旧路径保留 MD5；`_shared_resend`/移除目标清状态。修复 Windows `Event.wait(0.033)` 量化到约 46 ms 导致 30 fps 循环仅约 21 fps 的问题：`_precise_event_wait` 用高精度 `time.sleep` 并改为固定 deadline 调度（窗口维护保持同步约 3 ms，不破坏帧间隔）。
- **B-WP3 监控端指标与必要的解码/绘制优化**：`FrameDecoder` 改在 worker 中用 OpenCV `imdecode`（释放 GIL，避免 `QImage.fromData` 占用 GIL 拖慢 GUI），2 个解码 worker + 有界队列 + latest-wins + order 防旧帧覆盖新帧；`set_target_size` 在 worker 按视频控件物理尺寸与 DPR 预缩放，QImage 带 DPR、VideoWidget 用逻辑尺寸保持指针/比例映射；`VideoWidget.frame_painted(int seq)` 真正画出 pixmap 后发出，`MonitorWindow.stream_metrics()` 暴露 received/new_picture/decoded/painted fps 与总数、decoder 统计；保活帧 `unchanged=true` 且同 `frame_seq` 只计 received、不重复解码/绘制；`paintEvent` 在 1:1 目标时关闭平滑缩放。**系统级实测发现**：Edge 播放时 Windows Power Throttling/EcoQoS 会把普通后台 Python 进程调度到 E-core，同一 1080p 编码从 6 ms 慢到约 25–30 ms、解码约 10 ms→约 45 ms；`PreviewServer.start()` 与 `MonitorWindow.__init__` 调用 `SetProcessInformation(ProcessPowerThrottling, StateMask=0)` 关闭本进程 execution-speed 节流并 `cv2.setNumThreads(1)`（避免 WGC 回调与预览 resize 争用 OpenCV 线程池），不修改系统电源计划/进程优先级。
- **新增单测**：`tests/unit/test_wgc_capture_pacing.py`（BGRA/跨步/3 通道/单通道转换与内存自有、seq、60Hz→30/10/5 与运行时切换、被节流帧不调用转换且 latest 不变、非法 fps、转换失败保留 latest、WgcSession/WgcMonitorSession 参数）、`tests/unit/test_preview_pacing.py`（preview_raw 0.5s 维护节拍与 allowed 缓存浅拷贝、known_seq 快速路径、session fps 同步与异常隔离、VDD/Shared manager 同步 WGC 与启动参数、server loop frame_seq 去重/重编码/重订阅清状态/旧无 seq MD5 路径）、`tests/unit/test_monitor_metrics.py`（received/decoded/painted 指标、保活不重绘、FrameDecoder OpenCV 预缩放与 DPR 逻辑尺寸）。`uv run pytest -q` 全绿（含 3 个既有 VDD 集成跳过）。
- **真实 VDD 冒烟（10 s/场景，脚本 `.runtime/smoke_vdd_fps.py` + `.runtime/bench_monitor_child.py`，真实 PreviewServer + 独立进程真实 MonitorWindow（offscreen），不入库）**：
  - 1080p 动态 @30：received 30.0 / new 30.0 / painted 30.0 / decoded 30.0 fps，p95 recv 36.35 / paint 36.39 ms，dropped 0；
  - 720p 动态 @30：received 30.0 / new 29.3 / painted 29.3 / decoded 29.3，p95 36.77 / 36.79 ms，dropped 0；
  - 480p 动态 @30：received 30.0 / new 30.0 / painted 30.0 / decoded 30.0，p95 37.14 / 37.14 ms，dropped 0；
  - 1080p 动态 @10：received 10.0 / new 9.7 / painted 9.7；@5：5.0 / 4.9 / 5.0；运行时从 5 切回 30：30.0 / 30.0 / 30.0，p95 36.45 / 36.21 ms；
  - 静态 1080p @30：received 30.0（keepalive），new 0.1/painted 0.1（仅 1 次真实 WGC 变化帧对应的编码/绘制），额外保活不重复绘制；`all_passed=true`、`errors=[]`；release 成功、journal 清空、VDD detach、设备保持 disabled（汇总 `.runtime/logs/vdd-fps-smoke.log`，原始 `.runtime/bench-vdd-fps/smoke_result.json`）。
  - Edge 启动时出现额外辅助窗口（`crashpad_SessionEndWatcher` / `Chrome_WidgetWin_0` 等）作为单独问题记录 `.plan/2026-12-28-VDD启动Edge多窗口排查.md`，本次未修改 `vdd_launcher.py`；基准脚本仅对隐藏的真实 `Chrome_WidgetWin_1` 做测试侧放置显示恢复。
- **文档与计划**：`AGENTS.md`、`README.md`、`docs/deployment.md`（新增 30fps 验收与故障排查）已同步；本计划 `.plan/2026-12-28-VDD预览帧率30fps优化方案.md` 完成后清理，多窗口排查新计划保留。最终回归：`uv run pytest -q` 全绿（仅 3 个既有 VDD 集成用例因空闲设备禁用跳过）、`uv run isolcua-mcp doctor --probe` 通过（`ok=true`、worker 探针正常、VDD 空闲 detached/设备 disabled/helper online）、`uv build` 成功生成 sdist/wheel、脱敏 `git grep` 无本机路径/用户名命中。
