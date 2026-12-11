# JetBrains MCP Router

为所有 JetBrains IDE 内置 MCP Server 提供**单一 stdio 入口**的路由代理：按项目路径自动把工具调用转发到对应的 IDE，无需为每个 IDE 单独维护 MCP 配置和端口。

> **English**: [README.md](README.md)

## 为什么用它

- **单一入口，多 IDE 共用**：同时开着 IntelliJ IDEA、GoLand、WebStorm、PyCharm 等多个 IDE 时，只需在 AI 客户端里配一条 MCP。
- **工具列表取并集**：自动汇总所有已连接 IDE 的工具（含 PyCharm notebook、RustRover 检查等专属工具），变更时主动发送 `tools/list_changed` 通知。
- **端口自动发现**：可从本机已安装 IDE 的配置读取端口，不必猜端口范围，IDE 换端口也无需重启路由器。
- **项目未打开时自动启动 IDE**：支持拉起曾打开过该项目的 IDE 并等待就绪，无 IDE 运行时提供 `open_project` 兜底工具。
- **工具屏蔽（`denyTools`）**：在路由器侧统一屏蔽不想开放给 agent 的工具（如 `execute_tool`）。
- **稳定可靠**：三态探测避免把繁忙 IDE 误判为已关闭；透传 IDE 的 `isError` 与 `structuredContent`；多客户端进程通过文件锁安全共享缓存。

---

## 快速开始

### 1. 前置要求

- Python **3.11+**
- **[uv](https://docs.astral.sh/uv/)**（提供 `uvx` 免安装运行）
- **JetBrains IDE 2025.2+**，并在 IDE 中开启内置 MCP Server：**Settings → Tools → MCP Server → Enable MCP Server**

### 2. 在 AI 客户端中配置

直接在客户端的 MCP 配置中添加以下 **stdio** 条目即可，**无需手动 clone 或安装**：

**方式 A：从 PyPI 运行（推荐）**

```json
{
  "command": "uvx",
  "args": ["jetbrains-mcp-router"]
}
```

**方式 B：从 GitHub 直接运行（免 clone，体验最新 `main`）**

```json
{
  "command": "uvx",
  "args": [
    "--from",
    "git+https://github.com/YuLaiZ/jetbrains-mcp-router",
    "jetbrains-mcp-router"
  ]
}
```

> **首次启动提示**：首次运行时 `uv` 会拉取依赖并缓存，之后即可秒启。如果网络较慢导致客户端启动超时，可先在终端手动执行一次对应 `uvx` 命令预热缓存（看到停在等待 stdin 状态后按 `Ctrl+C` 退出即可）。

#### Codex 示例（`~/.codex/config.toml`）

```toml
[mcp_servers.jetbrains-mcp]
command = "uvx"
args = ["jetbrains-mcp-router"]
startup_timeout_sec = 600
tool_timeout_sec = 600
```

> `startup_timeout_sec` 控制启动与首次拉取工具列表的超时；`tool_timeout_sec` 仅控制单次工具调用。修改后需重启 Codex 会话生效。

### 3. 推荐配置（可选）

如果只用默认设置，上一步就已经可用。想一次启用**端口自动发现**、**屏蔽危险工具**和**自动打开 IDE**，可新建 `~/.jetbrains-mcp-router/config.json`（所有客户端共用这一份配置）：

```json
{
  "autoDiscoverPorts": true,
  "denyTools": ["execute_tool"],
  "autoOpen": true,
  "openCommands": {
    "IntelliJIdea": ["open", "-g", "-na", "/path/to/IntelliJ IDEA.app/Contents/MacOS/idea", "--args"],
    "GoLand": ["open", "-g", "-na", "/path/to/GoLand.app/Contents/MacOS/goland", "--args"],
    "PyCharm": ["/path/to/pycharm.sh", "{project}"]
  }
}
```

---

## 核心功能

### 端口自动发现（`autoDiscoverPorts`）

默认情况下，路由器扫描 `64342–64351` 共 10 个连续端口，覆盖不到全部 JetBrains IDE。开启 `autoDiscoverPorts: true` 后，路由器每次都会实时读取本机 JetBrains 配置目录：

| IDE | 默认端口 | IDE | 默认端口 |
|-----|----------|-----|----------|
| `IntelliJIdea` | 64342 | `PyCharm` | 64462 |
| `CLion` | 64362 | `Rider` | 64482 |
| `DataGrip` | 64402 | `RubyMine` | 64502 |
| `GoLand` | 64422 | `RustRover` | 64522 |
| `PhpStorm` | 64442 | `WebStorm` | 64542 |

- **自动跳过已关闭 MCP 的 IDE**：若该 IDE 最新版本配置的 `options/mcpServer.xml` 中明确写了 `enableMcpServer="false"`，则跳过。
- **自动跟进端口顺延**：同时收集各版本配置里记录过的自定义/顺延端口，IDE 换端口后无需重启路由器。
- **显式端口范围优先**：若显式配置了 `portStart` 或 `portCount`，则以该范围为准，不再执行自动发现。
- **配置目录位置**：macOS `~/Library/Application Support/JetBrains`、Linux `$XDG_CONFIG_HOME/JetBrains`（默认 `~/.config/JetBrains`）、Windows `%APPDATA%\JetBrains`；可用 `jetbrainsConfigDir` 覆盖（目前在 macOS 上完成验证）。

### 工具屏蔽（`denyTools`）

用于隐藏并禁止调用不想交由 agent 执行的工具（如 `execute_tool`）：

- **双端生效**：被屏蔽的工具既不会出现在 `tools/list` 中，强行调用也会在路由之前直接返回 `isError: true`。
- **不影响内部探测**：路由器内部用于选路的 `get_repositories` 不受 `denyTools` 限制。
- 配置文件里写字符串数组（`["execute_tool"]`），环境变量用逗号分隔（`JBMCP_DENY_TOOLS=execute_tool,another_tool`）。

### 自动打开 IDE（`autoOpen`）

默认关闭。开启并配置 `openCommands` 后，当没有 IDE 打开目标项目时，路由器会自动启动曾打开过该项目的 IDE 并等待就绪，agent 只需发起一次调用即可拿到结果。

- **只打开受信任的已知项目**：依据各 IDE 的 `recentProjects.xml`，从未在 IDE 中打开过的目录不会触发启动；项目需已获 IDE 信任，否则会卡在信任弹窗。
- **始终打开项目根目录**：即使调用传入的是子目录路径，启动 IDE 时也会传入对应的项目根目录。
- **多 IDE 匹配优先级**：`ideForProject` 指定 → 当前正在运行的 IDE → 最近打开过该项目的 IDE。
  ```json
  { "ideForProject": { "/path/to/project": "GoLand" } }
  ```
- **启动命令写法**：按参数列表直接执行（不经 shell）。包含 `{project}` 占位符时会替换它，否则将项目路径追加到末尾；macOS 上加 `-g` 可避免抢占前台焦点。
- **等待与提示**：等待上限为 `openTimeout`（默认 150s），项目打开后再等 `openSettleSeconds`（默认 5s）；随后在返回内容末尾附加一条文本块提示“刚打开的项目可能仍在索引中”，并在工具列表变化时发送 `tools/list_changed`。
- **客户端超时建议**：开启自动打开后，客户端单次工具调用超时需至少覆盖 `openTimeout + openSettleSeconds + readTimeout`（默认 `150 + 5 + 60 = 215` 秒）。
- **无 IDE 运行时的冷启动**：若启动时没有任何 IDE 响应，路由器会先返回离线缓存的工具列表（`tools.json`）；若连缓存也没有，则提供一个内置的 `open_project` 兜底工具，调用它即可拉起对应 IDE 并刷新真实工具列表。

---

## 配置参考

### 优先级与规则

- **优先级**：**环境变量 > 配置文件（`~/.jetbrains-mcp-router/config.json`）> 内置默认值**。
- **JSON 类型严格校验**：配置文件里需用原生 JSON 类型（数字、布尔、数组、对象），禁用可关闭项用 `null`（环境变量用 `0` / `none` / `null` / `off` / `disabled`）。
- **容错策略**：配置文件里的未知键或无效值只打 warning 并回落默认值，不中断启动；无效的环境变量仍会直接报错退出。
- **路径不展开 `~`**：路径值按原样使用。

### 完整配置项

| 环境变量 | 配置文件键 | 默认值 | 说明 |
|---|---|---|---|
| `JBMCP_PORT_START` | `portStart` | `64342` | 连续扫描的起始端口 |
| `JBMCP_PORT_COUNT` | `portCount` | `10` | 连续扫描的端口数量（至少 1） |
| `JBMCP_HOST` | `host` | `127.0.0.1` | IDE 主机地址 |
| `JBMCP_CACHE` | `cachePath` | `~/.jetbrains-mcp-router/cache.json` | 路由缓存文件路径 |
| `JBMCP_DEFAULT_PROJECT` | `defaultProject` | — | 未传 `projectPath` 且 CWD 未知时的兜底路径 |
| `JBMCP_CONNECT_TIMEOUT` | `connectTimeout` | `1.5` | HTTP 连接超时（秒） |
| `JBMCP_READ_TIMEOUT` | `readTimeout` | `60` | 默认 HTTP 读取超时（秒）；可设为 `0`/`none`/`null` 禁用 |
| `JBMCP_WRITE_TIMEOUT` | `writeTimeout` | `10` | HTTP 写入超时（秒） |
| `JBMCP_POOL_TIMEOUT` | `poolTimeout` | `5` | HTTP 连接池超时（秒） |
| `JBMCP_TIMEOUT_GRACE` | `timeoutGrace` | `5` | 从工具原生 `timeout` 推导 HTTP 超时时的额外宽限（秒） |
| `JBMCP_PROBE_TIMEOUT` | `probeTimeout` | `10` | 单次路由探测与 `tools/list` 的读取超时（秒）；禁用后 `tools/list` 沿用 `readTimeout` |
| `JBMCP_PROBE_BUDGET` | `probeBudget` | `60` | 探测不确定时的重试总时限（秒）；可禁用以无限重试 |
| `JBMCP_DEBUG` | `debug` | `false` | 环境变量设为任意非空值即开启 debug 日志 |
| `JBMCP_LOG_FILE` | `logFile` | `~/.jetbrains-mcp-router/router.log` | 日志文件路径；设为空字符串关闭文件日志 |
| `JBMCP_CONFIG` | — | `~/.jetbrains-mcp-router/config.json` | 配置文件路径 |
| `JBMCP_AUTO_DISCOVER_PORTS` | `autoDiscoverPorts` | `false` | 开启端口自动发现（`1`/`true`/`yes`/`on` 或 `0`/`false`/`no`/`off`） |
| `JBMCP_JETBRAINS_CONFIG_DIR` | `jetbrainsConfigDir` | — | 自定义 JetBrains 配置根目录 |
| `JBMCP_DENY_TOOLS` | `denyTools` | 无 | 屏蔽的工具名（环境变量逗号分隔，配置文件为字符串数组） |
| `JBMCP_AUTO_OPEN` | `autoOpen` | `false` | 开启自动打开 IDE |
| — | `openCommands` | `{}` | 各 IDE 启动命令映射（仅限配置文件） |
| — | `ideForProject` | `{}` | 项目路径到 IDE 名称的强制映射（仅限配置文件） |
| `JBMCP_OPEN_TIMEOUT` | `openTimeout` | `150` | 等待新启动 IDE 打开项目的最长时间（秒） |
| `JBMCP_OPEN_SETTLE_SECONDS` | `openSettleSeconds` | `5` | 项目打开后的额外等待时间（秒）；可禁用 |
| `JBMCP_TOOLS_CACHE` | `toolsCachePath` | `~/.jetbrains-mcp-router/tools.json` | 离线工具列表缓存路径 |

### 运行时文件（`~/.jetbrains-mcp-router/`）

| 文件 | 用途 | 覆盖配置 |
|---|---|---|
| `config.json` | 可选配置文件（启动时读取一次） | `JBMCP_CONFIG` |
| `cache.json` / `cache.json.lock` | 路由缓存（项目路径 → IDE URL）及进程锁 | `JBMCP_CACHE` |
| `tools.json` / `tools.json.lock` | 未过滤的工具并集缓存及进程锁 | `JBMCP_TOOLS_CACHE` |
| `router.log` | 运行日志（`stderr` 保留 warning/error） | `JBMCP_LOG_FILE` |

---

## 工作原理

### 1. 路由流程

1. **解析项目路径**：按 `projectPath` 参数 → `JBMCP_DEFAULT_PROJECT` → 当前工作目录（CWD）归一化为绝对路径，并在转发时注入。
2. **查缓存并校验**：命中 `cache.json` 后用 `get_repositories` 校验；仅当 IDE 明确答复不再包含该项目时才失效重探。
3. **并发探测**：缓存未命中时并发探测候选端口，优先匹配返回成功的最小端口；返回 `401` 的 IDE 私有受限端点会静默跳过。
4. **转发与结果透传**：向目标 IDE 的 `/stream` 转发 `tools/call`，原样透传 `isError`、`structuredContent` 以及 `text`/`image`/`resource` 内容块。

### 2. 繁忙 IDE 的三态探测

| 探测结果 | 判定 | 路由器行为 |
|---|---|---|
| IDE 接受 `projectPath` | 匹配 | 路由到该 IDE |
| 连接被拒、IDE 拒绝路径、HTTP 401 | 不匹配 | 跳过该端口 |
| 读取超时、连接被断开、HTTP 5xx/408/429 | 不确定（IDE 繁忙） | 在 `probeBudget` 内重试；耗尽后保留缓存并返回「IDE 繁忙」，不误删缓存也不误触发自动打开 |

### 3. 长耗时工具超时推导

当工具 schema 中自带数字型 `timeout` 参数且描述明确为毫秒时，路由器自动按以下公式放大 HTTP 读取超时，原始 `timeout` 参数原样转发给 IDE：

```text
router_read_timeout = timeout_ms / 1000 + timeoutGrace
```

例如 `execute_run_configuration(timeout=1200000)` 会使用 `1200 + 5 = 1205` 秒的读取超时。

### 4. 多进程安全缓存

多个 AI 客户端同时运行时，每个路由器进程在更新 `cache.json` 或 `tools.json` 前都会先获取对应的 `.lock` 文件锁，合并变更后通过“写临时文件 + 原子替换”落盘，避免互相覆盖。若某次拉取工具列表时有运行中的 IDE 超时未答复，已有缓存中属于其他 IDE 的工具会被保留。

---

## 本地开发与离线运行

```sh
git clone https://github.com/YuLaiZ/jetbrains-mcp-router.git
cd jetbrains-mcp-router

# 运行完整测试套件（pytest）与代码检查
uv run pytest
uvx ruff check .

# 从本地目录直接启动（修改源码后加 --no-cache 强制重建 wheel）
uvx --from . jetbrains-mcp-router

# 首次在线启动缓存就绪后，可离线启动
uvx --offline jetbrains-mcp-router
uvx --offline --from . jetbrains-mcp-router
```

仓库目录结构：

```text
pyproject.toml             # 包元数据、依赖、脚本入口与 ruff/pytest 配置
src/jetbrains_mcp_router/  # settings, ports, recent_projects, probe, cache,
                           # transport, discover, autoopen, server, cli
tests/                     # pytest 测试套件
```

---

## 许可证

[Apache License 2.0](LICENSE)

基于 [sandynz/jetbrains-mcp-servers-router](https://github.com/sandynz/jetbrains-mcp-servers-router)（Apache-2.0）扩展而来，现以 `jetbrains-mcp-router` 独立维护。
