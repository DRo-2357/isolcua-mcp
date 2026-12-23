# Windows-MCP 独立专用屏幕：完整调研与可行性分析

- **调研日期**：2026-12-22
- **状态**：调研完成，未做任何实际修改（未改 windows-mcp、OpenCode 配置、系统设置；临时探针与下载的 README 副本均已清理）
- **测试机**：Windows 11 家庭版 中文版 Build 26200.9168 x64
- **调研对象**：本机 windows-mcp 0.9.1 源码与运行方式、Windows 桌面/会话隔离机制、GitHub 相关开源项目与组件

---

## 0. 结论摘要

1. **需求**：AI 在“独立给 AI 用的专用屏幕”内操作，不影响用户正常使用；用户可随时预览 AI 屏幕并监控/暂停/接管。调研过程中约束几经变化，最终**强制要求只剩两条**：**不影响用户使用**、**能预览 AI 的屏幕**；并明确**不重装系统、不做虚拟机、屏幕跑在本机**；同时已**放开对 windows-mcp 的修改限制**。
2. **能否做到**：**能**。但要区分两个保真度层级：
   - **隐藏 Win32 桌面（CreateDesktop）**：可在 Windows 11 家庭版本机直接跑，无 VM、无重装、无需管理员。**现有开源 MCP**（backdesk、agent-workspace-windows、gemini-mcp-hub）已实现“隐藏桌面 + 预览窗/推流 + 暂停/接管”，满足两条强制要求；但输入走 UIA + 窗口消息（不是真实键鼠），**对 GPU 直绘/游戏/Canvas、部分 WPF、Store/UWP 应用不可用或不可靠**，预览为逐窗合成而非真实屏幕。它们都是**全新 MCP**，不是 windows-mcp 修改版。
   - **真·第二交互式会话（Windows child session，回环 RDP）**：体验最接近豆包工作（自己的指针/焦点/输入队列/屏幕，可用真实 `SendInput`），但**需要 Windows Pro/Enterprise/Education 或 Server，家庭版没有 RDP 宿主且无受支持的办法**。本机是家庭版 → 不做虚拟机、不重装则无法使用；唯一“不重装”的升级路径是**就地升级到 Pro（改产品密钥/版本，保留文件与软件，但需额外授权）**，然后用 **Anode**（官方实测过把原版 windows-mcp 0.8.8 跑进其独立会话，带 viewer 预览）。
3. **与 windows-mcp 的关系**：
   - 现成“隐藏桌面 + 预览”项目 = **新 MCP**（自带工具集，如 backdesk 的 39 个工具），替换的是 windows-mcp 的使用面。
   - 若必须保留 windows-mcp 的工具名/工作流/提示词 = 需**修改 windows-mcp（M1：增加隐藏桌面模式 + 预览）**；目前 GitHub 上**没有**现成版本（唯一的 windows-mcp 衍生增强 Sensrey 做的是同桌面无焦点，不是独立桌面）。
   - 可做**混合体**：保留隐藏桌面项目的“桌面运行时”（桌面创建/worker、截帧合成、输入路由、预览/门控），把 Computer Use 工具层换成 windows-mcp 的操控与工具接口（保留 `Snapshot` 标注、`WaitFor`、label 解析、输入回读等）。技术上可行，POC 约 1–2 周，生产化 3–6 周（估算），许可证兼容（MIT / Apache-2.0）。
4. **本机实测依据**：临时探针在 `CreateDesktop` 的非活动桌面上运行子进程——窗口创建成功且默认桌面看不到；但 **GDI `BitBlt(GetDC(NULL))` 失败（err=5）**、**`SetCursorPos` 失败**、`PrintWindow` 自己窗口成功；默认桌面光标/画面不受影响。这决定了“原版 windows-mcp 的 DXGI/mss 截图与全局键鼠注入在隐藏桌面不可直接用”。
5. **升级独立性（原第 4 条要求）**：修改 windows-mcp 后通过 pin 上游版本 + 最小 hook + 补丁栈 / 运行时垫片 / 反推上游 PR 维持；详见 §6。

---

## 1. 需求与约束演变

### 1.1 初始需求（第 1 轮）

希望 windows-mcp 的操控像“豆包工作”一样，至少满足：

| 编号 | 需求 | 验收口径 |
|---|---|---|
| R1 | 操作屏幕在“独立给 AI 使用的专用屏幕”内进行 | AI 的窗口、截图、打开的软件状态与用户桌面分开；AI 截屏不含用户窗口 |
| R2 | 完全不影响用户正常使用电脑 | AI 操作期间用户鼠标/键盘/前台焦点/当前屏幕不受影响，可并行 |
| R3 | 用户随时可预览 AI 屏幕并监控 AI 操作 | 只读实时画面；可暂停/恢复；需要时可接管；预览不抢键鼠 |
| R4 | 后续 windows-mcp 更新不影响我们的补丁，两者独立 | 不改本体安装/源码；升级 windows-mcp 不破坏扩展；扩展可独立升级 |

其他条件：网络代理已配置完毕；要求“详细的可行性分析，不做实际修改”。

### 1.2 后续演变

| 轮次 | 用户诉求 | 对约束的影响 |
|---|---|---|
| 第 2 轮 | GitHub 上有相关项目吗？继续调研 | 新增开源项目/组件调研 |
| 第 3 轮 | 放开对 windows-mcp 的修改限制呢？ | R4 从硬约束降级为“可权衡的维护问题” |
| 第 4 轮 | 强制性要求只有 2 个：**不影响用户使用、能预览 AI 的屏幕**；**不想重装系统、不想做虚拟机（希望屏幕跑在本机）**；现有方案有能做到的吗？ | R1/R3 合并为两条硬要求；VM/云电脑/重装被排除；系统仍为 Windows 11 家庭版 |
| 第 5 轮 | 这个方案是一个新 MCP 还是基于原有 MCP 的修改？ | 明确现成方案与修改方案的性质差异 |
| 第 6 轮 | 如果他们的 Computer Use 不如 windows-mcp 好用，可以替换核心组件为 windows-mcp 的操控吗？只保留新桌面的部分 | 确定“隐藏桌面运行时 + windows-mcp 工具层”的混合体设计 |

---

## 2. 本机环境（调研时点）

| 项 | 值 |
|---|---|
| 操作系统 | Windows 11 家庭版 中文版，Build 26200.9168（`Get-ComputerInfo` 的 `WindowsProductName` 因兼容字段显示为 Windows 10 Home China，实际 `Win32_OperatingSystem.Caption` 为 Windows 11 家庭版） |
| CPU | Intel Core i7-14650HX（16 核 / 24 逻辑线程；VirtualizationFirmwareEnabled=True） |
| 内存 | 15.6 GB 总量（16,790,917,120 字节）；调研时**空闲约 1.7 GB** |
| GPU / 显示 | 仅 Intel UHD Graphics；内置屏 BOE0CD1，2560×1600，单显示器 |
| 虚拟化状态 | HypervisorPresent=False；VBS 状态 0；WSL 未安装 Linux |
| 远程桌面 | `TermService` 停止/手动；`HKLM\SYSTEM\CurrentControlSet\Control\Terminal Server\fDenyTSConnections=1`；无 “Remote Desktop” 防火墙规则 |
| 虚拟机软件 | VMware Workstation 17.0.0（安装于自定义目录；NAT/DHCP/Auth 服务运行中） |
| 已有 VM | 一台本机 VMware 虚拟机：Win10 Pro x64 Build 16299.15（1709，较旧）、4 vCPU、4096 MB、NAT、带多快照；**调研未启动/修改** |
| 磁盘 | C: 150 GB 中 30.9 GB 空闲；D: 802.7 GB 中 174.5 GB 空闲 |
| 网络 | 系统代理启用；GitHub API / PyPI 可达（200）；`download3.vmware.com` 某下载链接 HTTPS 证书校验失败；virtualbox.org 200 |
| 用户目录 | 用户主目录（下文以 `~` 表示） |

---

## 3. windows-mcp 0.9.1 调研

### 3.1 安装与启动链

| 项 | 值 |
|---|---|
| 版本 | `windows-mcp 0.9.1`（PyPI 当时最新亦为 0.9.1；`requires_python >=3.14`；MIT） |
| 仓库 | CursorTouch/Windows-MCP：★13,147、fork 1,407、创建 2025-05-13、最近推送 2026-12-14 |
| 安装 | `uv tool` 安装目录下的 `windows-mcp`（Python 3.14.10）；入口为 uv tool bin 目录下的 `windows-mcp` 可执行文件 |
| OpenCode 配置 | 全局 `opencode.json` 中的 `mcp.servers.windows-mcp` 条目；调研时经本机 relay 启动，环境设置 `WINDOWS_MCP_SCREENSHOT_SCALE=0.5`、`ANONYMIZED_TELEMETRY=false` |
| 现有 relay | 调研时本机存在一个 OpenCode ↔ windows-mcp 的透明 stdio JSON-RPC 中转（非本项目组件，未纳入本项目） |

### 3.2 源码结构与机制（关键路径）

包路径：`uv tool` 安装目录下的 `Lib\site-packages\windows_mcp\`

| 区域 | 文件（行数） | 说明 |
|---|---|---|
| 入口 | `__main__.py`（1147） | click 命令 `serve` / `install` / `uninstall` / `auth`；`serve` 选项见 §3.3 |
| 桌面服务 | `desktop/service.py`（1889） | `Desktop` 类：`get_state`、`get_windows`（L1589）、`click`（L829）、`type`（L878）、`_paste_text`（L1173）、`scroll`、`drag`、`move`、`shortcut`、`multi_select`、`multi_edit`、`get_screenshot`（L1768）、`app`/`launch_app`/`switch_app` 等；`subprocess.Popen` 启动应用 |
| 截图 | `desktop/screenshot.py`（508） | 后端注册表 `_ScreenshotBackend`（按 priority 自动链）：`_DxcamBackend`（优先，DXGI Desktop Duplication）→ `_MssBackend` → `_PillowBackend`（ImageGrab）；`capture(capture_rect, backend)` L554 逐后端尝试并降级；环境变量 `WINDOWS_MCP_SCREENSHOT_BACKEND` / `WINDOWS_MCP_SCREENSHOT_SCALE` / `WINDOWS_MCP_MAX_IMAGE_SIZE` / `WINDOWS_MCP_DXCAM_IDLE_SECONDS` / `WINDOWS_MCP_DISABLE_FLASH` |
| 输入 | `uia/core.py`（2505） | `SetCursorPos`（L242）、`mouse_event`（L273）、`AbsoluteMouseEvent`（`MOUSEEVENTF_ABSOLUTE\|VIRTUALDESK` 归一化到虚拟屏）、`Click`（L336）/`RightClick`（L364）/`MiddleClick`（L350）都是 `SetCursorPos` + `mouse_event`；`Click` 等待 0.05s 后抬起；`PressKey`/`ReleaseKey`/`SendKeys`（L1541）/`SendUnicodeChar`（L1446）用 `keybd_event`/`SendInput` |
| 输入工具 | `tools/input.py`（473） | `Click`/`Type`/`Scroll`/`Move`/`Shortcut`/`Wait`/`WaitFor` 等 MCP 工具；`Type` 支持 `loc`、`clear`、`caret_position`、`press_enter` |
| 快照 | `tools/snapshot.py`（135）、`desktop/service.py` 的 `get_annotated_screenshot`（L1800） | `Snapshot`（带 UIA 树、可标注元素框与 label、`use_vision`、`use_dom`、`display`/`region`、`save_path`）与 `Screenshot`；标注 label→屏幕坐标由 `get_coordinates_from_label`（L756）解析 |
| 窗口/UIA | `tree/service.py`（1040）、`desktop/service.py` 的 `get_windows`/`get_active_window`/`get_foreground_window` | `win32gui.EnumWindows` 枚举**当前 Win32 桌面**顶层窗口；UIA（comtypes）读树；`desktop/vdm/core.py`（629）仅用于 Win11 虚拟桌面（Win+Tab）窗口过滤：`is_window_on_current_desktop(hwnd)` 调 COM `IVirtualDesktopManager`，过滤不在当前虚拟桌面的窗口——**不是隔离** |
| 控制权 | `desktop/control.py`（679）、`control_worker.py`、`control_hooks.py`、`control_win32.py`、`control_overlay.py`、`control_consent.py` 等 | AI/用户桌面所有权：低级鼠标/键盘钩子监视物理输入、按需抑制、`ControlStatus(release=)`、覆盖层指示、`--control-policy relaxed|balanced|strict`、`--control-idle-timeout`（默认 10 s）、`--no-control`。设计目标是“同一桌面上争抢所有权”，不是并行隔离 |
| 工具模块 | `tools/` 14 个模块 | `control_status`、`app`、`display`、`shell`（PowerShell）、`filesystem`、`snapshot`、`input`、`scrape`、`multi`、`clipboard`、`process`、`notification`、`registry` |
| 其他 | `powershell/`、`filesystem/`、`registry/`、`process/`、`notifications/`、`watchdog/`、`infrastructure/`（HTTP auth/OAuth/配置）、`language/`（含 zh.json） | |

### 3.3 `serve` 可用选项（`__main__.py`）

`--transport stdio|sse|streamable-http`（默认 stdio）、`--host`（默认 localhost）、`--port`（默认 8000）、`--debug`、`--config`、`--auth-key`（env `WINDOWS_MCP_AUTH_KEY`）、`--allow-insecure-remote`、`--ip-allowlist`（env `WINDOWS_MCP_IP_ALLOWLIST`）、`--tools`、`--exclude-tools`、`--cors-origins`、`--ssl-certfile`/`--ssl-keyfile`、`--oauth-client-id`/`--oauth-client-secret`、`--stateless-http`、`--control/--no-control`、`--control-idle-timeout`（默认 10.0）、`--control-policy relaxed|balanced|strict`（默认 relaxed）、`--language`。

非回环绑定需认证（`AUTH_KEY`/OAuth），否则 `serve` 拒绝启动；`--allow-insecure-remote` 可绕过（不推荐）。这使“原地起一个 streamable-http 端点、由外部网关转发”成为原生可行路径。

### 3.4 环境变量（grep 汇总）

`ANONYMIZED_TELEMETRY`、`POSTHOG_HOST`、`WINDOWS_MCP_DEBUG`、`WINDOWS_MCP_DISABLE_FLASH`、`WINDOWS_MCP_DXCAM_IDLE_SECONDS`、`WINDOWS_MCP_MAX_IMAGE_SIZE`、`WINDOWS_MCP_PROFILE_SNAPSHOT`、`WINDOWS_MCP_SCREENSHOT_BACKEND`、`WINDOWS_MCP_SCREENSHOT_SCALE`、`WINDOWS_MCP_WATCHDOG`，以及 CLI 选项对应 env（`WINDOWS_MCP_AUTH_KEY`、`WINDOWS_MCP_TOOLS`、`WINDOWS_MCP_EXCLUDE_TOOLS`、`WINDOWS_MCP_CONTROL`、`WINDOWS_MCP_CONTROL_POLICY`、`WINDOWS_MCP_CONTROL_IDLE_TIMEOUT`、`WINDOWS_MCP_LANGUAGE` 等）。

### 3.5 结论（为什么原版 windows-mcp 不能在隐藏桌面/非活动桌面直接跑）

- **输入是全局/会话级**：全部依赖 `SetCursorPos` + `mouse_event`（会话虚拟屏归一化）+ `keybd_event`/`SendInput`/`SendKeys`，以及经系统剪贴板的粘贴；没有“目标窗口”参数，也没有按显示器/桌面限定输入的能力。
- **截屏绑定活动桌面**：dxcam（DXGI Desktop Duplication）/mss（屏幕 DC）/ImageGrab 抓的都是当前活动桌面的输出；`display=[i]` 只是活动桌面多显示器中的一个输出。
- **窗口枚举与 UIA 针对调用线程所在桌面**；`vdm` 只是 Win+Tab 虚拟桌面过滤。
- **控制权机制是“共享桌面的所有权协商”**：低级钩子只看到调用线程所在桌面；隐藏桌面上没有用户物理输入，因此门控无法感知/触发（这点在 Anode 的实测说明中也被提及：全局钩子只看到自己的桌面）。
- **可远程接入**：`serve --transport streamable-http` + auth 使其可被外部网关/客户端接入，是实现“不改本体、独立升级”的关键。

---

## 4. 关键实测：在非活动桌面（`CreateDesktop`）上运行进程

### 4.1 探针方法（临时脚本，已删除）

用 Python ctypes 调用 `CreateDesktopW("WinMcpProbeDesk", ...)` 创建隐藏桌面；`CreateProcessW` 以 `STARTUPINFOW.lpDesktop = "WinMcpProbeDesk"` 启动子进程（`pythonw.exe` 运行同一脚本的 child 模式）；父进程在默认桌面等待并读取子进程结果 JSON。不切换桌面、不改设置；结束后 `CloseDesktop`。

### 4.2 实测结果

| 测试项 | 默认桌面（用户） | 非活动桌面（AI） |
|---|---|---|
| 进程所在桌面 | `Default` | `WinMcpProbeDesk`（桌面对象隔离成功） |
| 创建窗口 | 不受影响 | 系统类 `STATIC` 窗口 `CreateWindowExW` 成功，`IsWindowVisible=true` |
| 默认桌面能否找到子窗口 | `FindWindowW` 查不到 → 窗口隔离 | — |
| 光标 | 独立（如 (1112,590)） | 独立为 (0,0)（每桌面独立光标） |
| GDI 屏幕抓取 `BitBlt(GetDC(NULL))` | `bitblt_ok=true` | **失败：`bitblt_ok=false, err=5 (ACCESS_DENIED)`** |
| 自身窗口 `PrintWindow(hwnd, hdc, 2)` | — | 成功（中心像素 0xffffff） |
| `SetCursorPos(222,222)` | — | **失败，光标仍为 (0,0)** |
| 鼠标/键盘事件 (`mouse_event`/`keybd_event`) | 未被注入影响 | 调用立即返回，但无交互窗口可验证送达；结合 `SetCursorPos` 失败，说明隐藏桌面不是输入桌面，全局注入不可用/不可靠 |
| 默认桌面光标/画面 | 无变化（探针期间用户移动前的采样一致） | — |

> 说明：探针首版自定义窗口类注册失败（`RegisterClassW` err=87，为探针内 `WNDCLASSW`/回调细节问题），改用系统类 `STATIC` 后窗口创建成功；不影响上述核心结论。探针文件已在调研结束时删除。

### 4.3 结论

- 隐藏桌面能隔离**窗口**，但不能承载**未修改的 windows-mcp**：截图原语（DXGI/mss/GDI）和输入原语（`SetCursorPos`/`mouse_event`/`keybd_event`/`SendInput`）在非输入桌面不可用；
- 隐藏桌面的窗口也不被物理显示合成，用户无法直接“看到”，只能靠逐窗 `PrintWindow`（或 CDP）合成预览——这正是隐藏桌面类开源项目的做法；
- 真实键鼠 + 任意应用的第二交互式桌面在本机（家庭版）只有 **child session（需 Pro）** 或 **VM** 两条路。

---

## 5. 方案对比

### 5.1 第一轮（不改 windows-mcp，满足 R1–R4）

| 方案 | 独立屏幕 | 不干扰键鼠/焦点 | 随时预览 | 保持原版可升级 | 资源/前置 | 结论 |
|---|---|---|---|---|---|---|
| A. 同会话隐藏 Win32 桌面（CreateDesktop） | 窗口层面部分 | 输入注入失效/不可靠（实测） | 需自研逐窗合成 | ❌ 必须改截图与输入 | 无额外授权 | 不推荐（对原版）；现成隐藏桌面项目可替代 |
| B. Win11 Win+Tab 虚拟桌面（VDM） | ❌ 仅窗口分组 | ❌ 共享输入/焦点，切换改变用户视图 | 可截但同一屏 | 不改 | 无 | 不可行 |
| C. 虚拟显示器（Parsec VDD/Idd 等） | 显示输出独立 | ❌ 输入仍会话全局，会移动用户鼠标/抢焦点 | 可抓取该显示器 | ❌ 原版 Click/Type 仍全局注入 | 内核驱动需签名/UAC；Win11 家庭版测试签名不友好 | 不满足“不影响用户” |
| D. 本机 Hypervisor 虚拟机（VMware 已有） | ✅ 完整独立 OS 桌面 | ✅ 独立键鼠/焦点/剪贴板 | ✅ VM 窗口 / VIX 截屏 / guest 抓屏推流 | ✅ 原版装 VM 内，HTTP 桥接零改动 | 4–6 GB 内存（当时仅 1.7 GB 空闲）、guest 授权、老 Win10 1709 或新装 Win11、代理 guest 可达 | 推荐（后因用户不做 VM 被排除） |
| E. 远程主机 / 云电脑 | ✅ | ✅ | ✅ | ✅ | 另一台 Windows 主机或付费云电脑；网络/代理 | 资源受限时首选（后因“本机”被排除） |
| F. 同机多用户会话 / RDP loopback / RDPWrap | ✅ 理论 | ✅ 理论 | ✅ 理论 | ✅ | 家庭版单会话；RDP 会接管控制台；RDPWrap 非官方 | 不推荐（许可/稳定/更新易失效） |
| G. 半隔离降级：UIA/后台消息无焦点操作 | 仅在用户桌面里操作 | ✅ 不抢键鼠 | ✅ | 需替换输入方式（非原版 Click/Type） | 无 | 只能辅助，覆盖面窄 |

### 5.2 第一轮推荐架构（VM + 外置网关，后被用户排除）

```
OpenCode (stdio) → windows-mcp-sandbox-gateway (宿主)
                     ├─ stdio ⇄ streamable-http 转发
                     ├─ 生命周期/暂停门控/白名单
                     ├─ 只读预览面板（vmrun captureScreen 或 VM 内抓屏 sidecar）
                     └─ 网络通道（VMnet host-only / NAT 端口转发 / SSH）→ VM 内原版 windows-mcp serve
```

### 5.3 第三轮：放开修改限制后的可选路线（M1–M4）

| 路线 | 改什么 | 家庭版可用 | 输入保真 | 改动量 | 评价 |
|---|---|---|---|---|---|
| **M1：给 windows-mcp 增加隐藏桌面模式** | 截图后端 + 高层输入改写 + 私有剪贴板 + 门控 + 预览/worker | ✅ | 中（UIA/窗口消息） | 约 1,500–3,000 行；POC 1–2 周，硬化 3–6 周 | 家庭版 + 必须保留 windows-mcp 工具面时的路线；应用兼容有边界 |
| **M2：把 VM/远端封装进 windows-mcp（`--isolation vm`）** | 新增子包做转发/VM 生命周期/预览 | ✅ | 最高 + 安全边界 | 约 500–1,000 行 | 用户已排除 VM |
| **M3：内置 child-session 模式** | 复用 Anode/BgDesk 的 seat 管理 | ❌（仍需 Pro） | 高 | 中 | 重复造轮子，Anode 已可跑原版 windows-mcp |
| **M4：同桌面无焦点补丁** | 输入改 UIA/消息优先，不支持时回退真实注入 | ✅ | 高（回退时抢焦点） | 约 500–1,000 行 | 不提供独立屏幕；Sensrey Enhanced / win-pilot 类似 |
| （不改）升级 Pro + Anode | 0 改 | ❌需 Pro（就地升级非重装） | 最高 | 无 | 体验首选 |

### 5.4 “修改后如何保持独立升级”（第四轮再评估）

| 维护方式 | 做法 | 上游升级影响 | 评价 |
|---|---|---|---|
| 硬分叉 + 补丁栈（推荐） | pin `windows-mcp==0.9.1`；新增改动集中到新子包（如 `windows_mcp/isolation/`）；对上游文件只留最小 hook（`__main__.py` 入口；`desktop/screenshot.py` 注册新 backend 类；`desktop/service.py` 高层方法委托/剪贴板/launch；控制门控开关）；补丁以 `git format-patch` 等叠在 upstream tag 上 | 上游 0.8.8→0.9.1 约 2 个月；需 rebase，预计 0.5–2 天/次，冲突集中 `desktop/service.py`（38 处全局输入引用） | 可发布、可回滚、可审计 |
| 运行时垫片（不改包文件） | 继续 `uv tool` 装原版；launcher 用 `CreateProcess(lpDesktop)` 把整个 windows-mcp 放进隐藏桌面，再 monkeypatch 截图后端与 `Desktop` 高层输入方法 | 内部符号/调用路径变化则失效；冲突面小但脆弱 | 适合短期验证 |
| 反推上游 PR | 将“hidden desktop backend + 输入抽象层”作为可选模式提交 CursorTouch（MIT） | 合并则零维护；触及输入核心，接受概率低、周期长 | 长期备选 |

---

## 6. GitHub 开源项目调研（2026-12-22 时点）

### 6.1 A 类：Windows 子会话（child session，回环 RDP）——体验最接近豆包，但家庭版不可用

**机制**：`WTSEnableChildSessions(TRUE)` + 本机回环 RDP，创建同一账号下第二个交互式会话（独立桌面/指针/焦点/输入队列/屏幕），画面由 RDP ActiveX 控件渲染成预览窗。**需要 RDP 宿主（Pro/Enterprise/Education/Server）**；家庭版无宿主，无受支持办法。

| 项目 | ★ / 语言 / 许可证 / 日期 | 亮点 | 限制 |
|---|---|---|---|
| [skulitom/Anode](https://github.com/skulitom/Anode) | ★61 / C# / MIT / 创建 2026-09-12，推送 2026-12-22 | 41 个 MCP 工具（截图/真实鼠标键盘/UIA/等待/显示分辨率/Android/命令作业）；seat 默认隐藏、`anode show/hide` 开 viewer；`Ctrl+Alt+Shift+K`/`anode kill` 停止；桌面 lease 多 agent 轮流；可选虚拟手柄（ViGEmBus+HidHide）；**官方对比页实测把原版 windows-mcp 0.8.8 跑进 seat（2026-10-22）**：13 次工具调用全部成功、无 `USER_CONTROL`；默认桌面指针采样 4,762 次未动、前台窗口 0 变化（测试时无人操作电脑；“有人同时用”未实测，按 `SetWindowsHookEx` 只挂本桌面推断成立）；更新到 12-07 时 0.8.9+ 的 `--no-control`/门控策略可用于 seat，0.9.1 的 FileSystem 安全修复未被复测 | **Windows 10/11 Pro/Enterprise/Education 或 Server；Home 不支持**；`anode setup` 一次管理员授权，修改 4 个设置（`fDenyTSConnections=0`、`WTSEnableChildSessions(TRUE)`、可选 `DWMFRAMEINTERVAL=15`(60fps)、`bEnumerateHWBeforeSW=1`(GPU)），可能重启 TermService（会断开现有 RDP 会话）；PIN/Hello 登录需账户密码（存 Credential Manager）；每 PC 一个 seat；**不是安全沙盒**（同账号同文件同网络）；构建未签名；seat 含开机自启程序，`Screenshot/Snapshot` 拍到整个 seat；seat 内 `Type` 经剪贴板（Anode 默认隔离 seat 剪贴板）；未在 0.9.1 上复测 |
| [enwong93-sketch/background-computer-use（BgDesk）](https://github.com/enwong93-sketch/background-computer-use) | ★17 / C# / MIT / 创建 2026-10-04，推送 10-17 | 同一 child session 机制；**多 agent**：后台桌面 6360×3228 切成 12 个 1440×900 layer，各自窗口/剪贴板/归属；`bgdesk workplace` 本地网页：**Wall of agents 实时缩略图(~1 fps) + Focus 实时画面（Chromium/Electron 顶层约 31 fps、平时 ~8 fps）+ 每步小图时间线 + Take over/Hand back + `ask_user` 求助卡**；智能分流：Chromium/Electron/资源管理器/经典对话框可消息操作（并行），其余排队真实输入回合（前台锁定、每层指针归位、整屏快捷键拒绝）；安装器支持 Claude Code/Codex/Claude Desktop/Cursor/Windsurf/VS Code/Gemini CLI/**OpenCode**；`bgdesk enable` 调 `WTSEnableChildSessions(TRUE)`（管理员一次，无重启） | 需 RDP/child session（README 仅写 Windows 10/11 x64、测试于 Win11 Enterprise 25H2，**未明说 Pro 要求，按机制 Home 不可用**）；必须 Windows 密码；不兼容 windows-mcp 工具集（自有工具）；README 的 Windows 密码要求、凭据管理器 `BgDesk/child-session` |
| [Jackson-118/dsh-virtual-desktop](https://github.com/Jackson-118/dsh-virtual-desktop) | ★2 / C# / MIT / 创建 2026-12-15，推送 12-22 | 专为 **DSH** 插件；`ConnectToChildSession` 开第二桌面；本机 RDP ActiveX 渲染 320×180 圆角小屏（可放大/收起/顶栏开关）；13 个 `vd_*` 工具（截屏/移动/点击/拖拽/滚动/输入/组合键/Edge）；**1~5 号彩色虚拟鼠标动画**；单对话占用锁；子会话前 32 s 拦截重复托盘进程；无额外运行时 | 仅 DSH 插件；首次需 Windows 密码；**建议 Pro/Enterprise 并开启远程桌面，家庭版可能无法连接**；单桌面对话锁；小项目 |
| [HLenu/hybrid-computer-use](https://github.com/HLenu/hybrid-computer-use) | ★0 / Python+C# 小工具 / MIT / 2026-12-05 v0.5.0 | 三后端：`child_session`（Pro/Enterprise/LTSC；标准用户隔离；真实 SendInput/UIA/GPU/Chromium/实时预览/Take Control）、`sandbox`（AppContainer+JobObject 无头）、`hidden_desktop`（CreateDesktop，PostMessage/UIA 探针）；`backend="auto"`；25 工具；**低内存自动回收**（阈值 1536 MB 登出子会话，实测释放 +1.22 GB）；`rdpSlim` 默认开启（Host RAM 265.6→55.3 MB，-79%）；`-MinimalShell` 可选无 explorer（总子会话 RAM 599–683 MB） | 同时只允许 1 个 child session，约 1.5 GB 内存；child_session 需 Pro；几乎无社区 |
| [JeremyWangCY/win-pilot](https://github.com/JeremyWangCY/win-pilot) | ★2 / Node / MIT / 创建 2026-10-19，推送 12-21 | 默认当前桌面“后台优先”：零前台 UIA + WGC 无遮挡窗口截图；可选 **Task Desktop**（child session）+ 显式 Take over / Hand back 契约（无 10 s 自动回退）、432×300 预览窗、5 分钟空闲回收、1 s remote-yield watchdog、只读 heuristic 防远程闯入；统一 `win_pilot` 工具；浏览器 CDP（默认关） | Task Desktop 同依赖 child session（同受 Home 限制）；版本迭代极快（v0.7.2） |
| 其他 | [Flyvhidbwo/LocalRDP-MCP](https://github.com/Flyvhidbwo/LocalRDP-MCP) ★0，2026-12-22；[drscrewdriver/dsh-windows-parallel-mcp](https://github.com/drscrewdriver/dsh-windows-parallel-mcp) ★9（DSH 专用，当前会话三档：消息/UIA/显式接管） | | |

**Anode 的“Windows-MCP in the background”关键事实**（官方文档，2026-12-07 更新）：
- 环境：Windows-MCP 0.8.8（PyPI，Python 3.14.7，telemetry 关）以 `serve --transport streamable-http --host 127.0.0.1 --port 8765` 跑在 Anode 0.11.3 seat（Win11 Pro build 26200），MCP 客户端用 `{"type":"http","url":"http://127.0.0.1:8765/mcp"}` 接入；
- 起步：`uv venv --python 3.14 <temp-tool-dir>` + `uv pip install ... windows-mcp==0.8.8`；空 `config.toml`（避免 `~/.windows-mcp/config.toml` 里 auth/TLS 干扰）；`--tools ControlStatus,App,Type,Click,Screenshot,Snapshot` 只开最小工具面（说明：本机任意程序可访问该端口，且 windows-mcp 带 PowerShell 工具，建议只开需要的工具 + `--auth-key`）；
- 在 seat 中启动：`anode run start-windows-mcp.cmd`（先 `anode lease acquire`，完成后 `anode lease release`）；用 `Get-NetTCPConnection -LocalPort 8765` 确认监听进程的 `SessionId` 是 seat 而非宿主；
- 注意事项：不要用 `windows-mcp install`（登录任务会在你自己的会话里也启动一份，抢端口和指针）；Anode viewer 的 Take control 会给 seat 注入输入，windows-mcp 门控随之暂停 agent（作者标“未实测”）；Anode seat 运行的是你的账号，需要安全边界仍用 VM/Windows Sandbox；在 seat 内 UIA `Snapshot` 用了 16–26 s（4 次 `UIA_E_ELEMENTNOTAVAILABLE` 重试）；`clear:true` 对忽略 Ctrl+A 的 WinForms 文本框只删 1 个字符；PIN/Hello 登录可能需要从托盘 `Sign in…`。

### 6.2 B 类：隐藏 Win32 桌面（`CreateDesktop`）——家庭版可用，属于替代品

| 项目 | ★ / 语言 / 许可证 / 日期 | 做法与亮点 | 关键限制 |
|---|---|---|---|
| [agent-sh/agent-workspace-windows](https://github.com/agent-sh/agent-workspace-windows) | ★0 / Rust / MIT / 创建 2026-12-08，推送 12-15 | 每 workspace 一个隐藏桌面 + Job Object + 桌面内 daemon（命名管道 `\\.\pipe\agentws-<id>`）；**截图 = 每个窗口 `PrintWindow(PW_RENDERFULLCONTENT)` 按 Z 序合成**；输入 = posted 窗口消息 + UIA；Chrome/Edge 走 CDP（独立 `--user-data-dir`，DevTools 随机回环端口）；ConPTY 终端（VT 屏幕模型）；**用户屏幕上的常驻置顶镜像 Viewer 窗，P pause / R resume / S stop**；私有剪贴板（不碰系统剪贴板；应用菜单复制粘贴仍走系统剪贴板）；profiles/recipes/batches；应用白名单、live control（paused/read_only 时阻断变更工具） | WPF 在隐藏桌面默认不绘制（需启动时 `software_render=true`）；Revit 绘图区空白；**Store 应用会开到用户桌面**（只允许经典程序，按路径拒绝）；隐藏桌面无前台窗口；UIA 动作在非输入桌面约 2 s/次；终端无窗口不可截图；**不是沙盒**（同用户文件/网络）；非常新（2 周）0★；非 windows-mcp |
| [pithpusher/backdesk](https://github.com/pithpusher/backdesk) | ★1 / C# / Apache-2.0 / 创建 2026-12-01，推送 12-15；v0.4.0 预发布 | **显式声明在 Windows 11 Home 26H2 build 26300.9974 实测**；安装不需要管理员；`desktop: "hidden"` 隐藏 Win32 桌面；**`backdesk view` 打开窗口显示 agent 桌面实时帧 + 当前动作 + 活动时间线，带 Pause / Take Over / Stop**；39 工具（session/lease/app launch+attach/window list/observe/wait/click/type/keys/scroll/drag/invoke/set text/run_steps/approval grants/saved workflows）；`observe changesOnly` 只回传变化区域；批量 50 步自检；审批门（Send/Buy/Pay/Delete 等需 `approval_grant`，带次数/过期）；允许应用/读写文件夹白名单；用户在该窗口打字时 agent 暂停（2 s 静默继续，20 s 用户持续操作则 `user_active` 失败）；测试：可见桌面 100 次混合操作 0 注入键鼠事件 0 前台切换；隐藏桌面 verified | 预发布 0.4.0、单人项目、★1；输入为窗口消息/UIA（无真实光标）；非 windows-mcp；**未在 Windows 10 / Pro / Enterprise / Server 测试**；自述 Claude 真实客户端待跑；兼容范围同隐藏桌面限制 |
| [Wrumple/clippy](https://github.com/Wrumple/clippy) | ★2 / Rust / MIT / 创建 2026-12-21 | 3 MB 单 exe + helper DLL；隐藏桌面 + UIA 文本化 + OCR 兜底；自带独立浏览器 profile（Edge/Chrome/Brave/Firefox 等）；购买/发送/上传前 Yes/No 确认；敏感区域遮蔽 | **明确“You cannot see the hidden desktop”**（`clippy apps` 只列进程，live view 在 roadmap）→ 不满足预览；非沙盒 |
| [Denis-RZ/agentawake-windows-mcp](https://github.com/Denis-RZ/agentawake-windows-mcp) | ★0 / 2026-12-22 | **明确 Windows 11 Home、无需 RDP 的隐藏桌面 GUI 测试 MCP**；`desktop_launch/windows/inspect/screenshot/act/type/key/wait/reset`；保持唤醒/低电量休眠；双 agent 互审 | 面向测试；无实时预览（按次截图）；小项目 |
| [shamisen-dev/gemini-mcp-hub](https://github.com/shamisen-dev/gemini-mcp-hub) | ★3 / Go 单文件 / MIT / 2026-12-20 | 隐藏桌面 `WinSta0\GeminiSandbox` + 真 GPU Chrome；**`/live` WebSocket 高清推流 + 触屏点击/滑动接管 + 画中画侧栏**；34 工具；物理输入默认上锁；控制台仅 127.0.0.1:28791 | 重度绑定 Gemini 网页端 + 自建 Cloudflare Workers 永久隧道（公网入口，安全面复杂）；不是通用轻量方案 |
| [Blue-B/sidehand](https://github.com/Blue-B/sidehand) | ★13 / C# / **PolyForm Shield 1.0.0（非 OSI，禁止竞争产品）** / 2026-12-04 | 在当前会话中操作被遮挡窗口：UIA 文本化 + OCR + 按次 `capture` 单窗图；不动鼠标键盘；审批条 + Stop 热键；`--isolated` 实验性独立隐藏桌面；`sidehand guard` | 默认不是独立屏幕（仅已有窗口）；无连续实时屏幕；license 有竞业限制 |
| [Sensrey/Sensreys-windows-computer-use-pro](https://github.com/Sensrey/Sensreys-windows-computer-use-pro) | ★55 / Python / MIT / 2026-11-25 | **“Enhanced Windows-MCP v3.1”**：锁定 `windows-mcp==0.9.0`，`--no-control` 零锁死、纯 UIA 无物理鼠标、独立 STA 子进程、`PrintWindow` 后台抓图、原子私有剪贴板、Win11 中文词级 OCR | **不是独立屏幕**，仍操作用户当前桌面窗口；展示社区“同桌面无焦点”修补方向 |
| 其他小项目 | jeanluyac-sketch/antigravity-computer-use ★2（MIT，Virtual Display/PrintWindow/UIA/Isolated Desktop/Brave CDP）；Cjy-CN/silence-computer-use ★1（中文说明，独立桌面/影子会话）；codingmachineedge/lowlevel-computer-use-mcp ★3；Sean-official/BackgroundCU-mcp ★0；Flyvhidbwo/LocalRDP-MCP ★0 | | 均很小/不成熟，未逐一实测 |

### 6.3 C 类：虚拟显示器

- [ShikeChen01/WindowsPC-MCP](https://github.com/ShikeChen01/WindowsPC-MCP)：★3、Python、MIT、2026-05 止；用 Parsec VDD 建 1920×1080 虚拟屏，23 工具；控制 UI 显示该屏实时画面（**Pause/Resume、Join、选屏、Stop**），状态写入 `~/.windowsmcp/status.json` 供外部监控。
- **要害**：README 的 Confinement 只是“坐标边界检查 + 快捷键过滤 + 自动把新窗口移到 agent 屏”，底层仍是同一会话的共享光标/焦点（`Click/Type/Scroll/Move` 与 windows-mcp 同类），**会在你同时用电脑时互相干扰**；Anode 文档也指出“给当前会话加虚拟显示器不会带来自己的指针和焦点”。**不满足强制要求 1**。

### 6.4 D 类：微软官方 / 大厂

- **[microsoft/mxc](https://github.com/microsoft/mxc)**：★3,284、Rust、MIT；沙盒执行 SDK（`processcontainer` 默认；`windows_sandbox`、`wslc`、`microvm`、`hyperlight`、`isolation_session` 等）。
  - `IsolationSession` 可用性文档要求：Windows build ≥ 对应 Session Isolation 版本（25H2 为 **26200.9550**，2026-09-22 预览更新）**且** Windows 已在设备上启用该能力（MXC 不能启用）；创建进程需在交互式登录会话内；构建需包含该后端。
  - Issue [#1705](https://github.com/microsoft/mxc/issues/1705)（2026-11-07 创建，2 评论，open，标题 “IsolationSession: a user-visible, interactive session with input and UI Automation scoped to the agent session”）：第三方在 **Windows 11 Home 25H2 build 26200.9711** 实测 `IsolationSessionAvailable=true`，可创建窗口、`Graphics.CopyFromScreen` 截得 640×480 黑底无 shell 画面；跨进程 UIA 仅见顶层窗口及一个 Pane；文档描述输入注入仍被禁止；**缺少**：把会话桌面只读展示给调用者的可见会话、会话内合成输入与 UIA 的正式契约、显示设置/可选 shell、接管方式。
  - 本机 build 26200.9168 **低于 26200.9550**，且需 Windows 启用开关 → 当前不可用，且即使可用功能也不完整。**列入观察**。
- **[vercel-labs/agent-desktop](https://github.com/vercel-labs/agent-desktop)**：★29,418、Apache-2.0、Rust；跨平台无障碍树驱动 computer use；Windows 默认 headless（零焦点 UIA 动作）、`--headed` 才动真实指针键盘；**无 Windows 隔离桌面**（sandbox 为 macOS/Linux 容器或托管 Linux 微虚机）。
- **[trycua/cua](https://github.com/trycua/cua)**：★36,766；cua-driver 跨平台后台 GUI 自动化 + cua SDK 的沙盒（本地/macOS/Linux 容器/VM/Spaces），未提供 Windows 本机第二交互屏幕。
- **CursorTouch/Windows-MCP**：★13,147、fork 1,407、MIT、创建 2025-05-13、推送 2026-12-14；0.9.1 无隔离桌面/虚拟桌面功能；相关 issue 集中在窗口级截图（#667）、显示参数缺陷（#652）、控制门控等；无“独立桌面”PR。**上游没有可等的官方补丁**。

### 6.5 E 类：VM/网关路线可复用组件（用户后续排除 VM，仅记录）

| 需求 | 项目 | 说明 |
|---|---|---|
| stdio MCP ↔ 远程 streamable-http/SSE 桥接 | [supercorp-ai/supergateway](https://github.com/supercorp-ai/supergateway) ★3,089 MIT TS（12-19 活跃）；[sparfenyuk/mcp-proxy](https://github.com/sparfenyuk/mcp-proxy) ★2,867 MIT Python（12-21 活跃） | “把任意 MCP URL 变成命令” |
| VMware 生命周期/快照/截屏 | [ZacharyZcR/vmware-mcp](https://github.com/ZacharyZcR/vmware-mcp) ★88 Python（**API 未声明 License**） | 117 工具：REST API（vmrest）+ vmrun（电源/快照/guest 文件与进程/`vmrun_screenshot`/`vmrun_keystrokes`/共享文件夹/端口转发）+ vmcli；同类小项目：Dyspel/vmware_workstation_mcp ★7、omichelbraga/vmware-mcp ★6、rumenjordanov/vmware-sandbox-mcp ★2 |

---

## 7. 关键约束结论（回答“现有方案有能做到的吗”）

### 7.1 家庭版 + 不重装 + 不 VM + 本机 → 能做到两条强制要求的**现成方案**

**只有隐藏桌面类（B 类）同时满足两条**，其中：

| 项目 | 不影响用户 | 可预览 AI 屏幕 | 家庭版/本机/无 VM | 成熟度/限制 |
|---|---|---|---|---|
| **backdesk** | ✅ 隐藏桌面 + 窗口消息 + UIA（从不使用用户光标/键盘）；Home 实测 0 注入事件/0 前台切换 | ✅ `backdesk view` 实时帧 + 当前动作 + 时间线 + Pause/TakeOver/Stop | ✅ 安装免管理员、无需 RDP/Sandbox/Hyper-V；作者在 **Win11 Home 26H2 26300.9974** 验证（本机 25H2 26200 需实测） | ⚠️ 预发布 0.4.0、★1、单人项目；应用兼容边界；不是 windows-mcp |
| **agent-workspace-windows** | ✅ 隐藏桌面 + 私有剪贴板 + 应用白名单/门闸 | ✅ 置顶镜像 Viewer 窗（P/R/S） | ✅ 本会话隐藏桌面，无 RDP | ⚠️ ★0、2026-12-08 创建；WPF/Revit/Store 等限制；不是 windows-mcp |
| **gemini-mcp-hub** | ✅ 隐藏桌面 + 物理输入上锁 | ✅ `/live` WebSocket + 画中画 + 触屏接管 | ✅ 本机 | ⚠️ 偏 Gemini 网页整套 hub + Cloudflare 隧道，过重/安全面大 |
| agentawake / clippy / sidehand | ✅（clippy/agentawake 隐藏桌面；sidehand 后台窗口） | ❌ 无实时屏幕（按次截图或明说看不到） | ✅ | 不满足要求 2 |

**共同限制**（隐藏桌面机制的物理边界，不因项目而异）：
- 输入不是真实键鼠：只能用 UIA + `PostMessage`/`SendMessage`。可用：经典 Win32 / WinForms / 资源管理器 / 对话框 / 控制台 / Chromium、Electron（多数场景）/ UIA 标准控件；不可用或不可靠：GPU 直绘/游戏/独占全屏/Canvas、部分 WPF（默认不渲染，需 `software_render`）、Store/UWP（会开到用户桌面）、需要 Raw Input/真实指针/输入法的控件、受保护内容。
- 预览是**逐窗 `PrintWindow` 合成**（或浏览器 CDP 截图），不是物理显示器；上述不支持应用的预览也会空白/缺失。
- 不提供安全隔离（同账号、同文件、同网络）；可能有共享剪贴板、系统通知、CPU 占用等侧效应（优秀实现会处理剪贴板/单实例/通知，但不等于沙盒）。

### 7.2 做不到的部分

- **豆包级“任意软件 + 真键鼠 + 第二桌面”** 在 Windows 11 家庭版、不重装、不 VM、本机条件下**现有项目做不到**。
- 原因：child session（WTSEnableChildSessions + 回环 RDP）需要 Pro/Enterprise/Education/Server；Windows 11 Home 没有 RDP 宿主，无受支持的办法（Anode TROUBLESHOOTING 原文 “Home has no Remote Desktop host and there is no supported way around it”；微软 mxc issue #1705 也确认 “Child sessions are also not available to us on Windows 11 Home”）。RDPWrap 类非官方补丁不可靠，不推荐。
- 若愿意**就地升级到 Windows 11 专业版**（用产品密钥/版本升级，不是重装，保留文件与已装软件；需额外授权）→ **Anode** 可给真实第二会话 + viewer 预览，且官方实测能跑原版 windows-mcp；同时需接受 `anode setup` 开启 RDP 监听（`fDenyTSConnections=0`，不加防火墙规则）、PIN/Hello 需账户密码、每 PC 一个 seat、非沙盒、构建未签名等限制。BgDesk 为多 agent 替代。

---

## 8. “新 MCP”还是“基于原有 MCP 的修改”

| 方案 | 性质 | 改 windows-mcp 吗 | OpenCode 配置变化 | 工具面 |
|---|---|---|---|---|
| backdesk | **全新 MCP Server**（独立 C# exe，`backdesk mcp`） | ❌ | 新增 `backdesk` 条目（原 windows-mcp 可保留但避免同时操作桌面） | 自有 39 工具 + `backdesk view` |
| agent-workspace-windows | **全新 MCP Server**（独立 Rust exe，`agent-workspace-windows mcp`） | ❌ | 新增条目 | 自有 `workspace_*` + 镜像 Viewer |
| gemini-mcp-hub | **全新 MCP Hub**（Go 单 exe） | ❌ | 新增条目 | 34 自有工具 + `/live` |
| **M1：隐藏桌面模式** | **基于原 windows-mcp 的修改/分叉** | ✅ 改（约 1,500–3,000 行） | 仍叫 windows-mcp，参数/命令微调 | 保留原工具名/schema |
| 就地升级 Pro + Anode | **新增组件 + 原版不改**：Anode 新 MCP/CLI 管独立会话与 viewer；windows-mcp 原版在 seat 内跑 streamable-http | ❌ | 新增 Anode 管理；windows-mcp 由 stdio 改 HTTP | windows-mcp 原工具 + Anode 自有工具（可只用管理与 viewer） |
| VM + 网关（已排除） | 原版 windows-mcp 在 VM 内不改 + 外置网关/代理（可视为新 MCP 包装层） | ❌ | 改指向网关 | 原 windows-mcp 工具 |

补充：GitHub 上**没有**现成的“windows-mcp 隐藏桌面 + 预览”fork/补丁；唯一 windows-mcp 衍生增强 Sensrey 做的是同一桌面无焦点（不是独立桌面/无实时预览）。

---

## 9. 混合体设计：保留隐藏桌面运行时 + 替换为 windows-mcp 的操控

用户问题：*如果他们的 Computer Use 不如 windows-mcp 好用，可以替换核心组件为 windows-mcp 的操控吗？只保留新桌面的部分？*

**答案：可以，且这是最合理的切法。** 但“新桌面部分”必须保留两层：① 桌面隔离运行时（桌面创建/worker、窗口管理、截帧合成、输入路由、门控/租约、预览）；② 第 2 层（AI 工具接口层）才替换为 windows-mcp。**不能只保留“建桌面”那一小截**——因为 windows-mcp 自身的截图与输入原语在隐藏桌面不可用（实测 BitBlt err=5、SetCursorPos 失败），输入/截屏适配层必须一起来自隐藏桌面运行时。

### 9.1 架构

```
OpenCode ── stdio MCP ──▶ windows-mcp（改造版 controller，跑在用户默认桌面）
                            ├─ 原有工具层：Snapshot / Screenshot / Click / Type / Scroll /
                            │   Move / Shortcut / WaitFor / MultiEdit / MultiSelect / App /
                            │   DisplayInventory …（工具名与 schema 不变）
                            ├─ 隔离层新增：隔离会话管理（启动/暂停/停止/租约）、外层门控、
                            │              预览通道（本地只读窗口/网页：Pause / TakeOver / Stop）
                            ├─ 非桌面工具保持原样：PowerShell / FileSystem / Registry /
                            │                      Scrape / Notification …
                            └─ IPC（命名管道）──▶ 隐藏桌面内 worker
                                                    ├─ 窗口枚举 / UIA 树（原 tree/service.py 在 worker 里跑）
                                                    ├─ 截帧合成（PrintWindow 按 Z 序 / 浏览器 CDP）→ 交给 windows-mcp 截图接口
                                                    ├─ 输入路由：UIA Pattern → PostMessage/SendMessage
                                                    ├─ 应用启动（继承隐藏桌面）；浏览器独立 profile；拒绝 Store/UWP
                                                    └─ 私有剪贴板（不碰系统剪贴板）
```

### 9.2 windows-mcp 侧改动映射

| windows-mcp 位置 | 替换为 | 可借鉴/复用的项目逻辑 |
|---|---|---|
| `__main__.py` 启动入口 | `--isolation hidden`：controller 用 ctypes `CreateProcessW`（`STARTUPINFOW.lpDesktop`；Python `subprocess` 不暴露 lpDesktop）拉起 worker，命名管道桥接 | backdesk 的 `host/agent` 拆分（C#）；agent-workspace 的桌面内 daemon + 命名管道 |
| `desktop/screenshot.py`（已有 `_ScreenshotBackend` 注册表 + `capture()` 自动链） | 新增 `_HiddenDesktopBackend`：枚举本桌面可见顶层窗口，`PrintWindow(PW_RENDERFULLCONTENT)` 按 Z 序合成画布；失败显式报错，**不得回退到用户桌面** | agent-workspace-windows 的截图合成 |
| `desktop/service.py` 高层输入（`click`/`type`/`scroll`/`drag`/`move`/`shortcut`/`multi_select`/`multi_edit`，38 处全局输入引用）与 `uia/core.py` | 抽出输入适配器：UIA patterns 优先 → `PostMessage`（`WM_LBUTTONDOWN/UP`、`WM_MOUSEMOVE`、`WM_MOUSEWHEEL`、`WM_CHAR/WM_KEYDOWN`、`WM_SETTEXT`/`EM_REPLACESEL`）；原 `uia` 注入仅保留给正常模式 | backdesk 的“按程序/操作类型分流”实测表（Chromium/Electron/资源管理器/经典对话框可走消息；其余在隐藏桌面下直接报不支持）；agent-workspace 的虚拟指针/消息输入 |
| `_paste_text`（L1173）/ `Clipboard` | 隐藏模式禁用系统剪贴板，改私有剪贴板 + `EM_REPLACESEL`/`WM_CHAR`/UIA ValuePattern/DevTools `insertText` | agent-workspace 私有剪贴板 |
| `control*.py` | 隐藏模式关闭低级钩子门控；controller 侧提供 Pause/Resume/Stop（每步前检查门闸、全局停止热键挂在默认桌面进程） | backdesk 的 session/lease/pause；agent-workspace 的 live control |
| `App` 工具（`launch_app`/`switch_app`/`bring_window_to_top`） | worker 内启动；Chrome/Edge 加独立 `--user-data-dir`；Store/UWP 与单实例应用落回用户桌面时返回明确错误，绝不静默落回 | backdesk 的 layer 归属/窗口收拢；agent-workspace 的 profile 启动 |
| 预览 | controller 提供本地只读窗口/网页（1–5 fps 合成帧 + 动作记录 + Pause/TakeOver/Stop），与工具层解耦 | backdesk `view`（Apache-2.0）或 agent-workspace 镜像窗（MIT） |
| `Snapshot` 标注、`WaitFor`、label 解析、输入回读 | **保留原 windows-mcp 代码**，底层窗口树/坐标/像素换成 worker 数据 | —— |
| 其他模块（`tree/`、`tools/` 大部分、`powershell/`、`filesystem/` 等） | worker 内或原样执行；`DisplayInventory` 在 worker 取显示器/虚拟桌面尺寸 | —— |

许可证：windows-mcp MIT；agent-workspace-windows MIT（保留版权声明）；backdesk Apache-2.0（保留 LICENSE/NOTICE）。均可合法借用/移植代码或作为外部引擎调用。

### 9.3 两种落地形态

- **形态 A（推荐长期）**：在 windows-mcp 新增 `isolation/` 子包，用 Python 实现桌面运行时（借鉴/移植截帧合成与输入路由逻辑），改动集中在少量 hook 点 → 自包含，上游升级 rebase 面小。
- **形态 B（最快 POC）**：把 backdesk / agent-workspace 的隐藏桌面引擎当作**外部“桌面驱动”进程**（复用其启动、捕获、输入路由、viewer），windows-mcp fork 只做“工具层 → 驱动 ops”的翻译（`Screenshot/Snapshot/Click/Type/...` 映射到其 observe/click/type 等操作）。开发量最小，但要同时维护两个上游版本。

### 9.4 收益与代价（诚实说明）

- **会保留的“windows-mcp 好用”**：工具名/schema（已有提示词与技能不重写）、`Snapshot` 标注与 label 点击体验、`WaitFor`、输入后回读校验、`MultiEdit`/`MultiSelect`、统一错误语义、非桌面工具（Shell/FileSystem/Scrape 等）照旧。
- **换不回来的**：这些“好用”中有一部分本质来自 windows-mcp 在**输入桌面**上的原生输入与 DXGI 截图。搬到隐藏桌面后：
  - 不支持应用仍不支持（GPU 直绘/游戏/Canvas、部分 WPF、Store/UWP、需要真实指针/输入法的控件）；
  - 预览与 `Snapshot` 对这类应用会空白/缺失；
  - 隐藏桌面 UIA 更慢（同类项目实测单次动作约 2 s）；`Snapshot` 可能慢很多，需要超时与降级预算；
  - 无真实键鼠：拖拽/菜单等复杂交互更易失败，必须如实返回“不支持”，不能默默降级去动用户桌面。
- **工作量**：POC 1–2 周（隐藏桌面 worker + 合成截图 + windows-mcp 工具驱动 Notepad/WinForms/Edge + 预览窗），生产化 3–6 周（估算）。

---

## 10. 待决策事项与建议路线

### 10.1 按优先级

1. **想最快验证两条硬要求、不改任何现有东西**：
   - 安装并试 **backdesk**（Apache-2.0，免管理员；新增 MCP，不动 windows-mcp）：设 `"desktop": "hidden"`，开 `backdesk view`；
   - 验收：驱动记事本/Edge/WinForms 类程序点击输入时，① 你的鼠标键盘/前台窗口不动；② 预览窗实时看到 AI 桌面画面；③ 能 Pause/Stop；再测你最常用的 2–3 个软件是否可用。
   - 注意：预发布单人项目，先用非敏感任务；它有 allowedApps/readableFolders 约束可用来限权。
2. **接受换 MCP 工具面** → 直接用 backdesk / agent-workspace-windows 作为正式方案（或等 clippy 等补 live view）。
3. **必须保留 windows-mcp 工具面** → 做 **M1 / 混合体**（先做 POC 判定，再决定 fork 维护）。
4. **要真键鼠/任意软件/豆包级保真** → 就地升级 Pro + Anode（不重装、不 VM，需授权）；或改变“不做 VM”的限制。
5. **暂不投入**：microsoft/mxc `IsolationSession`（build 门槛 26200.9550 未达、功能缺可见会话/输入/UIA/接管）。

### 10.2 明确未做与假设

- 本会话**没有**安装/启动上述任何第三方项目，没有改 windows-mcp、OpenCode 配置、系统设置、VM 或代理；临时探针与下载的 README 副本均已清理。
- 结论基于**源码阅读 + 一次临时探针实测 + 项目 README/官方文档/Issue**；未在真实机器上运行 backdesk / agent-workspace-windows / Anode 等（受“先分析不改”约束）。
- windows-mcp 的 0.9.1 行为未在 Anode seat 中复测（Anode 官方实测为 0.8.8，更新说明未复测）；本机为 Win11 Home 25H2 26200，而 backdesk 自述测试机为 Win11 Home 26H2 26300，兼容需实测。

---

## 11. 参考来源（2026-12-22 访问）

**测试环境引用（已脱敏）**
- windows-mcp 0.9.1 安装目录源码：`uv tool` 环境下的 `site-packages\windows_mcp\`
- OpenCode 配置：用户主目录下的 `opencode.json`（本项目不读取、不修改）
- 本机 relay：调研时存在，已从公开文档中脱敏（非本项目组件）
- 临时探针：`CreateDesktopW` + `CreateProcessW(lpDesktop)` + ctypes GDI/`PrintWindow`/`SetCursorPos`（已删除）

**上游与文档**
- CursorTouch/Windows-MCP：https://github.com/CursorTouch/Windows-MCP （MIT，0.9.1）
- Anode：https://github.com/skulitom/Anode （MIT）
  - Windows-MCP in the background：https://skulitom.github.io/Anode/compare/windows-mcp-in-the-background/
  - SECURITY（setup 改什么）：https://github.com/skulitom/Anode/blob/main/docs/SECURITY.md
  - COMPARISON：https://github.com/skulitom/Anode/blob/main/docs/COMPARISON.md
  - TROUBLESHOOTING（Home 不支持）：https://github.com/skulitom/Anode/blob/main/docs/TROUBLESHOOTING.md
- BgDesk：https://github.com/enwong93-sketch/background-computer-use （MIT）
- dsh-virtual-desktop：https://github.com/Jackson-118/dsh-virtual-desktop （MIT）
- hybrid-computer-use：https://github.com/HLenu/hybrid-computer-use （MIT）
- win-pilot：https://github.com/JeremyWangCY/win-pilot （MIT）
- agent-workspace-windows：https://github.com/agent-sh/agent-workspace-windows （MIT）
- backdesk：https://github.com/pithpusher/backdesk （Apache-2.0）
- clippy：https://github.com/Wrumple/clippy （MIT）
- agentawake-windows-mcp：https://github.com/Denis-RZ/agentawake-windows-mcp
- gemini-mcp-hub：https://github.com/shamisen-dev/gemini-mcp-hub （MIT）
- sidehand：https://github.com/Blue-B/sidehand （PolyForm Shield 1.0.0）
- Sensreys-windows-computer-use-pro：https://github.com/Sensrey/Sensreys-windows-computer-use-pro （MIT）
- WindowsPC-MCP：https://github.com/ShikeChen01/WindowsPC-MCP （MIT）
- microsoft/mxc：https://github.com/microsoft/mxc （MIT）
  - IsolationSession issue #1705：https://github.com/microsoft/mxc/issues/1705
  - availability 文档：https://github.com/microsoft/mxc/blob/main/docs/backends/isolation-session/availability.md
- vercel-labs/agent-desktop：https://github.com/vercel-labs/agent-desktop （Apache-2.0）
- trycua/cua：https://github.com/trycua/cua
- supergateway：https://github.com/supercorp-ai/supergateway （MIT）；mcp-proxy：https://github.com/sparfenyuk/mcp-proxy （MIT）
- vmware-mcp：https://github.com/ZacharyZcR/vmware-mcp （API 未声明 License）
- Microsoft child sessions 文档：https://learn.microsoft.com/en-us/windows/win32/termserv/child-sessions
- Microsoft `WTSEnableChildSessions`：https://learn.microsoft.com/en-us/windows/win32/api/wtsapi32/nf-wtsapi32-wtsenablechildsessions
