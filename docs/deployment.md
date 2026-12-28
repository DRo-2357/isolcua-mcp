# 部署指南：从 MCP 到 MttVDD 虚拟显示器（以 OpenCode 为例）

本文给出把 IsolCUA（`isolcua-mcp`）从源码部署到本机 Windows、可选安装
Virtual-Display-Driver（MttVDD）虚拟显示器、并在 **OpenCode** 中以**项目级**
MCP Server 方式接入的完整链路，以及端到端验收清单与故障排查。

> 约束速览：
> - 开发/默认使用项目级虚拟环境（`uv sync` 生成 `.venv`）与项目级 `opencode.json`；
>   也支持可选的用户级 OpenCode 全局配置：服务本体仍在项目目录，全局配置通过绝对路径调用
>   `<repo>\.venv\Scripts\isolcua-mcp.exe serve` 并固定 `cwd`/`WMIS_RUNTIME_DIR`（见 §4.2）。
>   **不做 `uv tool` 全局安装、不写系统 PATH**；唯一例外是用户**一次性手动**以管理员 PowerShell 安装的受限 VDD 设备 helper（见 §3.3：`C:\Program Files\IsolCUA\vdd-helper\`、计划任务 `IsolCUA VDD Device Helper`、仅当前用户可访问的命名管道、白名单只允许开关指定 VDD PnP 实例）。
> - MttVDD 驱动由**用户手动下载签名版并以管理员/UAC 安装**；本项目不打包驱动、
>   不自动安装驱动、运行时不自动提权/弹 UAC、不修改 Test Signing / Secure Boot。
> - 虚拟显示器只在 Route 3 需要时挂载（默认 `WMIS_VDD_LIFECYCLE=monitor`），并在最后一个 VDD 会话释放/监控退出/服务停止/崩溃恢复时按 **还原迁移窗口 → detach 显示拓扑 → 禁用 VDD PnP 设备** 的顺序清理（设备门控默认 `WMIS_VDD_DEVICE_GATE=auto`，需先一次性安装 §3.3 的受限 helper 才能禁用设备；未安装时退回 `topology-fallback` 并在状态暴露 hint，此时只 detach 拓扑，`Win+P` 仍可能复活虚拟显示器）。
> - 提权边界：MCP 服务本体、监控进程与 `.venv` 始终以当前普通用户运行，绝不自我提权、绝不执行用户可写目录中的提权代码；只有管理员目录中一次性安装的受限 helper 以最高权限运行且只响应白名单命令。
> - `WMIS_VDD_MODE=off` 可完全跳过虚拟桌面路径，只使用路线 2 窗口共享。

---

## 1. 环境要求

| 项目 | 要求 |
|---|---|
| 操作系统 | Windows 11 家庭版或专业版（当前实测基线：Windows 11 家庭版 Build 26200） |
| 交互会话 | 当前账号必须是**交互式桌面会话**（能打开窗口/系统托盘），不要用服务会话或无头 RDP 会话 |
| Python | `>= 3.14` |
| `uv` | 用于管理项目 `.venv` 与 `uv.lock` |
| Git | 克隆/升级仓库 |
| 浏览器（可选） | Microsoft Edge，用于路线 3/2 的真实浏览器冒烟与 `test_vdd_full_display.py` |
| MttVDD 驱动（仅路线 3） | 用户手动安装的签名版 Virtual-Display-Driver（MttVDD）；不装驱动仍可使用路线 1/2 |
| 磁盘/网络 | 可创建项目目录与 `.venv`；可选访问 PyPI 与 GitHub Releases；本地预览/控制仅绑定 `127.0.0.1` |

检查版本（PowerShell）：

```powershell
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding = [System.Text.Encoding]::UTF8
python --version
uv --version
git --version
```

确认是交互式会话：能正常看到桌面、任务栏和系统托盘，且 `explorer.exe` 运行在当前用户会话中。

---

## 2. 获取代码与项目级虚拟环境

```powershell
git clone <repository-url> isolcua-mcp
Set-Location isolcua-mcp
uv sync
```

- `uv sync` 只创建/更新当前目录下的 `.venv` 与 `uv.lock` 依赖，不安装全局命令、不改全局 PATH。
- 可选自检（不启动真实桌面窗口时可以只跑单元测试）：

```powershell
uv run pytest -q tests/unit tests/test_smoke.py
uv run pytest -q          # 完整测试（需要 VDD/Edge 的集成测试会自动判断并跳过或运行）
```

- 常用命令（均在项目目录内执行）：

```powershell
uv run isolcua-mcp doctor            # 环境诊断（只读；不改显示拓扑）
uv run isolcua-mcp doctor --probe    # 可选：隐藏桌面探针，写 .runtime/probe.png
uv run isolcua-mcp serve             # 手动启动 MCP stdio server（OpenCode 会自动拉起）
```

---

## 3. MttVDD 虚拟显示器驱动部署（仅路线 3 需要；用户手动操作）

> 路线 2（`ShareWindow` 窗口级共享，PrintWindow）**不需要驱动**。只有路线 3
> `VirtualDesktop`（整屏共享、同应用独立弹窗可点、被遮挡仍持续出帧、按需挂载）
> 需要签名版 MttVDD 驱动。没有驱动时 `VirtualDesktop` 会返回明确的
> `VDD_UNAVAILABLE`，不会静默抓主屏或回退。

### 3.1 下载与安装（管理员/UAC，由用户手动完成）

1. 打开上游 [Virtual-Display-Driver Releases](https://github.com/VirtualDrivers/Virtual-Display-Driver/releases)，
   下载稳定 **Release**（实测基线为 `26.12.3` 发行线，驱动版本 `26.12.3.103`；实际以 Releases 页面最新签名为准）。
   x64 机器常见资产：
   - `VirtualDriverControl-2.0.1-x64.exe`：官方安装器/控制面板（带签名）；
   - `VirtualDisplayDriver-x64.Driver.Only.zip`：仅驱动包（`MttVDD.cat`、`MttVDD.dll`、`MttVDD.inf`、`vdd_settings.xml`）；
   - ARM64 机器选对应的 `VirtualDisplayDriver-ARM64.Driver.Only.zip`。
2. 按下面**任选一条路线**安装。本项目**不会**代替你安装、不会自动提权、不会关闭驱动签名强制；所有安装命令都在
   你自己的**管理员 PowerShell**中执行（UAC 由你确认）。

#### 路线 A：`VirtualDriverControl` / 官方安装器（推荐新手）

1. 直接运行 `VirtualDriverControl-2.0.1-x64.exe`（若提示缺少 `VCRUNTIME140.dll`，先安装 Microsoft Visual C++
   Redistributable x64），在 **Display driver lifecycle** 中执行 **Download & install** 并按向导授予管理员权限（UAC）。
2. 在应用界面/托盘中设置虚拟显示器**数量 = 1**、分辨率 **1920×1080**、刷新率 **60 Hz**、缩放 **100%**；不需要额外常驻服务
   （除非你主动保留控制面板）。
3. 在“设备管理器 → 显示适配器”确认出现 `Virtual Display Driver`；随后按下方**路线 B 第 4、5 步**配置 Windows 显示设置并验证设备身份（两条路线通用）。

#### 路线 B：`Driver.Only` 手动安装（本机实测路线，无安装器入口）

1. 解压 `VirtualDisplayDriver-x64.Driver.Only.zip`，把其中全部文件复制到固定目录 `C:\VirtualDisplayDriver\`。
   注意：**zip 归档本身没有 Authenticode 签名**（`Get-AuthenticodeSignature` 对 zip 可能显示 `UnknownError` 属正常），
   签名在包内 `MttVDD.cat` 与 `MttVDD.dll` 上，先校验再安装：

   ```powershell
   Get-AuthenticodeSignature C:\VirtualDisplayDriver\MttVDD.cat, C:\VirtualDisplayDriver\MttVDD.dll |
     Select-Object Path, Status, @{n='Signer';e={$_.SignerCertificate.Subject}}
   # 两项 Status 均应为 Valid（实测签名者：SignPath Foundation）
   ```

2. （可选）按需编辑 `C:\VirtualDisplayDriver\vdd_settings.xml`：`<monitors><count>1</count></monitors>` 控制虚拟屏数量，
   `<resolutions><resolution>` 列表包含所需分辨率/刷新率（默认自带 `1920×1080@60`）；修改后需重启设备才生效。
   不使用 `VirtualDriverControl` 时该 XML 就是驱动配置源。
3. 以**管理员身份**打开 PowerShell，安装驱动。上游同时支持在设备管理器“添加过时硬件 → 显示适配器 → 从磁盘安装”
   指向 `C:\VirtualDisplayDriver\MttVDD.inf`；命令行实测路线如下（`26.12.3` Driver.Only 验证）：

   ```powershell
   # 注册并安装驱动包（也可用上游社区脚本使用的 Nefcon：nefconw.exe --install-driver --inf-path ...）
   pnputil /add-driver C:\VirtualDisplayDriver\MttVDD.inf /install
   pnputil /scan-devices

   # 确认 Display 类下只有一个 Virtual Display Driver(ROOT\DISPLAY\*)；
   # 安装重试可能产生重复节点（如 ROOT\DISPLAY\0001），此时只保留一个：
   pnputil /enum-devices /class Display
   pnputil /remove-device 'ROOT\DISPLAY\0001'   # 仅当输出中确实存在该重复节点时执行
   pnputil /restart-device 'ROOT\DISPLAY\0000'
   ```

4. 在 Windows“设置 → 系统 → 显示”中让虚拟屏进入活动拓扑（可执行 Win+P → 扩展，或命令行等价
   `DisplaySwitch.exe /extend`）：
   - 物理屏（如 `\\.\DISPLAY1`）保持为**主显示器**；
   - 虚拟屏设为**扩展这些显示器**、**非主屏**、与物理屏**不重叠**（推荐位于物理屏右侧，如 `2560,0`）；
   - 若驱动默认与物理屏重叠，请先手动调整为扩展排列；`probe_virtual_display` 会拒绝主屏/重叠/过小的虚拟屏。
5. 验证设备身份（普通 PowerShell 即可）：

   ```powershell
   Get-PnpDevice -Class Display -PresentOnly |
     Where-Object { $_.InstanceId -like 'ROOT\DISPLAY\*' } |
     Select-Object InstanceId, FriendlyName, Status, Problem
   (Get-PnpDeviceProperty -InstanceId 'ROOT\DISPLAY\0000' -KeyName 'DEVPKEY_Device_HardwareIds').Data
   ```

   正常应只有一条 `ROOT\DISPLAY\0000`、`FriendlyName="Virtual Display Driver"`、`Status="OK"`、`Problem=0`，
   硬件 ID 为 `Root\MttVDD`。若 `FriendlyName` 为空或状态为 Stopped，执行
   `pnputil /restart-device 'ROOT\DISPLAY\0000'` 后再查。

> 日常使用时无需手动开关虚拟显示器：`WMIS_VDD_LIFECYCLE=monitor`（默认）会在 IsolCUA 监控
> 启动时通过 Windows 显示拓扑 API（`SetDisplayConfig`，**非管理员**）自动把 MttVDD 目标挂载为
> 1920×1080 非主屏扩展，并在监控退出/停止/崩溃恢复时移除。若希望保留驱动常驻显示不
> 改拓扑，可设 `WMIS_VDD_LIFECYCLE=always`。安装 §3.3 的受限 helper 后，空闲时设备会被有意禁用，
> 此时虚拟屏从设备管理器/显示设置中消失属正常（见 §3.2、§3.3）。

### 3.2 验证驱动与部署

> 下面的 `vdd.available=true` 等检查针对**刚安装驱动、尚未安装 §3.3 受限 helper** 的阶段（此时设备保持启用，
> 虚拟屏可通过 `DisplaySwitch.exe /extend` / Win+P → 扩展加入拓扑）。安装 helper 之后空闲期设备会被有意禁用，
> `vdd.available=false` 属预期，应以 `vdd.device_gate.disabled=true` 为准。

```powershell
uv run isolcua-mcp doctor
```

确认输出 JSON 中：

- `vdd.available=true`（当前活动拓扑里存在安全虚拟显示器；若监控尚未运行且 VDD 被按需移除，或已安装 §3.3 helper 且当前空闲（设备被有意禁用），可能为 `false` 属正常，见下）；
- `vdd.selected.device`（例如 `\\.\DISPLAY5`）、`vdd.selected.rect`（`1920×1080` 非主屏、不与物理屏重叠）；
- `vdd.lifecycle_mode="monitor"`、`vdd.attach_supported=true`、`vdd.detach_supported=true`；
- `vdd.lifecycle.attached` 反映当前活动拓扑是否挂载了 VDD；
- `wgc.available=true`（`windows-capture` 已随 `uv sync` 安装且可用）。

可选的可恢复拓扑探测（会临时移除/重新挂载 VDD 并**恢复原状态**，仅在需要验证拓扑 API 时使用）：

```powershell
uv run isolcua-mcp doctor --vdd-attach-probe
```

输出中 `vdd_attach_probe.was_attached` 为原状态，`attach_ok`/`detach_ok` 均为 `true`，且探测后恢复到原状态（同时恢复探测前的设备启用状态：`was_device_enabled` / `restored_device_enabled` / `device_restore_ok`）。

可选隐藏桌面探针（与 VDD 无关）：

```powershell
uv run isolcua-mcp doctor --probe
```

### 3.3 VDD 设备门控（受限 helper，推荐一次性安装）

**为什么需要**：MttVDD 驱动只要 PnP 设备 `ROOT\DISPLAY\0000`（`Virtual Display Driver`）处于启用状态，就会至少枚举 1 个虚拟显示器（驱动加载设置时把 count<1 强制回 1，命名管道也没有 unplug 命令）。仅用 `SetDisplayConfig` 把虚拟屏从当前活动拓扑移除，无法阻止用户按 `Win+P → 扩展` 或重启后 Windows 把仍然存在的虚拟屏重新加入拓扑。IsolCUA 的 device gate 在空闲时**禁用该 PnP 设备**，Route 3 需要时再启用，彻底消除 `Win+P` 复活与重启恢复。

**前置条件**：
- Windows 11 交互式用户会话（能操作桌面/计划任务），已按 §3.1 安装并配置好签名版 MttVDD 驱动（`ROOT\DISPLAY\0000` / `Virtual Display Driver` 正常在线，且为非主屏扩展虚拟屏）；
- 项目目录已执行 `uv sync`；PowerShell 5.1（`powershell.exe`）可用；当前用户属于本地 `Administrators` 组（安装时通过 UAC 提权，日常运行与 IsolCUA 服务不需要管理员）；
- 建议关闭正在运行的 IsolCUA VDD 会话后安装/升级 helper。helper 相关文件：
  - `scripts\install-vdd-device-helper.ps1`：一次性管理员安装/升级脚本；
  - `scripts\vdd-helper.ps1`：运行在受保护目录中的受限管道服务（安装脚本会复制到 `C:\Program Files\IsolCUA\vdd-helper\`）；
  - `scripts\uninstall-vdd-device-helper.ps1`：只读 `-Status` 检查与卸载脚本。

**一次性安装步骤（用户手动，管理员 PowerShell；仅安装这一步需要 UAC）**：

1. 确认 VDD 设备唯一且身份正确（只读检查）：

   ```powershell
   Get-PnpDevice -Class Display -PresentOnly |
     Where-Object { $_.InstanceId -like 'ROOT\DISPLAY\*' -or $_.FriendlyName -eq 'Virtual Display Driver' } |
     Select-Object InstanceId, FriendlyName, Status, Class, Problem
   ```

   正常应只返回一条 `ROOT\DISPLAY\0000` / `Virtual Display Driver`。如果系统里有多个类似显示设备，安装时用 `-InstanceId 'ROOT\DISPLAY\0000'` 显式指定（脚本仍会再次校验身份）。

2. 以**管理员身份**打开 PowerShell（右键“终端/PowerShell → 以管理员身份运行”），在项目根目录执行（`<repo>` 替换为你的项目路径）：

   ```powershell
   Set-Location <repo>
   powershell -ExecutionPolicy Bypass -File scripts\install-vdd-device-helper.ps1
   # 可选参数：-InstanceId 'ROOT\DISPLAY\0000' 显式选择设备；-NoStart 只安装不立即启动
   ```

3. 安装脚本会：
   - 在 `Get-PnpDevice -Class Display` 中确认唯一的 `Virtual Display Driver`（`ROOT\DISPLAY\*`，并校验 Display 类 GUID、设备描述与 `Root\MttVDD` 硬件 ID）；
   - 复制 `scripts\vdd-helper.ps1` 到 `C:\Program Files\IsolCUA\vdd-helper\`，写入只读白名单 `allowed-devices.json`（仅该 InstanceId），并设置 ACL（禁用继承）：目录 `Administrators`/`SYSTEM` 完全控制、`Users` 只读执行；两个文件为 Admin/SYSTEM 完全控制 + Users 只读（普通用户不能改写 helper 或白名单，避免提权后门；升级时若发现旧文件 ACL 损坏会先 `takeown`/`icacls /reset` 修复并自检当前用户可读）；不写 PATH；
   - 注册计划任务 `IsolCUA VDD Device Helper`（当前用户、交互登录、最高权限 `RunLevel Highest`、登录自启、失败重启 3 次/每分钟、不设执行时限），动作只运行受保护目录中的 `vdd-helper.ps1`（`powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File ...`）；不注册系统服务；
   - 启动 helper 并自检，输出 JSON：`installed`、`task_registered`/`task_state`、`ping`、`device_status`、`whitelist` 与 `acl`。成功标准：退出码 0、`task_state="Running"`、`ping.ok=true`、`device_status.ok=true` 且 `identity_ok=true`。

4. **让 MCP 接管设备**：若安装时 MCP/OpenCode 已在运行，请重启 MCP 会话（或下一次 `uv run isolcua-mcp serve` 启动时），其启动 `reconcile_startup()` 会执行一次 `VirtualDevice:disable`，使空闲 VDD 设备进入 `Disabled`。安装脚本本身不会假设 MCP 已重启。

5. 安装后验证（无需管理员）：

   ```powershell
   # 只读检查任务 / 管道 / 白名单 / 设备状态
   powershell -ExecutionPolicy Bypass -File scripts\uninstall-vdd-device-helper.ps1 -Status

   # doctor 应显示 gate_mode=helper、helper_online=true、helper_installed=true
   uv run isolcua-mcp doctor
   ```

   重点确认 `vdd.device_gate`：`gate_mode="helper"`、`helper_online=true`、`disabled=true`、`problem=22`、`last_action="disable:ok"`、`last_error=""`；`vdd.attached=false`。

6. 空闲回归验收：确保无 VDD 会话，按 `Win+P` 切到“扩展”/“复制”（或运行 `DisplaySwitch.exe /extend`）→ 显示设置、`Win32_DesktopMonitor`/`DisplayInventory` 仍只有 1 块物理屏，鼠标不能滑出主屏右缘，`ROOT\DISPLAY\0000` 保持 Disabled（`Problem=CM_PROB_DISABLED`/22）。再执行一次 `uv run isolcua-mcp doctor --vdd-attach-probe`：输出中 `was_attached=false`、`attach_ok=true`、`detach_ok=true`、`was_device_enabled=false`、`restored_device_enabled=false`、`device_restore_ok=true`，探测结束后设备仍为 Disabled、仅 1 块物理屏。

7. Route 3 正流程验收：`VirtualDesktop(action='request', scope='interact')` → 用户批准 → `doctor`/`IsolationStatus.vdd.device_gate` 显示 `enabled=true`、`status="OK"`，虚拟屏出现（注意：每次重新启用设备后 Windows 可能分配新的显示编号，如 `\\.\DISPLAY6`/`DISPLAY7`，IsolCUA 会自动重建 `vdd_config/target`，不要在其他脚本里写死 `DISPLAY5`）→ `Screenshot(target='vdd')` 成功 → `release` 或监控「收回虚拟桌面」→ 窗口还原、拓扑 detach、设备重新 `disabled=true`；再次 `Win+P → 扩展` 仍只单屏。重启 Windows 后重复第 5、6 步：helper 计划任务应随登录自动 `Running`，设备保持 Disabled，Route 3 仍可再次启用并 attach。

**自动化 / Agent 会话中触发提权（可选）**：

- 人手操作直接以管理员身份打开 PowerShell 运行上面的安装命令即可。
- 若当前 shell 是**普通用户**（例如 OpenCode 里的 AI Agent 自己调用 `shell`），可以让脚本通过 UAC 提权，但**必须由用户在 UAC 弹窗中点“是”**，
  Agent 不能也不应自行批准或绕过 UAC。做法：在**不提交**的本地目录（如 `.runtime\`）放一个包装脚本，由 `Start-Process -Verb RunAs` 启动它；
  不要直接把 `-Verb RunAs` 与 `-RedirectStandardOutput`/`-RedirectStandardError` 组合使用（参数集冲突，会报
  `Parameter set cannot be resolved using the specified named parameter`），改由包装脚本把输出和退出码写入临时文件。
- 包装脚本示例（`<repo>\.runtime\elevated-run.ps1`，仅本地会话临时使用，`.runtime/` 已被 `.gitignore` 忽略）：

  ```powershell
  param(
      [Parameter(Mandatory = $true)][string]$Script,
      [Parameter(Mandatory = $true)][string]$OutFile,
      [Parameter(Mandatory = $true)][string]$ExitFile,
      [string]$Arguments = ''
  )
  $ErrorActionPreference = 'Continue'
  try {
      if ($Arguments) {
          $argList = $Arguments.Split(' ')
          & $Script @argList *> $OutFile
      } else {
          & $Script *> $OutFile
      }
      $code = if ($null -ne $LASTEXITCODE) { [int]$LASTEXITCODE } else { 0 }
  } catch {
      $_ | Out-String | Add-Content -LiteralPath $OutFile -Encoding UTF8
      $code = 1
  }
  Set-Content -LiteralPath $ExitFile -Value $code -Encoding ASCII
  exit $code
  ```

- 普通 PowerShell 中调用（在项目根目录执行；UAC 弹窗需用户确认）：

  ```powershell
  $repo = (Resolve-Path '.').Path
  $wrapper = Join-Path $repo '.runtime\elevated-run.ps1'
  $script = Join-Path $repo 'scripts\install-vdd-device-helper.ps1'
  $out = Join-Path $env:TEMP 'isolcua-vdd-install-out.txt'
  $exitFile = Join-Path $env:TEMP 'isolcua-vdd-install-exit.txt'
  Remove-Item -LiteralPath $out, $exitFile -Force -ErrorAction SilentlyContinue
  $arguments = "-NoProfile -ExecutionPolicy Bypass -File `"$wrapper`" -Script `"$script`" -OutFile `"$out`" -ExitFile `"$exitFile`""
  try {
      $p = Start-Process -FilePath 'powershell.exe' -ArgumentList $arguments -Verb RunAs -PassThru -Wait -ErrorAction Stop
      "process_exit=$($p.ExitCode)"
  } catch {
      "ELEVATION_FAILED: $($_.Exception.Message)"   # 用户在 UAC 点“否”/取消时走到这里
  }
  if (Test-Path $exitFile) { "script_exit=" + (Get-Content -LiteralPath $exitFile -Raw).Trim() }
  if (Test-Path $out) { Get-Content -LiteralPath $out -Raw -Encoding UTF8 }
  ```

- 成功标准与手动安装相同：`process_exit=0`、`script_exit=0`、输出 JSON 中 `task_state="Running"`、`ping.ok=true`、
  `device_status.ok=true` 且 `identity_ok=true`。`.runtime/` 与 `%TEMP%` 下的包装/输出文件属于本地会话产物，不要提交到公开仓库。
  卸载脚本同样可通过该包装方式提权执行（需要参数时用 `-Arguments '-KeepDisabled'`）。

**helper 权限与协议**：
- 命名管道 DACL 仅当前用户 SID（ReadWrite）+ `SYSTEM`/`Administrators`（FullControl），无 Everyone/Anonymous 授权；服务端用 `GetNamedPipeClientProcessId` + 进程令牌 SID 校验客户端必须是同一当前用户的本机进程，拒绝远程/未知客户端；
- 单行 JSON 协议 `{"version":1,"cmd":"ping|status|enable|disable"}`；无任意 PowerShell/路径/参数；每次 enable/disable 先校验白名单 InstanceId、`ROOT\DISPLAY\` 前缀、Display 类 GUID、`Virtual Display Driver` 设备描述与 `Root\MttVDD` 硬件 ID，再走 CfgMgr32 原生 `CM_Enable_DevNode`/`CM_Disable_DevNode` 并轮询回读 `CM_Get_DevNode_Status`；CfgMgr32 查询极快（毫秒级），不依赖缓慢的 `Get-PnpDevice` 轮询；
- 日志写受保护目录 `C:\Program Files\IsolCUA\vdd-helper\logs\helper.log`（>1MB 轮转 `.1`），只记录命令/结果/错误，无 token。

**门控行为（`WMIS_VDD_DEVICE_GATE`）**：
- `auto`（默认）：helper 在线则启用设备门控；未安装/不可达时退回旧行为（仅拓扑），`IsolationStatus.vdd.device_gate` / `VirtualDesktop(status|list)` 暴露 `gate_mode="topology-fallback"`、`helper_online=false`、`hint`（含安装脚本路径），`doctor` 还会用只读 PowerShell/注册表/CfgMgr32 路径显示当前设备状态；
- `helper`：强制要求 helper，缺失时 `VirtualDesktop(request)` 以 `VDD_UNAVAILABLE` 失败并附 `details.device_gate` 与安装提示；
- `topology` / `off`：不探测也不操作设备（旧行为，`Win+P` 仍可能复活）；`WMIS_VDD_LIFECYCLE=always` 或非托管（`monitor=off`/`vdd_mode=off`）同样不动设备；
- 启用路径：`request` 前 `ensure_enabled`（默认超时 `WMIS_VDD_DEVICE_ENABLE_TIMEOUT=10` 秒，等到设备 `Status=OK` 且子显示器枚举就绪，`WMIS_VDD_DEVICE_REQUIRE_CHILD=true`）→ 处理启用后 Windows 自动激活 VDD（校验物理屏布局未变、probe safe）与目标 ID/LUID 变化（`_dynamic_vdd_config` 重建并写回新 `vdd_config/target`）→ `SetDisplayConfig` attach 校验；任一步失败回滚拓扑并 best-effort 禁用本次启用的设备，返回 `VDD_UNAVAILABLE` + `details.lifecycle/device_gate`；
- 禁用路径严格顺序：**迁移窗口还原（`release_all`）→ 拓扑 detach 校验通过 → 禁用设备**；detach 失败/物理布局校验失败不禁用；`restore_failed` 或 `.runtime/vdd-journal.json` 存在未还原失败条目时不 detach/不禁用（保留 VDD 与设备启用可重试；启动 reconcile 也不静默处理）；`destroy`/`stop`/`shutdown`/托盘退出/监控进程退出看门狗/request 被拒清理都收敛到同一生命周期；
- 可观测：`IsolationStatus.vdd.device_gate`（字段 `configured_mode/gate_mode/fallback/helper_online/helper_installed/helper_version/instance_id/friendly/status/problem/disabled/enabled/child_monitor_present/readonly_status/last_action/last_error/hint`）、`virtual_desktop.vdd.device_gate`、`doctor` 的 `vdd.device_gate`、`controller.log` 中 `VirtualDevice:enable|disable source=... ok=... changed=... duration_ms=...` / `VirtualDevice:gate mode=topology-fallback ...`；`isolcua-mcp shutdown --json` 等待 `vdd_attached=false` 且（helper 门控生效时）`device.disabled=true`，payload 含 `device` 摘要。

**只读检查与卸载**：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\uninstall-vdd-device-helper.ps1 -Status
# 管理员 PowerShell：默认先把白名单设备恢复 Enabled，再停任务/结束 helper 进程/删除任务与目录
powershell -ExecutionPolicy Bypass -File scripts\uninstall-vdd-device-helper.ps1
# 如确实希望卸载后保持禁用：加 -KeepDisabled
```

卸载脚本默认先通过 helper（或管理员会话中再次校验身份后的 `Enable-PnpDevice`）把设备恢复启用，避免卸载驱动前留下不可用设备；卸载后 `WMIS_VDD_DEVICE_GATE=auto` 会自动回到 `topology-fallback`。

**升级与排障速查**：
- **升级 helper**：重新以管理员 PowerShell 运行一次 `scripts\install-vdd-device-helper.ps1` 即可；脚本会先停止旧任务/旧 helper 进程，重新写入白名单与受保护脚本，并重新注册计划任务（已有合法配置会保留/重建）。升级后同样重启一次 MCP 让 `reconcile_startup` 重新接管设备。
- **安装失败 `Access denied` / 旧文件无法覆盖 / 文件不可读**：确认使用的是包含 ACL 修复的最新安装脚本；重新以管理员 PowerShell 运行安装脚本（会先将旧文件 `takeown` 并 `icacls /reset` 后重新精确授权并自检文件可读）。也可用管理员 `icacls "C:\Program Files\IsolCUA\vdd-helper"` 检查目录/文件 ACL 应仅包含 Administrators/SYSTEM 完全控制与 Users 只读执行。
- **任务运行但管道无响应 / `ping.ok=false` / 任务结果 1**：先运行 `uninstall-vdd-device-helper.ps1 -Status` 查看 `task_state` 与 `helper_process_count`；查看受保护日志 `C:\Program Files\IsolCUA\vdd-helper\logs\helper.log`（无日志时通常是旧版脚本在 PowerShell 5.1 下参数默认路径问题，重新运行最新安装脚本覆盖即可）；必要时管理员执行 `Stop-ScheduledTask`/`Start-ScheduledTask "IsolCUA VDD Device Helper"`。helper 必须从受保护目录运行，不要把 `vdd-helper.ps1` 复制到用户可写目录手工启动。
- **`device_not_found` / `device_identity_mismatch` / `identity_ok=false`**：设备未安装、被卸载/重装后 InstanceId 变化，或驱动不是 `Virtual Display Driver`（`Root\MttVDD`）。重新运行安装脚本探测白名单，或用 `-InstanceId` 显式指定；脚本/helper 运行时会再次校验 `ROOT\DISPLAY\*`、Display 类 GUID、设备描述与硬件 ID，不会误操作其他显示设备。
- **`device_gate.gate_mode="topology-fallback"` / `hint` 提示安装**：helper 未安装、任务未启动或管道不可达，`WMIS_VDD_DEVICE_GATE=auto` 退回旧的仅拓扑生命周期（`VirtualDesktop` 仍可用，但空闲时 `Win+P` 仍可能复活 VDD）。安装/启动 helper 后重启 MCP；需要强制要求 helper 时可设 `WMIS_VDD_DEVICE_GATE=helper`（缺失时 `VirtualDesktop(request)` 返回 `VDD_UNAVAILABLE` + 安装提示）。
- **`disabled=false`（空闲时设备仍启用）**：确认 `gate_mode="helper"`、`helper_online=true`，并且 MCP 已在安装后重启（启动 `reconcile_startup` 会禁用空闲设备）；然后确认当前没有活动/待审批的 VDD 会话（最后一个会话释放后应出现 `VirtualDevice:disable`）。若仍启用，检查是否有其他程序/用户手动 `Enable-PnpDevice` 启用了设备。
- **`restore_failed` / 窗口无法还原**：按设计 VDD 保持挂载、设备保持启用且 `.runtime/vdd-journal.json` 保留（启动 reconcile 与 monitor 退出兜底都不会 detach/禁用）；先关闭阻塞窗口/恢复应用响应，再在监控或 `VirtualDesktop(action='release')` 中重试，成功后才恢复 `disabled=true`。
- **`WMIS_VDD_DEVICE_GATE=topology` / `WMIS_VDD_LIFECYCLE=always`**：不探测/不操作设备，空闲时设备可能仍启用；这是旧行为兼容开关，不是故障。

### 3.4 卸载 / 回滚

1. 先把 `WMIS_VDD_MODE=off`（或项目级 `opencode.json` 中设置 `"WMIS_VDD_MODE": "off"`），
   只用路线 2 `ShareWindow`，确认 MCP 功能正常；
2. 如安装了设备 helper，先运行 `scripts\uninstall-vdd-device-helper.ps1`（默认恢复设备 Enabled 并删除计划任务/目录）；
3. 卸载 Virtual Display Driver：
   - `VirtualDriverControl` / 官方安装器安装的：用其卸载入口，或 Windows“设置 → 应用”/设备管理器卸载；
   - `Driver.Only` 手动安装的（无安装器卸载项）：在**管理员 PowerShell** 中查询发布名并删除驱动包，再视需要删除
     `C:\VirtualDisplayDriver` 目录（`oemNN.inf` 以 `pnputil /enum-drivers` 输出为准，不要照抄示例编号）：

     ```powershell
     pnputil /enum-drivers | Select-String -Pattern 'mttvdd' -Context 3,3
     pnputil /delete-driver oemNN.inf /uninstall /force
     Remove-Item -LiteralPath C:\VirtualDisplayDriver -Recurse -Force -ErrorAction SilentlyContinue
     ```
4. 删除 `.runtime/vdd-topology.json`（可选，监控下次启动会按新拓扑重建）；
5. 本项目不会写系统显示策略；若 Windows 显示排列残留虚拟屏位置，在“设置 → 显示”里重新排列物理屏即可。

---

## 4. OpenCode MCP 配置（项目级 / 可选用户级全局，以 OpenCode 为例）

### 4.1 项目级配置（默认开发配置）

在项目根目录的 `opencode.json` 中使用如下项目级配置（仓库自带同款，可直接复制/对照）：

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "servers": {
      "isolcua": {
        "type": "local",
        "command": ["uv", "run", "isolcua-mcp", "serve"],
        "cwd": ".",
        "codemode": false,
        "environment": {
          "PYTHONUTF8": "1",
          "WMIS_LOG_LEVEL": "INFO",
          "WMIS_PREVIEW_FPS": "10",
          "WMIS_PREVIEW_MIN_FPS": "1",
          "WMIS_PREVIEW_GRACE_MS": "400",
          "WMIS_PREVIEW_JPEG_QUALITY": "70",
          "WMIS_BROWSER_CDP": "auto",
          "WMIS_PREVIEW_RESOLUTION": "1080p",
          "WMIS_MONITOR": "on",
          "WMIS_MONITOR_DEBUG": "0",
          "WMIS_CONTROL_CONSENT_SECONDS": "10",
          "WMIS_SHARED_CONSENT_SECONDS": "10",
          "WMIS_SHARED_YIELD_IDLE_MS": "500",
          "WMIS_VDD_MODE": "prefer",
          "WMIS_VDD_LIFECYCLE": "monitor",
          "WMIS_VDD_DEVICE_GATE": "auto"
        },
        "timeout": {
          "startup": 34000,
          "catalog": 30000
        }
      }
    }
  }
}
```

说明：

- `command` 使用项目 `.venv` 中的 `uv run isolcua-mcp serve`，`cwd: "."` 指当前项目根目录；项目级同名条目优先于用户级全局配置，适合本地开发。
- 关键变量：
  - `WMIS_MONITOR=on`：监控窗口/托盘随隔离桌面会话、共享桌面或虚拟桌面VDD 请求自动拉起；设为 `off` 时不启动监控（路线 3 虚拟桌面VDD按需挂载也不会发生，`VirtualDesktop` 会明确报 `VDD_UNAVAILABLE`）。
  - `WMIS_PREVIEW_FPS=10`、`WMIS_PREVIEW_RESOLUTION=1080p`：预览上限与分辨率框（工具栏可切 30/10/5、1080p/720p/480p）。
  - `WMIS_CONTROL_CONSENT_SECONDS=10`、`WMIS_SHARED_CONSENT_SECONDS=10`：隔离桌面控制申请 / 共享桌面或虚拟桌面VDD权限申请的同意倒计时（到期且未被拒绝自动同意；AI 不能自行批准）。
  - `WMIS_VDD_MODE`：`prefer`（默认；`VirtualDesktop` 在 VDD+WGC 可用时走路线 3，不可用时明确报错并提示路线 2）/ `off`（禁用路线 3，`ShareWindow` 路线 2 始终可用）/ `require`（同 prefer 的显式严格语义，不可用报 `VDD_UNAVAILABLE`）。
  - `WMIS_VDD_LIFECYCLE`：`monitor`（默认；Route 3 需要时挂载 VDD，退出/停止/崩溃/最后会话释放移除）、`always`（旧行为，不改拓扑、不操作设备，驱动常驻显示）、`visible`（仅监控窗口可见且未最小化时挂载）。
  - `WMIS_VDD_DEVICE_GATE`：`auto`（默认；受限 helper 在线则空闲禁用 VDD PnP 设备、Route 3 前启用，未安装则 `topology-fallback` + hint）、`helper`（强制要求 helper，缺失报 `VDD_UNAVAILABLE` + 安装提示）、`topology`/`off`（旧行为，不探测/不操作设备）；`WMIS_VDD_DEVICE_ENABLE_TIMEOUT=10`（启用就绪超时秒）、`WMIS_VDD_DEVICE_REQUIRE_CHILD=true`（是否等待子显示器枚举启动）。
- 修改 `opencode.json` 或升级代码后，需要**重启 MCP**：在 OpenCode 中重启当前会话/重新打开 OpenCode（或重新加载 MCP servers），使新配置和新代码生效。
- 启动验证：在 OpenCode 中打开本项目后，工具列表应出现 `isolcua` 提供的 **18 个工具**（含 `ShareWindow` 与 `VirtualDesktop`）。
  - 先调 `IsolationControl(action='start')` 启动隐藏桌面（监控窗口自动弹出，此时 VDD 按 `monitor` 策略挂载）；或直接调 `ShareWindow(action='list')` / `VirtualDesktop(action='list')`（会自动唤起监控）。
  - 调 `IsolationStatus` 查看：
    - `state`、`control`、`preview`、`capabilities.virtual_desktop=true`；
    - `vdd.lifecycle_mode`、`vdd.attached`、`vdd.attach_supported`、`vdd.detach_supported`、`vdd.last_error`、`vdd.topology_snapshot`、`vdd.device_gate`（`gate_mode/helper_online/helper_installed/disabled/enabled/status/hint` 等）；
    - `virtual_desktop.pending_request/approval/sessions` 与 `shared.pending_request/approval/sessions`（`sessions[].moved_windows` 含 `window_id/title`，`returned_windows/returned_window_ids` 记录已单窗返还的窗口）。
- 首次路径选择：
  - 路线 1 隔离桌面：`IsolationControl(action='start')` + 桌面工具（`Screenshot/Snapshot/Click/...`）。
  - 路线 2 共享桌面：`ShareWindow(action='list')` → `ShareWindow(action='start', window_id=..., scope='observe'|'interact', placement='keep')` → `target="shared:<share_id>"`。`placement='auto'|'virtual'` 会明确报错并提示改用 `VirtualDesktop`。
  - 路线 3 虚拟桌面VDD：`VirtualDesktop(action='request', scope='observe'|'interact', window_id=可选)` → 监控窗口“允许使用虚拟桌面 / 拒绝虚拟桌面”（初始权限需用户批准/10 秒倒计时，点击后立即显示“正在共享…”，失败显示错误条）→ `target="vdd"`。批准后整个虚拟桌面是授权 AI 工作区：VDD 上所有非 shell 窗口（含其他进程）均可观察和接收 posted 输入，且可直接 `VirtualDesktop(action='launch', executable|name|folder_path, args, cwd, wait_timeout, session_id)` 在空 VDD 内开窗（先隐藏→放置 VDD→`SW_SHOWNOACTIVATE`，`flash_observed` 如实标注；Job 仅失败清理，不设 kill-on-close，Explorer 不杀进程）；`VirtualDesktop(action='attach_window', window_id=...)` 免二次确认即时迁入任意用户窗口（最小化/隐藏窗口直接还原到 VDD，原位置/状态记录 journal 并在释放/收回时还原）；`minimize_window`/`maximize_window`/`restore_window`/`close_window` 操作 VDD 窗口；`release`/监控「收回虚拟桌面」/`shutdown`：立即 detach 虚拟屏 + 收回权限，迁移窗口还原原 placement/rect，**AI launch 的窗口/进程不主动关闭、随 Windows 落到物理桌面**；还原失败保留 `restore_failed` 会话/journal 可重试（HTTP/工具返回 `VDD_RESTORE_FAILED` + `details`）。输入：`Click(target='vdd', hold_ms=...)`（长按先按下再发送带 MK_* 的移动，避免 Chromium 因物理指针不在虚拟屏产生即时 `WM_MOUSELEAVE` 取消网页长按计时器，如 B 站一键三连）、`Move(target='vdd', drag=True, from_loc=..., loc=..., button='left'|'middle'|'right', steps=..., hold_ms=..., duration_ms=...)`、`Type(target='vdd', mode='insert'|'char', interval_ms=...)`、`Shortcut(target='vdd', action='press'|'down'|'up', repeat=..., hold_ms=..., loc=...|label=...|window_id=...)`、`Clipboard(target='vdd', mode='get'|'set'|'paste', use_system_clipboard=False)`；`use_system_clipboard=True` 仅在 `mode='paste'` 显式 opt-in 时临时保存/写入/恢复系统剪贴板**文本**（非文本格式不保留，恢复失败返回 `restored=false` 告警）。
  - 运维/自主退出：`uv run isolcua-mcp shutdown --json`（等价托盘「退出」，stop 后 monitor/worker 退出、VDD detach、窗口还原、journal 清除；**不终止 `isolcua-mcp serve` 进程**；`--no-wait` 立即返回，`--timeout` 秒；退出码 0/1/2/3；`serve --no-preview` 返回 `CONTROL_UNAVAILABLE` 退出码 2）；再次调用返回 `already_stopped=true`。
  - 监控窗口“画面路线”固定三项按顺序 `隔离桌面 / 共享桌面 / 虚拟桌面VDD`（不可用置灰；用户手动选择不被 AI 活动抢走，当前路线失效按固定优先级回退）；`窗口` 下拉仅在隔离桌面/共享桌面显示并跟随 AI 当前操作窗口，`虚拟桌面VDD` 模式隐藏整个窗口 label+dropdown。
  - 若 `WMIS_VDD_MODE=prefer` 且 VDD 不可用：`VirtualDesktop` 返回 `VDD_UNAVAILABLE`（不抓主屏）；`WMIS_VDD_MODE=off` 时只使用路线 2。

### 4.2 可选的用户级 OpenCode 全局配置

在其它项目目录也使用 IsolCUA 时，可把 `isolcua` 条目加入**用户级**全局配置
（Windows 通常为 `%USERPROFILE%\.config\opencode\opencode.json`，修改前先备份），同时保持
**服务本体与 `.venv` 仍在项目目录**。与现有绝对路径本地 MCP（如 `windows-mcp.exe`、`argus.exe`）
风格一致，不要通过 shell 拼接路径：

```json
{
  "mcp": {
    "servers": {
      "isolcua": {
        "type": "local",
        "command": [
          "<repo>\\.venv\\Scripts\\isolcua-mcp.exe",
          "serve"
        ],
        "cwd": "<repo>",
        "codemode": false,
        "environment": {
          "PYTHONUTF8": "1",
          "WMIS_RUNTIME_DIR": "<repo>\\.runtime",
          "WMIS_LOG_LEVEL": "INFO",
          "WMIS_PREVIEW_FPS": "10",
          "WMIS_PREVIEW_MIN_FPS": "1",
          "WMIS_PREVIEW_GRACE_MS": "400",
          "WMIS_PREVIEW_JPEG_QUALITY": "70",
          "WMIS_BROWSER_CDP": "auto",
          "WMIS_PREVIEW_RESOLUTION": "1080p",
          "WMIS_MONITOR": "on",
          "WMIS_MONITOR_DEBUG": "0",
          "WMIS_CONTROL_CONSENT_SECONDS": "10",
          "WMIS_SHARED_CONSENT_SECONDS": "10",
          "WMIS_SHARED_YIELD_IDLE_MS": "500",
          "WMIS_VDD_MODE": "prefer",
          "WMIS_VDD_LIFECYCLE": "monitor",
          "WMIS_VDD_DEVICE_GATE": "auto"
        },
        "timeout": {
          "startup": 34000,
          "catalog": 30000
        }
      }
    }
  }
}
```

说明：

- 将 `<repo>` 替换为本机项目绝对路径（保留 JSON 字符串中的 `\\` 转义）；**不要把本机绝对路径提交到公开仓库**。
- 必须设置绝对 `cwd` 与 `WMIS_RUNTIME_DIR`（推荐沿用项目 `.runtime`，保持日志、`vdd-topology.json` 与预览状态一致）；若省略，默认 `.runtime` 会随 OpenCode 当前项目目录漂移。
- 项目 `.venv` 为可编辑安装（`.pth` 指向 `src`），修改项目代码后重新加载/重启 MCP 即可生效，无需重新安装。
- **优先级**：项目级 `opencode.json` 中的同名 `isolcua` 条目会覆盖全局配置；因此验收全局条目请在项目目录外测试，或临时移开项目级配置（验证后恢复）。项目级配置保留为仓库开发示例，全局条目主要服务其它目录；不要让两套配置共用同一 runtime 同时运行多个实例。
- 升级/回滚：恢复全局 `opencode.json` 备份即可回退；服务本体与项目 `.venv` 不受影响。

---

## 5. 端到端部署验收清单（Checklist）

- [ ] `uv run pytest -q` 全绿（无 VDD/Edge 的环境对应集成测试会跳过）。
- [ ] `uv build` 成功生成 sdist/wheel。
- [ ] 驱动安装与身份（`Driver.Only` 路线）：`Get-AuthenticodeSignature C:\VirtualDisplayDriver\MttVDD.cat, C:\VirtualDisplayDriver\MttVDD.dll` 两项均 `Valid`；`Get-PnpDevice -Class Display -PresentOnly` 中 `ROOT\DISPLAY\*` 只有一条 `Virtual Display Driver`、`Status="OK"`、`Problem=0`、`HardwareID` 含 `Root\MttVDD`；如已安装 §3.3 helper，空闲时设备为 Disabled/Problem 22 属预期。
- [ ] `uv run isolcua-mcp doctor --probe` 输出正常（`vdd.available`/`vdd.lifecycle_mode="monitor"`/`vdd.device_gate`/`wgc.available=true`；可选 `--vdd-attach-probe` 验证可恢复挂载/移除且探测后设备启用状态恢复原状）。
- [ ] VDD 设备门控（已安装受限 helper）：`uninstall-vdd-device-helper.ps1 -Status` 显示 `task_registered=true`、`ping.ok=true`、`device_status.ok=true`；空闲且无 VDD 会话时 `Get-PnpDevice -InstanceId 'ROOT\DISPLAY\0000'` 为 Disabled/`Problem=CM_PROB_DISABLED`，`Win+P → 扩展/复制` 后显示设置与 `Win32_DesktopMonitor`/`DisplayInventory` 仍只有 1 块物理屏、鼠标不能滑出主屏右缘；`IsolationStatus.vdd.device_gate.gate_mode="helper"` 且 `disabled=true`。Route 3 请求→批准→设备启用并出现 1920×1080 虚拟屏→释放→窗口还原、拓扑 detach、设备重新禁用→再次 `Win+P → 扩展` 仍只有 1 块屏；异常路径（强杀 `isolcua-mcp` 后重启 reconcile、杀监控进程、`shutdown`）后同样设备禁用；禁用态重启 Windows 不出现第二块屏，Route 3 仍可再次启用；`WMIS_VDD_DEVICE_GATE=topology` 或 helper 停止时 `auto` 退化可观测（`topology-fallback` + hint）；`restore_failed` 时 VDD 保持挂载/设备启用不 detach/不禁用。
- [ ] 窗口交接增强：同 PID 两窗迁入 → 监控工具栏「返还窗口」下拉选择并点「返还所选窗口」或 AI `VirtualDesktop(action='detach_window', window_id=...)` → 仅该窗口回物理桌面、会话保持 active、同 PID 另一窗继续留在 VDD、返还的窗口不被自动重新采纳/不触发 `WINDOW_YIELDED` 且 `returned_windows` 记录；`attach_window` 显式重新迁入后标记清除；AI `launch` 的窗口或本就在 VDD 的窗口单窗返还报 `UNSUPPORTED_INTERACTION`；`request(window_ids=[...])` 一次批准迁入多窗（逐窗失败不阻断其他窗口）、`attach_window(window_ids=[...])` 与 `detach_window(window_ids=[...])` 批量返回逐窗结果；旧单 `window_id` 返回格式保持兼容。
- [ ] 未启动监控时：`IsolationStatus.vdd.attached=false`，`Get-CimInstance Win32_DesktopMonitor` 或显示设置中不应出现被挂载的虚拟显示器（物理屏布局/分辨率不变；鼠标不能滑入虚拟桌面）。
  - 快速查看显示拓扑（PowerShell）：

    ```powershell
    Get-CimInstance -Namespace root\wmi -ClassName WmiMonitorID |
      Select-Object InstanceName, UserFriendlyName, Active
    ```

- [ ] 启动监控（`IsolationControl(action='start')` 或 `VirtualDesktop(action='request')` 自动拉起）后：`IsolationStatus.vdd.attached=true`，虚拟显示器自动出现为 1920×1080 非主屏（1920×1080 且非主屏/不与物理屏重叠）。
- [ ] 路线 3 真实流程（Edge）：`VirtualDesktop(action='request', scope='interact', window_id=<Edge 窗口>)` → 监控点击“允许使用虚拟桌面”（或倒计时）→ 日志 `.runtime/logs/controller.log` 记录 `VirtualDesktop:approve ... source=user_click|auto_countdown ... stages=...` → `Screenshot(target='vdd')` 为 1920×1080 整屏 → `Snapshot(target='vdd')` 标注并点击应用内弹窗/菜单（如收藏夹 College → 上海海事大学）→ 弹窗出现在整屏画面且可点 → `VirtualDesktop(action='release')` 还原窗口到原显示器/原 rect 且 `.runtime/vdd-journal.json` 清除。
- [ ] 监控三路线 UI：VDD 会话活跃时监控实时显示整屏 WGC 帧（不空白、帧率 > 0），状态为 `虚拟桌面VDD：…` 而非“正在启动虚拟桌面…”；`画面路线` 固定三项按顺序 `隔离桌面 / 共享桌面 / 虚拟桌面VDD`，VDD 时“窗口”label+下拉隐藏；隔离桌面/共享桌面时显示窗口下拉并跟随 AI 当前活动窗口；用户手动选择的路线不被 AI 其他路线操作抢走，当前路线失效按固定优先级回退。
- [ ] 托盘「退出」/`IsolationControl(action='stop')`：先还原全部共享桌面/虚拟桌面VDD窗口，再从显示拓扑移除 VDD（鼠标不能滑入），物理屏布局不变；重新启动监控后 VDD 再次出现。
- [ ] 收回语义（BUG-02/04）：VDD 会话活跃（含锚定 Edge 迁入）时监控点击「收回虚拟桌面」或 `VirtualDesktop(action='release')` → `VirtualDesktop(action='status')` 显示 `sessions=[]`、`approval.session.state="released"`/`release_reason="revoked"`、`vdd.attached=false`、`.runtime/vdd-journal.json` 不存在；迁入窗口回到原显示器/原 rect（≤2px）；隔离桌面仍在运行时监控窗口保留但 VDD 已 detach；故障注入（restore 返回失败）时会话保留 `state="restore_failed"`、journal 保留 `phase="restore_failed"`、工具报 `VDD_RESTORE_FAILED` / HTTP `revoke_vdd` 409 + `details`、监控错误条显示且「收回」按钮保留可重试，重试成功后清除。
- [ ] VDD 直接开窗（BUG-03/R6）：空 VDD `VirtualDesktop(action='launch', executable=notepad.exe)` 或 `folder_path=<目录>` → 返回 `windows`/`launched_pids`/`stages`/`flash_observed`；启动前后枚举物理主屏可见顶层窗口集合无新增（若应用/Explorer 无法避免闪现则 `flash_observed=true` 如实记录并在文档/结果说明）；窗口仅出现在虚拟屏，`Screenshot/Snapshot(target='vdd')` 可见；`VirtualDesktop(status)` 含 `launched_windows`/`launched_pids`；收回后 launched 窗口/进程未被主动关闭并随 Windows 落到物理桌面，迁入窗口仍恢复原位置，journal 清除，`vdd.attached=false`。
- [ ] 输入引擎（R1–R5/BUG-01/05/06/07/08）：`Click(target='vdd')` 左/右/中单击、双击（消息序列 `DOWN→UP→DBLCLK→UP`，无多余 down）、`hold_ms` 长按期间监控逻辑指针 `down=true`；`Move(target='vdd', drag=True, button='left'|'middle'|'right', ...)` 分段拖动且监控 AI 指针逐点跟随，跨顶层窗口/越界/空白区在按下前拒绝；Notepad 三行验收：清空→`Type(mode='insert', '你好，我是isolcua')`（`verified=readback`、`caret_after=[12,12]`）→Enter→`Type(mode='insert', '这里是直接键入测试')`→Enter→`Type(mode='char', 'abcd')` 后用 `Em`/回读确认三行严格为 `你好，我是isolcua` / `这里是直接键入测试` / `abcd`，`WM_SETTEXT` 不再用于 VDD 直接键入；`Shortcut(target='vdd', method='auto'|'thread_state'|'posted')` 实测记录：`method='posted'` 保留旧行为（fixture 实测处理 posted 消息时 `GetKeyState` control/shift/alt 均为 false，posted `Ctrl+A` 在 Notepad/EDIT 被当作普通字符 `a` 插入）；`method='auto'`（默认）/显式 `thread_state` 在已授权 VDD 目标线程内瞬态 `AttachThreadInput + SetFocus + SetKeyboardState + SendMessageTimeout`，fixture/真实 Notepad RichEditD2DPT 的 `Ctrl+A` 全选生效（fixture 事件 `control=true`、Notepad 选区 `[0,3]`），经典 Win32 EDIT 以同步 `EM_SETSEL` 回读补充（`text_select_all_fallback/verified`）；安全拒绝 shell/自身进程/同线程/目标或同进程前台/最近物理输入（`WINDOW_YIELDED`）；仅影响 `GetKeyState`，`GetAsyncKeyState`/Raw Input/DirectInput/游戏不可靠，绝不物理兜底；`Clipboard(target='vdd')` 默认私有粘贴多行/中文/emoji 且系统剪贴板哨兵不变，`use_system_clipboard=True` 显式 opt-in 粘贴后原系统剪贴板文本被恢复（失败路径同样恢复并报告 `restored=false` 告警）；Win11 Explorer 桌面菜单打开返回 `limitations` 说明（Edge 右键菜单保持支持）。
- [ ] CLI 自主退出：真实 serve + VDD 会话（迁移窗口）→ `uv run isolcua-mcp shutdown --json` 退出码 0、`ok=true`、`state=stopped`、`vdd_sessions=0`、`vdd_attached=false`、`monitor_running=false`；进程表无 monitor/worker/capture_helper 残留、`isolcua-mcp serve` 仍存活；VDD detach、物理屏布局不变、迁移窗口还原、journal 清除；再次调用幂等 `already_stopped=true`；`serve --no-preview` 返回退出码 2 `CONTROL_UNAVAILABLE`。
- [ ] VDD 应用快捷键（`Shortcut(target='vdd', method='auto'|'thread_state'|'posted')`）：fixture/Notepad `RichEditD2DPT`/标准 EDIT 的 `Ctrl+A` 全选（真实 fixture 事件 `GetKeyState(control)=true`，Notepad 选区 `[0,3]`，经典 EDIT `EM_SETSEL` 回读补充）且 `method='posted'` 对照 `GetKeyState=false`；真实 Edge（当前用户 Bilibili 与隔离 Edge profile）`Ctrl+L/T/W/F`、`Ctrl+Shift+T`、`Alt+Left`、`F5`、`F11`、`Ctrl+S`（“另存为”出现后关闭、无新文件）生效；每项 `foreground`/系统剪贴板序号不变，光标不被产品代码移动；异常场景（未授权/shell/自身进程/同线程/目标前台/最近物理输入/`action='down'/'up'` + `thread_state`）返回明确错误；Qt/微信等自绘应用边界如实记录（posted `Type` 可写输入框但 `unverified`，`Ctrl+Enter` 默认 auto 被当 Enter 发送而非换行，显式 `thread_state` 可能因无法建立瞬态焦点而 `UNSUPPORTED_INTERACTION`）；release 后 journal 清空、迁移窗口布局恢复、无残留会话；`uv run pytest -q`、`doctor --probe`、`uv build` 与脱敏检查通过。
- [ ] VDD 预览 30fps：VDD 1920×1080@60Hz + Edge/Bilibili 动态视频，监控上限设 30 fps，分别选择 1080p / 720p / 480p，各采样约 10 s：`MonitorWindow.stream_metrics()` / 监控端实际统计的 received、new_picture、painted（以及 decoded）10 s 平均均 ≥28 fps，received/painted 帧间隔 p95 ≤40 ms，`decoder.dropped` 基本为 0；切 10 fps / 5 fps 后实际约 10 / 5 fps；静态页面只收到 `unchanged=true` 保活帧（持续约 30 fps received），new_picture 仅来自真实 WGC 新帧（通常 0）、不重复绘制保活帧，画面保持/“画面未更新”语义正确；release 后窗口还原、journal 清空、VDD detach 且设备禁用。若动态视频下 B-WP0 原始 WGC（`minimum_update_interval_ms=None`）10 s 平均 <30 fps 则不要宣称 30fps（软件无法补帧，不改后端/驱动/拓扑/主屏）。
- [ ] 路线 2（`WMIS_VDD_MODE=off` 或 `ShareWindow(... placement='keep')`）回归：窗口级 `PrintWindow` + posted 输入正常，集成测试 `tests/integration/test_shared_window.py` 通过。
- [ ] OpenCode 项目级配置生效：工具列表含 `VirtualDesktop`/`ShareWindow`；监控窗口中文文案与审批按钮/错误条正常显示。

---

## 6. 故障排查

| 现象 | 排查与处理 |
|---|---|
| `vdd.available=false` / `reason=no_virtual_display` | 若已安装 §3.3 helper 且 `vdd.device_gate.disabled=true`、无活动 VDD 会话，这是空闲禁用设备的正常状态（Route 3 请求会自动启用设备并 attach）。否则检查驱动是否未安装/未签名/设备管理器报错、或 VDD 被按需移除（监控未运行属正常）。确认 `vdd.supported`/`detach_supported`；必要时按 §3.1 重新安装驱动，再运行 `doctor --vdd-attach-probe`。 |
| 虚拟显示器数量为 0 / 列表里看不到 | 已安装 §3.3 helper 且处于空闲态（设备 `Disabled`/`Problem=22`）时属正常，发起 Route 3 请求后设备会被启用并出现 1920×1080 虚拟屏。驱动处于启用态仍看不到时：`VirtualDriverControl` 路线检查数量=1；`Driver.Only` 路线检查 `C:\VirtualDisplayDriver\vdd_settings.xml` 中 `<count>1</count>` 与分辨率列表并重启设备；并确认 Windows 显示设置已“扩展这些显示器”。 |
| `Driver.Only` 安装后设备异常（`FriendlyName` 为空 / `Stopped` / 出现多个 `ROOT\DISPLAY\*`） | 在管理员 PowerShell 运行 `pnputil /enum-devices /class Display`：只保留一个 `Virtual Display Driver` 节点；重复节点（安装重试产生的如 `ROOT\DISPLAY\0001`）用 `pnputil /remove-device '<InstanceId>'` 删除，再执行 `pnputil /restart-device 'ROOT\DISPLAY\0000'` 与 `DisplaySwitch.exe /extend`（详见 §3.1 路线 B）。若 FriendlyName 一直为空，确认设备硬件 ID 为 `Root\MttVDD` 且 `MttVDD.cat`/`MttVDD.dll` 签名有效。 |
| `overlaps_other_display` / `is_primary` / `too_small` | 虚拟屏必须非主屏、与物理屏不重叠、分辨率 ≥ 640×480（推荐 1920×1080）。在 Windows 显示设置里拖动虚拟屏到物理屏右侧（如 `2560,0`）并把物理屏设为主屏。 |
| `VDD_UNAVAILABLE` 提示 WGC 不可用 | 重新执行 `uv sync` 安装 `windows-capture`；确认 Python 3.14 项目 `.venv` 完整；仍失败时可用 `WMIS_VDD_MODE=off` 走路线 2。 |
| `VDD_UNAVAILABLE` 提示 attach 失败 | 查看 `.runtime/vdd-topology.json` 的 `last_error`、`details.device_gate` 与 `.runtime/logs/controller.log`；确认没有其他程序改动显示拓扑；确认当前是交互式桌面会话且非远程无头会话；不要用管理员强改系统显示策略。 |
| `VDD_UNAVAILABLE` 提示 VDD device helper 不可用 / `device_gate.gate_mode="topology-fallback"` | 尚未一次性安装 helper（管理员 PowerShell 运行 `scripts\install-vdd-device-helper.ps1`）、任务未运行或管道路径被安全软件拦截。先用 `scripts\uninstall-vdd-device-helper.ps1 -Status` 检查 `task_registered`/`ping`/`device_status`，再运行 `uv run isolcua-mcp doctor` 查看 `vdd.device_gate` 与 `hint`；helper 日志在 `C:\Program Files\IsolCUA\vdd-helper\logs\helper.log`。若 `WMIS_VDD_DEVICE_GATE=auto` 只是回退旧行为，`VirtualDesktop` 仍可用但 `Win+P` 可能复活 VDD；需要彻底禁用时安装 helper 或把门控设为 `helper` 以强制报错。 |
| helper 在线但 `device_not_found`/`identity_ok=false`/`device_identity_mismatch` | helper 只会操作安装时白名单中的唯一 `ROOT\DISPLAY\*` 的 `Virtual Display Driver`，且运行时会重新校验 Display 类 GUID、设备描述与 `Root\MttVDD` 硬件 ID。确认 MttVDD 驱动仍正常安装且设备未换成其他虚拟显示驱动；必要时卸载 helper 后重新运行安装脚本以重新探测白名单。 |
| 监控窗口没有弹出 | 检查 `WMIS_MONITOR=on`、当前会话为交互式桌面、托盘是否已有监控图标（窗口 X 只隐藏到托盘）；看 `.runtime/logs/monitor-<port>.log` 与 `PreviewServer` stderr；若 `pythonw.exe` 异常可检查 `.venv\Scripts\pythonw.exe` 是否存在。 |
| 点击“允许使用虚拟桌面/允许共享”看起来没反应 | 监控 UI 点击后会立即禁用按钮并显示“正在共享…”/“正在准备共享…”；`/api/control` 记录 `received/finished/latency_ms`，审批记录 `source=user_click` 或 `auto_countdown`。若失败，工具栏红色错误条会保留错误信息（例如 WGC 建链失败），可按错误提示修复后让 AI 重新发起申请。 |
| 端口/令牌错误 | 预览服务只绑定 `127.0.0.1`；`preview-url.txt` 位于 `.runtime/`，含临时 token；不要将端口暴露到公网。若端口被占用可设置 `WMIS_PREVIEW_PORT`（或让默认随机端口分配）。 |
| 驱动未签名/测试签名/安全启动 | 本项目和 `doctor` 不会修改 Test Signing/Secure Boot 或驱动签名策略；请安装官方签名版本或改用路线 2。 |
| 权限/杀软/防火墙 | 日常运行不需要管理员权限；只有手动安装驱动（§3.1）与一次性安装/卸载受限 VDD 设备 helper（§3.3）需要管理员/UAC，且均由用户确认。不需要入站防火墙规则（仅 loopback）。杀软拦截 `pythonw.exe`/子进程时请放行项目 `.venv` 与 `.runtime/`。 |
| Windows 显示拓扑被用户/其他程序改动 | 控制器只管理 VDD target，不覆盖物理屏设置；若拓扑变化导致无法安全恢复/attach 校验失败会回滚并保留 `last_error`，请先恢复显示设置后重试。 |
| `VDD_RESTORE_FAILED` / 会话 `state="restore_failed"` | 收回/释放时某个迁移窗口无法验证回到原显示器/原 rect（应用自身改尺寸、窗口已销毁、进程不响应等）。会话与 `.runtime/vdd-journal.json` 会保留，且**虚拟显示器与 VDD 设备保持挂载/启用不 detach/不禁用**；查看 `VirtualDesktop(action='status')` 的 `sessions[].state_reason` 与 `restores[].failed_windows`，关闭阻塞的弹窗/恢复应用响应后再次 `release`/`revoke` 重试；journal 仍有未还原失败条目时下次启动 `reconcile_startup` 不会静默 detach/禁用设备并暴露 `journal_restore_failed`/`last_error`，重试成功后自动清理。 |
| `VirtualDesktop(action='detach_window')` 报 `UNSUPPORTED_INTERACTION` | 单窗/批量返还只接受 `moved_windows` 中由 `attach_window`/`request` 从物理桌面迁入的窗口；AI `launch` 的窗口请在 `status.launched_windows` 查看并用 `close_window` 关闭，本就在 VDD 的窗口用 `close_window` 或整收回。同 PID 其余窗口仍在 VDD 时，已返还窗口会记入 `returned_windows` 不再被自动拉回；需要再次接管时调用 `attach_window` 显式迁入即可。 |
| `VirtualDesktop(action='launch')` 返回 `TIMEOUT` / `APPLICATION_LAUNCH_FAILED` / `VDD_UNAVAILABLE` | 应用在 `wait_timeout` 内未创建顶层窗口（超时会用非 kill-on-close Job 仅清理本次新进程树）；确认可执行路径/名称可解析、未被 Store/别名/reparse 拒绝；`folder_path` 仅用于 Explorer 目录。若结果含 `flash_observed=true`，表示应用无视隐藏自行在主屏闪现（Explorer 复用 shell 常见），属如实标注；`VDD_UNAVAILABLE` 表示新窗口无法放到虚拟屏，已回滚关闭该窗口/进程，不会返回“已启动但窗口在主屏”。 |
| posted 输入在 VDD 窗口无效（`unverified`/应用无响应） | 路线 3 的鼠标/键盘/文本只通过 posted/sent 窗口消息：标准 Win32 EDIT/RichEdit 直接键入有 `readback` 校验；Chromium/自绘控件/游戏可能忽略 posted 消息（`unverified` 或 `unverified` 限制说明），请用 `Snapshot(target='vdd')` 复核，必要时用鼠标坐标点击/粘贴或改用应用自身支持的菜单；DirectInput/Raw Input/反作弊游戏不支持，绝不回退物理输入。Win11 Explorer 桌面右键菜单（`Microsoft.UI.Content.PopupWindowSiteBridge`）不支持 posted 鼠标，见工具结果 `limitations`；`Shortcut` 默认 `auto` 只对已验证 Chromium/Edge 与 EDIT/RichEdit 使用 `thread_state`，该桌面弹窗仍不支持 posted 鼠标，可改用其它工具或显式 `method='thread_state'` 针对合适的非 shell 窗口重试；Edge/浏览器右键菜单保持支持且不影响普通鼠标点击。修改键组合快捷键若仍无效：先确认结果 `method`/`input_model`；显式 `method='thread_state'` 失败会明确报错（`same_thread`/`foreground`/`send_message_timeout` 等，不静默回退）；`WINDOW_YIELDED` 原因 `target_foreground` 表示目标/同进程窗口当前在物理前台，`user_input_recent` 表示最近 `WMIS_SHARED_YIELD_IDLE_MS` 内有物理输入，等待空闲/切换前台后重试或改用 `method='posted'` 诊断；经典 EDIT 的 `Ctrl+A` 由同步 `EM_SETSEL` 补充并带 `text_select_all_fallback/verified`；`Ctrl+S` 在 Edge 中预期弹出“另存为”对话框（关闭即可，不产生文件）；依赖 `GetAsyncKeyState`/Raw Input/DirectInput/游戏仍不支持。**Qt/微信实测边界（2026-12-28）**：`Weixin.exe`（`Qt51514QWindowIcon`）输入框可由 `Type(target='vdd')` posted `WM_CHAR` 写入文字但 `unverified`（无回读）；`Shortcut(target='vdd', 'ctrl+enter')` 默认 `auto` 选 `posted`，`Ctrl` 不生效，被当作普通 `Enter` 直接发送消息而不是换行；显式 `method='thread_state'` 在微信窗口报 `UNSUPPORTED_INTERACTION`（无法建立瞬态焦点），不静默回退；不要把 app 级组合键/换行/发送描述为对 Qt/微信通用。 |
| VDD 预览帧率只有约 15–25 fps（30 上限）或监控绘制掉帧 | 按层排查：① 先用临时脚本/诊断在真实 VDD 动态视频上测原始 WGC 回调（`minimum_update_interval_ms=None/16/33/100`，10 s 平均与 p50/p95/max 间隔）；原始 `None` 不足 30 fps 属驱动/系统上限，软件不补帧也不换后端。② 检查 `VirtualDesktopManager.preview_raw` 是否仍每帧 `_evaluate`/枚举窗口（0.5 s 缓存）、是否仍对每帧做 MD5/重复 JPEG（`frame_seq` 去重）、`last_jpeg` 是否复用；查看 `MonitorWindow.stream_metrics()` 的 received/new_picture/decoded/painted 判断瓶颈在发送还是解码/绘制。③ Windows 可能在 Edge 播放时把普通后台进程调度到 E-core 并节流（实测 1080p 编码 6 ms→约 30 ms、解码约 10 ms→约 45 ms）；`PreviewServer.start()` 与 `MonitorWindow.__init__` 已禁用本进程 Power Throttling execution-speed 并 `cv2.setNumThreads(1)`，若被旧版本/外部封装覆盖或系统策略强制，确认新代码已重启加载。④ 监控端 1080p 解码应走 OpenCV `imdecode` worker 池并预缩放到窗口目标尺寸；`decoder.dropped` 持续增长说明解码/绘制跟不上，可先切 720p/480p 复核。⑤ 静态页面本来没有 30 个新画面，只有 `unchanged=true` 保活（received 约 30、new/painted 0 属正常），不能把“新画面”低当作卡死。 |
| VDD 私有剪贴板与系统剪贴板 | 默认 `Clipboard(target='vdd', mode='set'|'get'|'paste')` 只读写会话私有内存剪贴板，绝不调用 Win32 剪贴板 API；仅显式 `Clipboard(target='vdd', mode='paste', use_system_clipboard=True)` 临时保存/写入/恢复系统剪贴板**文本**（非文本格式不保留、恢复失败返回 `restored=false` 告警），不要用它处理敏感剪贴板内容。`shutdown` 报 `CONTROL_UNAVAILABLE`：`serve --no-preview` 未启动本地控制接口，需不用 `--no-preview` 或改用托盘退出；`SHUTDOWN_TIMEOUT` 时用 `/api/status` 查看残留会话/审批/监控状态。 |

---

## 7. 升级 / 卸载 / 安全说明

- **升级代码**：`git pull` → `uv sync` → 在 OpenCode 中重启 MCP（重启会话或重新打开 OpenCode）。不全局安装。
- **运行时不自动提权**：除用户手动安装签名版 MttVDD 驱动和一次性安装受限 VDD 设备 helper 的管理员阶段外，MCP 服务、监控进程和 `.venv` 始终以当前用户权限运行（显示拓扑 `SetDisplayConfig` 已实测非管理员可用），运行时绝不自我提权、绝不弹 UAC、绝不执行用户可写目录中的提权代码。唯一提权常驻组件是 `C:\Program Files\IsolCUA\vdd-helper\`（管理员只读、计划任务最高权限），只响应白名单 `ping/status/enable/disable` 且只能开关白名单中的唯一 VDD PnP 实例；可用 `uninstall-vdd-device-helper.ps1` 卸载（默认先恢复设备 Enabled）。
- **不修改系统策略**：不修改 Test Signing / Secure Boot / 驱动签名强制；不安装/卸载驱动；不写系统 PATH/启动项（仅按用户明确安装添加计划任务 `IsolCUA VDD Device Helper`）。
- **运行时产物**：`.runtime/`（日志、拓扑快照、journal、预览 URL/token、临时截图/探针）已被 `.gitignore` 忽略，不要提交。
- **许可证与第三方声明**：项目根目录 `LICENSE`（MIT）、`THIRD_PARTY_NOTICES.md`、`third_party/windows-mcp/`（上游 Windows-MCP 语义/改编记录与 MIT 声明）、`third_party/virtual-display/`（MttVDD 参考与 MIT 声明）。驱动本体由上游按其许可证分发。
- **安全边界**：隔离桌面、共享桌面与虚拟桌面VDD都不是安全沙盒（同账号、同文件系统、同网络）；路线 3 仅抓取虚拟显示器，绝不抓取主屏；AI 对真实窗口默认仅使用 posted/sent 消息输入，不激活用户窗口、不移动物理鼠标键盘、不做 UIA 写入；唯一经用户批准的例外为 `Shortcut(target='vdd', method='thread_state'|'auto')` 在已授权 VDD 目标窗口线程内瞬态 `AttachThreadInput + SetFocus + SetKeyboardState + SendMessageTimeout`（不调用 `SetForegroundWindow`，`finally` 恢复键盘状态/焦点并 detach，目标/同进程前台或最近物理输入时拒绝）；默认绝不碰系统剪贴板，唯一显式豁免为 `Clipboard(target='vdd', mode='paste', use_system_clipboard=True)` 按次临时保存/写入/恢复系统剪贴板文本。
