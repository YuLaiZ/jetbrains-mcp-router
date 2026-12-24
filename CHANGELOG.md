# 变更记录 · Changelog

[简体中文](https://github.com/YuLaiZ/jetbrains-mcp-router/blob/main/README.md) · [English](https://github.com/YuLaiZ/jetbrains-mcp-router/blob/main/README.en.md) · [GitHub](https://github.com/YuLaiZ/jetbrains-mcp-router)

本文件记录 `jetbrains-mcp-router` 各版本的用户可见变更，格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)。

## [Unreleased]

## [0.6.0] - 2026-12-24

### 简体中文

- **非幂等工具不再自动重试**：连接被 IDE 掐断或会话失效（HTTP 404）时，只有 `tools/list` 和 `get_repositories` 这类只读请求会重新握手后重放一次；其他工具直接报错，并提示结果可能未知、确认后再重试。
- **握手校验与失败中止**：`initialize` 的响应须是 JSON-RPC 结果，且 `serverInfo.name` 为字符串、`capabilities.tools` 为对象，校验通过才登记会话。握手失败不再向该端口发送业务参数，并复用三态探测的失败分类：先超时后拒绝仍判不确定，已知 IDE 临时给出非 MCP 响应也判不确定；命中非 MCP 服务则排除该候选。
- **IDE 协议版本协商**：请求版本固定为 `2024-11-05`，不再跟随 SDK 常量漂移。记录每个 IDE 返回的 `protocolVersion`，协商结果在 `2025-06-18` 及以上时后续请求附带 `MCP-Protocol-Version` 头；会话失效时一并清理，不同 IDE 互不影响。
- **并发路由 Single-flight**：同一项目的并发调用共享一次路由探测，各调用独立转发；单个等待者取消不影响其他等待者，全部取消后任务正常收尾。自动打开项目后的后台 `tools/list_changed` 刷新不再被多个等待者重复触发。
- **优先探测**：运行中 IDE 的 `openProjectPaths` 命中项和已握手的端口先发出，但所有候选同时探测。已知 IDE 卡住时不再等它耗尽 `probeBudget` 才轮到其他候选，`probeTimeout` / `probeBudget` 关闭时同样如此。
- **`isError` 判定细化**：`isError: true` 时按 IDE 是否给出项目列表区分：列出目标项目判不确定；列表不含目标（含空列表）或明确说项目未打开判不匹配；列表无法解析判不确定。
- **接入 IDE 实例发现文件**：读取 `<配置根>/discovery/*-ide-instance.json` 的 `properties.mcpServerUrl`，要求 PID 存活、JSON 完整、`http` 且主机为本机回环地址；`openProjectPaths` 仅用于排序，不据此否定项目已打开。损坏、僵尸进程、缺字段或非本地 URL 的文件安全跳过。
- **`autoDiscoverPorts` 默认开启**：自动融合运行中 IDE 的实例发现文件与已安装 IDE 的 `mcpServer.xml` 配置，兼容 JetBrains 2025.2 起的新旧版本；无可识别来源时回退默认端口范围。显式设置 `portStart` / `portCount` 或关闭该开关时，普通发现严格按端口范围扫描；`autoOpen` 的产品定向检查与就绪等待保持原有行为。
- **路径类配置支持 `~` 展开**：`cachePath`、`toolsCachePath`、`defaultProject`、`logFile`、`jetbrainsConfigDir`、`JBMCP_CONFIG`，以及 `ideForProject` 的键和 `openCommands` 的参数；`JBMCP_CONFIG` 改为加载设置时读取。
- **`CallToolResult` 通用透传**：改用 `types.CallToolResult.model_validate`，`audio`、`resource_link` 等内容块与 `_meta` 完整保留，无 `content` 或块无法解析时回退为 JSON 文本。
- **工具超时分类快照化**：`_timeout_is_ms` 单表整体替换。部分 IDE 静默或纯离线缓存时保留已有「不明确」结论；仅返回 `open_project` 或获取失败时不覆盖快照。多 IDE 同名工具 `inputSchema` 不一致时记 DEBUG 日志。
- **同名工具的 `outputSchema` 不再误传给客户端**：多个 IDE 提供同名工具时，只有所有 IDE 声明的 `outputSchema` 完全一致才保留，任一 IDE 未声明或不一致即省略（同一轮合并中一旦省略，后续 IDE 即使提供相同定义也不会恢复），`tools.json` 同步。此前首个 IDE 的 `outputSchema` 会原样交给客户端，调用按 `projectPath` 路由到另一个 IDE 时，客户端 SDK 因结果缺少或不符合 `structuredContent` 而校验失败。工具名不变但 `outputSchema` 变化时，现在也会发出 `tools/list_changed`。
- **可观测性**：路由与工具调用记录 `elapsed_ms` DEBUG 耗时日志；清理无引用的死代码。
- **文档重构**：`README.md` 改为默认简体中文，新增 `README.en.md`，移除 `README_zh.md`；配置参考与工作原理拆入 `docs/CONFIGURATION.md` 与 `docs/ARCHITECTURE.md`（各配英文版）；新增本变更记录。
- **许可证**：新增 Apache-2.0 `NOTICE` 文件并随 wheel 与 sdist 分发。
- **跨平台 CI 与打包冒烟**：CI 矩阵新增 macOS 与 Windows，并新增 `scripts/smoke_test.py` 在构建后及 PyPI 发布后实测 `uvx` stdio 握手。

### English

- **Non-idempotent tools are no longer retried automatically**: when the IDE cuts the connection or the session expires (HTTP 404), only plain reads such as `tools/list` and `get_repositories` are sent again once after a fresh handshake; any other tool fails with an error that says the outcome is unknown and to check before retrying.
- **Handshake check and fail-stop**: the `initialize` answer must be a JSON-RPC result with `serverInfo.name` a string and `capabilities.tools` an object before a session is recorded. A failed handshake sends nothing further to that port and is classified by the same rules as probing: a timeout followed by a refusal stays inconclusive, a non-MCP answer from a known IDE stays inconclusive, and a non-MCP service removes the candidate.
- **IDE protocol version negotiation**: the requested version is pinned to `2024-11-05` instead of following the SDK constant. The `protocolVersion` each IDE returns is recorded, and from `2025-06-18` on later requests carry the `MCP-Protocol-Version` header; it is cleared with the session, and IDEs do not affect one another.
- **Single-flight routing**: concurrent calls for one project share a single round of probing and each forwards on its own; cancelling one waiter leaves the others their result, and the task winds down once all are gone. The background `tools/list_changed` refresh after auto-opening a project is no longer triggered once per waiter.
- **Priority probing**: ports of running IDEs whose `openProjectPaths` names the project, and ports already holding a session, go out first, but every candidate is probed at once. A stuck known IDE no longer holds others up until `probeBudget` runs out, with `probeTimeout` / `probeBudget` off included.
- **Finer `isError` reading**: an `isError: true` answer is judged by whether the IDE names its open projects: the project listed is inconclusive; a list without it (empty lists included) or an explicit "not open" is not matched; an unreadable list is inconclusive.
- **IDE discovery files**: reads `properties.mcpServerUrl` from `<config root>/discovery/*-ide-instance.json`, requiring a live PID, intact JSON and an `http` URL on a loopback host; `openProjectPaths` only orders probes and never denies an open project. Damaged files, dead PIDs, missing fields and non-local URLs are skipped safely.
- **`autoDiscoverPorts` on by default**: merges the discovery files of running IDEs with the installed IDEs' `mcpServer.xml`, covering JetBrains builds from 2025.2 on; with nothing to go by it falls back to the default port range. An explicit `portStart` / `portCount`, or the switch off, keeps ordinary discovery to the port range; the targeted checks and readiness wait around `autoOpen` keep their behaviour.
- **`~` expansion for path settings**: `cachePath`, `toolsCachePath`, `defaultProject`, `logFile`, `jetbrainsConfigDir`, `JBMCP_CONFIG`, the keys of `ideForProject` and the arguments in `openCommands`; `JBMCP_CONFIG` is now read when settings load.
- **Generic `CallToolResult` pass-through**: switched to `types.CallToolResult.model_validate`, so `audio`, `resource_link` and other content blocks and `_meta` are kept whole; a result without `content`, or with an unreadable block, falls back to JSON text.
- **Timeout classification as a snapshot**: `_timeout_is_ms` is one table replaced as a whole. Existing "unclear" verdicts survive a silent IDE or a cache-only list; offering `open_project` alone or a failed fetch leaves the snapshot untouched. A tool whose `inputSchema` differs between IDEs gets a DEBUG line.
- **A shared tool's `outputSchema` no longer misleads clients**: when several IDEs offer a tool of one name, its `outputSchema` stays only if every one of them declares the very same schema; one giving none, or another, leaves it out (and a later IDE agreeing with the first does not bring it back), `tools.json` included. Before, the first IDE's schema went to the client as it was, and a call routed by `projectPath` to another IDE failed the client SDK's check for missing or non-matching `structuredContent`. A change in `outputSchema` alone, the names being the same, now brings a `tools/list_changed` too.
- **Observability**: routing and tool calls log `elapsed_ms` at DEBUG; unreferenced dead code removed.
- **Documentation restructuring**: `README.md` is now the default Simplified Chinese document, `README.en.md` is the English version and `README_zh.md` is gone; the configuration reference and design notes moved to `docs/CONFIGURATION.md` and `docs/ARCHITECTURE.md` (each with an English version); this changelog added.
- **License**: added an Apache-2.0 `NOTICE` file and included it in wheel and sdist distributions.
- **Cross-platform CI and package smoke test**: added macOS and Windows to the CI matrix and added `scripts/smoke_test.py` to verify `uvx` stdio handshakes after wheel builds and PyPI releases.

## [0.5.1] - 2026-12-11

### 简体中文

- **修复系统代理下的启动崩溃**：与 IDE 通信的 HTTP 客户端以 `trust_env=False` 创建，不再继承 `ALL_PROXY` 等代理环境变量。此前在设置了 `ALL_PROXY=socks5://` 且未安装 SOCKS 支持的机器上，`uvx` 启动即崩溃。补充回归测试。

### English

- **Fixed a startup crash behind a system proxy**: the HTTP client that talks to the IDEs is created with `trust_env=False` and no longer inherits proxy variables such as `ALL_PROXY`. Before, `uvx` crashed at startup on a machine with `ALL_PROXY=socks5://` set and no SOCKS support installed. Regression test added.

## [0.5.0] - 2026-12-11

### 简体中文

- **拆分为标准包并提供 `uvx` 入口**：单文件 `router.py` 拆为 `src/jetbrains_mcp_router/` 包（`settings`、`ports`、`recent_projects`、`probe`、`cache`、`transport`、`discover`、`autoopen`、`server`、`cli`），`pyproject.toml` 提供入口脚本，可直接 `uvx jetbrains-mcp-router` 或 `uvx --from git+…` 免 clone 运行。
- **设置收敛为 `Settings` dataclass**：24 个模块级全局配置收拢为一个 `settings` 单例，行为不变。
- **测试迁移到 pytest**：全部用例统一由 `uv run pytest` 运行，每个用例独立事件循环。
- **升级到 MCP SDK 2.x**（`mcp>=2.3,<3`）：适配 `isError` 结果形态的变化，握手的 `serverInfo.version` 上报包版本，退出时干净关闭。
- **重写中英文 README**：围绕 `uvx` 入口与 PyPI 安装方式重新组织。
- **新增 CI 与 PyPI 自动发布**：GitHub Actions 在 Python 3.11–3.15 上运行测试；打 tag 后通过 Trusted Publishing 发布到 PyPI。

### English

- **Split into a standard package with a `uvx` entry point**: the single-file `router.py` became the `src/jetbrains_mcp_router/` package (`settings`, `ports`, `recent_projects`, `probe`, `cache`, `transport`, `discover`, `autoopen`, `server`, `cli`), `pyproject.toml` provides the entry script, and the router runs as `uvx jetbrains-mcp-router` or `uvx --from git+…` without a clone.
- **Settings in one `Settings` dataclass**: 24 module-level globals became one `settings` singleton with no change in behaviour.
- **Tests moved to pytest**: every case runs under `uv run pytest`, one event loop per test.
- **Upgrade to MCP SDK 2.x** (`mcp>=2.3,<3`): adapted to the changed `isError` result shape, the handshake's `serverInfo.version` reports the package version, and shutdown closes cleanly.
- **READMEs rewritten** around the `uvx` entry point and PyPI installation.
- **CI and PyPI auto-publishing added**: GitHub Actions runs the tests on Python 3.11–3.15; pushing a tag publishes to PyPI through Trusted Publishing.

## [0.4.0] - 2026-12-10

### 简体中文

首个独立维护的版本，基于 [sandynz/jetbrains-mcp-servers-router](https://github.com/sandynz/jetbrains-mcp-servers-router)（Apache-2.0），在上游之上包含 7 项增强：

- 透传 IDE 的 `isError` 与 `structuredContent`，IDE 端的失败到客户端仍是失败。
- 可选配置文件 `~/.jetbrains-mcp-router/config.json`，环境变量优先于文件。
- `denyTools` 屏蔽指定工具（如 `execute_tool`），列表与调用两端都生效。
- 路由探测拥有独立的超时（`probeTimeout`）、重试预算（`probeBudget`）与三态结果，IDE 短暂卡顿不再误删缓存。
- 从本机已安装 IDE 的配置自动发现端口（`autoDiscoverPorts`）。
- 路由缓存在文件锁保护下合并写入，多个客户端进程互不覆盖。
- 项目未打开时自动启动对应 IDE 并等待就绪（`autoOpen`），配合离线工具列表缓存（`tools.json`）与 `open_project` 兜底工具。

### English

First independently maintained release, based on [sandynz/jetbrains-mcp-servers-router](https://github.com/sandynz/jetbrains-mcp-servers-router) (Apache-2.0) with seven enhancements on top:

- Forwards the IDE's `isError` and `structuredContent`, so a failure on the IDE side is still a failure at the client.
- Optional config file `~/.jetbrains-mcp-router/config.json`, with environment variables taking precedence.
- `denyTools` withholds named tools (such as `execute_tool`) from both the list and calls.
- Routing probes with their own timeout (`probeTimeout`), retry budget (`probeBudget`) and three-state result, so a briefly stalled IDE no longer evicts cached routes.
- Port auto-discovery from the installed IDEs' configuration (`autoDiscoverPorts`).
- Route cache written by merging under a file lock, so several client processes do not clobber one another.
- Auto-open: starts the IDE for a project none has open and waits for it (`autoOpen`), with an offline tool-list cache (`tools.json`) and the `open_project` stand-in tool.

[Unreleased]: https://github.com/YuLaiZ/jetbrains-mcp-router/compare/v0.6.0...HEAD
[0.6.0]: https://github.com/YuLaiZ/jetbrains-mcp-router/compare/v0.5.1...v0.6.0
[0.5.1]: https://github.com/YuLaiZ/jetbrains-mcp-router/compare/v0.5.0...v0.5.1
[0.5.0]: https://github.com/YuLaiZ/jetbrains-mcp-router/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/YuLaiZ/jetbrains-mcp-router/releases/tag/v0.4.0
