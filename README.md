# JetBrains MCP Router

[![PyPI version](https://img.shields.io/pypi/v/jetbrains-mcp-router)](https://pypi.org/project/jetbrains-mcp-router/) [![Python versions](https://img.shields.io/pypi/pyversions/jetbrains-mcp-router)](https://pypi.org/project/jetbrains-mcp-router/) [![CI](https://img.shields.io/github/actions/workflow/status/YuLaiZ/jetbrains-mcp-router/ci.yml)](https://github.com/YuLaiZ/jetbrains-mcp-router/actions/workflows/ci.yml) [![License: Apache-2.0](https://img.shields.io/badge/License-Apache--2.0-blue.svg)](https://github.com/YuLaiZ/jetbrains-mcp-router/blob/main/LICENSE)

简体中文 · [English](https://github.com/YuLaiZ/jetbrains-mcp-router/blob/main/README.en.md) · [GitHub](https://github.com/YuLaiZ/jetbrains-mcp-router)

![三个 AI 助手送来代码包裹，橙色机器人将它们分送到 IntelliJ IDEA、GoLand 和 WebStorm](https://raw.githubusercontent.com/YuLaiZ/jetbrains-mcp-router/main/assets/router.webp)

**手头开着 IDEA、GoLand、WebStorm，为什么 AI 客户端里还得一个 IDE 配一条 MCP？**

每个 JetBrains IDE 都自带一个内置 MCP Server，端口各不相同。在 Claude Code、Codex、Cursor 等客户端里挨个配一遍够折腾，IDE 换了端口或换台机器，又得重新来过。

**一条配置，收编所有 JetBrains IDE。** JetBrains MCP Router 对外只暴露一个 stdio MCP server：按调用参数里的 `projectPath` 找到打开了该项目的 IDE 并转发，工具列表取所有在线 IDE 的并集，项目没打开时还能顺手把 IDE 拉起来。客户端里只需配这一条。

---

## 核心特色

- **多 IDE 工具统一调用。** 工具列表取所有在线 IDE 的并集，PyCharm 的 notebook、RustRover 的检查脚本都在里面；自动拉起 IDE 导致列表变化时，会主动发 `tools/list_changed`。
- **新旧 IDE、换了端口都找得到。** 默认把运行中 IDE 写的实例发现文件和已安装 IDE 的 `mcpServer.xml` 合在一起当候选端口，旧版 IDE 按默认端口表补齐；IDE 换了端口也不用重启路由器。
- **IDE 正在索引，也不会被轻易判定为关闭。** 探测分「匹配 / 不匹配 / 不确定」三态，不确定的在 `probeBudget` 内重试；预算耗尽时报「IDE 繁忙」，保留路由缓存，也不会误触发自动打开。
- **只读才重试，写操作绝不偷偷跑两遍。** 连接断开或会话失效时，只有 `tools/list` 这类只读请求会自动重放一次；其他工具直接报错，并提示结果可能未知、确认后再重试。
- **项目没开？顺手把 IDE 拉起来（可选）。** 开启 `autoOpen` 后，路由器会启动曾打开过该项目的 IDE 并等它就绪；一个 IDE 都没跑时先返回离线缓存的工具列表，连缓存也没有时，才由内置的 `open_project` 兜底。

---

## 快速上手

需要 Python 3.11+、[uv](https://docs.astral.sh/uv/) 和 JetBrains IDE 2025.2+，并在 IDE 里开启内置 MCP Server：**Settings → AI → MCP Server**（部分版本在 **Settings → Tools → MCP Server**），勾选 Enable MCP Server。

在 AI 客户端的 MCP 配置里加一条 stdio server，不用 clone 也不用手动安装：

```json
{
  "command": "uvx",
  "args": ["jetbrains-mcp-router"]
}
```

上面的配置会优先复用缓存，启动更快。**想在每次启动路由器时自动检查并使用 PyPI 最新版？** 把 `args` 改成 `["jetbrains-mcp-router@latest"]` 即可，下面的 Codex 配置也适用。联网检查可能会增加启动时间。

调用工具时带上项目的绝对路径 `projectPath`；省略时路由器按自己的工作目录选路，不保证是目标项目。网络较慢时可以先在终端跑一次对应的 `uvx` 命令预热缓存，等它停在等待 stdin 的状态后按 `Ctrl+C` 退出。

<details>
<summary>Codex 配置（<code>~/.codex/config.toml</code>）</summary>

```toml
[mcp_servers.jetbrains-mcp]
command = "uvx"
args = ["jetbrains-mcp-router"]
startup_timeout_sec = 600
tool_timeout_sec = 600
```

`startup_timeout_sec` 控制启动与首次拉取工具列表，`tool_timeout_sec` 只管单次工具调用；改完要重启 Codex 会话。

</details>

<details>
<summary>直接从 GitHub 运行最新 <code>main</code>（免 clone）</summary>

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

</details>

<details>
<summary>推荐 <code>config.json</code>：屏蔽工具、自动打开项目</summary>

新建 `~/.jetbrains-mcp-router/config.json`，所有客户端共用这一份。端口自动发现已经默认开启，这里只写需要改的：

```json
{
  "denyTools": ["execute_tool"],
  "autoOpen": true,
  "openCommands": {
    "IntelliJIdea": ["open", "-g", "-na", "/path/to/IntelliJ IDEA.app/Contents/MacOS/idea", "--args"],
    "GoLand": ["open", "-g", "-na", "/path/to/GoLand.app/Contents/MacOS/goland", "--args"],
    "PyCharm": ["/path/to/pycharm.sh", "{project}"],
    "WebStorm": ["C:/Program Files/JetBrains/WebStorm/bin/webstorm64.exe", "{project}"]
  }
}
```

`openCommands` 按 IDE 名列出启动命令，不经 shell 直接执行；参数里写 `{project}` 会替换为项目根目录，没写就追加到末尾。macOS 上 `open -g` 让 IDE 在后台启动，不抢焦点。开启 `autoOpen` 后，客户端的单次工具调用超时需至少覆盖 `openTimeout + openSettleSeconds + readTimeout`（默认 `150 + 5 + 60 = 215` 秒）。

</details>

---

## 路由是怎么工作的

1. **解析项目路径**：`projectPath` 参数 → `defaultProject` 设置 → 当前工作目录，归一化为绝对路径后注入转发参数。
2. **校验缓存**：`cache.json` 里存着「项目 → IDE」的路由，命中后先用 `get_repositories` 问一句；只有 IDE 明确说没打开这个项目才作废重探。
3. **并发探测**：缓存未命中时，所有候选端口同时探测，有一个匹配就停。运行中 IDE 的 `openProjectPaths` 命中的端口和已经握过手的端口排在前面先发，但不会阻塞其余候选。
4. **转发**：把 `tools/call` 发到目标 IDE 的 `/stream`，`isError`、`structuredContent` 和各种内容块原样交回客户端。

同一个项目的并发调用共用一次探测，每个调用各自转发；一个调用被取消不影响其他等待者。握手时会校验对方确实是 MCP Server，记下它支持的协议版本，并按规范在后续请求里使用（`2025-06-18` 及以上附带 `MCP-Protocol-Version` 请求头）。

探测结果决定了下一步怎么走：

| IDE 的反应 | 判定 | 路由器怎么做 |
|---|---|---|
| 接受 `projectPath` | 匹配 | 路由到这个 IDE |
| 连接被拒、IDE 明确说没打开、HTTP 401 | 不匹配 | 跳过这个端口 |
| 读超时、连接被掐断、HTTP 5xx / 408 / 429 | 不确定（IDE 繁忙） | 在 `probeBudget` 内重试；耗尽后保留缓存并返回「IDE 繁忙」 |

握手校验、协议版本协商、非幂等工具保护和缓存文件锁的细节见[工作原理与设计](https://github.com/YuLaiZ/jetbrains-mcp-router/blob/main/docs/ARCHITECTURE.md)。

---

## 配置

环境变量优先于 `~/.jetbrains-mcp-router/config.json`，两者都没写就用内置默认值。24 项配置的名称、默认值与写法，端口候选的发现规则，以及运行时文件，见[配置参考](https://github.com/YuLaiZ/jetbrains-mcp-router/blob/main/docs/CONFIGURATION.md)。

---

## 常见问题与排查

- **如何升级到最新版？** 如果客户端用 `uvx jetbrains-mcp-router` 启动路由器，重启时可能仍会用到缓存的旧版本。在终端运行一次 `uvx jetbrains-mcp-router@latest` 刷新缓存。等安装完成、路由器开始等待输入后，按 `Ctrl+C` 退出，再重启 AI 客户端。原有启动命令无需修改。
- **连不上 IDE / 扫不到端口**：先确认 IDE 里已勾选 **Enable MCP Server**，再看 `~/.jetbrains-mcp-router/router.log`；需要更细的过程信息时，设 `JBMCP_DEBUG=1` 让 stderr 输出 DEBUG 日志。
- **返回「IDE 繁忙」**：通常是 IDE 正在建索引或响应偏慢。此时路由器会保留原有缓存，不会误删路由；稍后重试，或按需调大 `probeBudget` / `probeTimeout`。
- **`autoOpen` 超时**：检查 IDE 是否停在「信任项目」弹窗，或最新版本配置里关闭了 MCP Server；同时确认客户端的单次工具调用超时大于 `openTimeout + openSettleSeconds + readTimeout`。
- **想重置路由或工具缓存**：先关闭正在使用路由器的客户端会话，再删除 `~/.jetbrains-mcp-router/cache.json` 或 `tools.json`，重启会话后会自动重新发现。旁边的 `.lock` 文件无需删除。

---

## 本地开发与离线运行

```sh
git clone https://github.com/YuLaiZ/jetbrains-mcp-router.git
cd jetbrains-mcp-router

# 跑测试与代码检查
uv run pytest
uvx ruff check .

# 从本地目录直接启动；改过源码后加 --no-cache 强制重建
uvx --from . jetbrains-mcp-router

# 依赖和 wheel 缓存好之后可以离线启动
uvx --offline jetbrains-mcp-router
```

---

## 文档导航

[配置参考](https://github.com/YuLaiZ/jetbrains-mcp-router/blob/main/docs/CONFIGURATION.md) · [工作原理与设计](https://github.com/YuLaiZ/jetbrains-mcp-router/blob/main/docs/ARCHITECTURE.md) · [变更记录](https://github.com/YuLaiZ/jetbrains-mcp-router/blob/main/CHANGELOG.md) · [English](https://github.com/YuLaiZ/jetbrains-mcp-router/blob/main/README.en.md)

## 许可证

[Apache License 2.0](https://github.com/YuLaiZ/jetbrains-mcp-router/blob/main/LICENSE)。基于 [sandynz/jetbrains-mcp-servers-router](https://github.com/sandynz/jetbrains-mcp-servers-router)（Apache-2.0）扩展而来，现以 `jetbrains-mcp-router` 独立维护。
