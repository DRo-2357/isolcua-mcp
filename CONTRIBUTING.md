# Contributing to IsolCUA

感谢你愿意改进 IsolCUA！项目仍在构建中（`0.1.0`），欢迎提交 bug 报告、功能建议和 Pull Request。

## 开发环境

- 操作系统：Windows 11（隐藏桌面依赖本机交互式桌面会话，不能在不支持桌面的服务会话中运行集成测试）
- Python `>= 3.14`
- 包管理：[`uv`](https://docs.astral.sh/uv/)

```powershell
uv sync
uv run pytest -q
uv run isolcua-mcp doctor --probe
```

- **不要将本 MCP 部署到全局环境**：不要写入全局 OpenCode 配置、系统 PATH、`uv tool` 全局安装目录或系统启动项。请只使用项目 `.venv` 与项目级 `opencode.json`。
- 集成测试会启动真实的隐藏 Win32 桌面并可能使用本机 Edge/Chromium；如果某个集成测试在本机不可用，请在 PR 中说明实际运行的测试范围。

## 代码与文档约定

- 源码在 `src/windows_mcp_isolated/`，测试在 `tests/`（单元、集成、冒烟）。
- Python 文件使用 4 空格缩进、UTF-8、LF 行尾；仓库已提供 `.editorconfig` 与 `.gitattributes`。
- 工具名与 schema 尽量与 Windows-MCP 0.9.1 对齐；新的 MCP 工具需要补测试和 README/文档说明。
- 任何对外名称保持 `IsolCUA` / `isolcua-mcp` / MCP server 名 `isolcua` 一致；内部包名 `windows_mcp_isolated` 与 `WMIS_*` 环境变量暂不更名。
- 不要提交本机绝对路径、用户名、邮箱、私有目录/relay 名称、token、日志、截图或 `.runtime/` 运行产物；示例路径使用相对路径或 `~`。

## 第三方代码与许可证

- 本项目以 [MIT License](LICENSE) 发布。
- 改编自 Windows-MCP 的代码必须保留版权与许可声明，并登记到 `third_party/windows-mcp/UPSTREAM.md` 与 `THIRD_PARTY_NOTICES.md`。
- 增加新的第三方来源或依赖时，请同步更新第三方声明与依赖许可说明。

## 提交 Pull Request

1. 从 `main` 建分支，保持改动范围聚焦；
2. 提交前运行：
   - `uv run pytest -q`
   - `uv run isolcua-mcp --version`
   - `uv build`
   - 脱敏检查：确保 `git grep` 不命中本机路径、用户名、私有名称或 token；
3. PR 描述中说明：改动内容、验证命令与结果、是否影响工具 schema/许可证/隐私边界；
4. 涉及界面或渲染的改动附上验证环境与可复现步骤。

## 报告问题

- 普通 bug / 功能请求请使用 GitHub Issue 模板；
- 安全漏洞请不要公开提 issue，按 [SECURITY.md](SECURITY.md) 私密报告。
