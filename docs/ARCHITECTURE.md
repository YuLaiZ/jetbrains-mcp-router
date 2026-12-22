# 工作原理与设计

简体中文 · [English](https://github.com/YuLaiZ/jetbrains-mcp-router/blob/main/docs/ARCHITECTURE.en.md) · [GitHub](https://github.com/YuLaiZ/jetbrains-mcp-router)

路由器对外是一个 stdio MCP server，对内是若干个 JetBrains IDE 的 MCP Streamable HTTP 客户端。本文讲它怎么把一次工具调用送到正确的 IDE，以及在 IDE 繁忙、断连、重启、版本不一的时候靠什么不出错。配置项见[配置参考](https://github.com/YuLaiZ/jetbrains-mcp-router/blob/main/docs/CONFIGURATION.md)。

## 模块

| 模块 | 职责 |
|---|---|
| `settings.py` | `Settings` dataclass，24 项配置的解析、校验与加载 |
| `ports.py` | 端口候选：实例发现文件、`mcpServer.xml`、默认端口表、PID 存活 |
| `recent_projects.py` | 读各 IDE 的 `recentProjects.xml`，找出打开过某个项目的 IDE |
| `probe.py` | `ProbeResult` 三态、几个异常类型，以及把失败映射成三态的 `_classify_probe_failure()` |
| `transport.py` | HTTP 客户端、握手、会话与协议版本、`_post()`、超时推导与分类快照 |
| `discover.py` | 问一个 IDE 是否打开了项目，在预算内重试，并发发现 |
| `autoopen.py` | 路由入口：缓存校验、发现、自动打开，Single-flight，启动 IDE 与等待 |
| `cache.py` | 路径归一化、路由缓存与工具列表缓存、文件锁、原子写 |
| `server.py` | MCP server：`tools/list` 并集、`tools/call` 转发、`open_project` 兜底、`tools/list_changed` |
| `cli.py` | 入口：加载配置、日志、启动 stdio server、退出顺序 |

## 路由管线

一次 `tools/call` 从进到出经过这些步骤：

1. **拒绝被点名的工具。** 名字在 `denyTools` 里就直接返回 `isError`，不探测任何端口。
2. **解析项目路径。** `projectPath` 参数 → `defaultProject` 设置 → 当前工作目录，`resolve()` 成绝对路径后写回参数。
3. **路由（Single-flight）。** `_resolve_route()` 以归一化后的项目路径为键：同一个项目的并发调用，第一个启动路由任务，其余的等这一个，所以端口只探测一次、IDE 只启动一次。每个等待者隔着 `asyncio.shield()` 等，一个调用被取消不影响其他等待者；最后一个等待者也走了，任务才被取消，否则在 `probeBudget` 关闭的情况下它会一直探测下去。任务结束后清理条目并处理未被等待者观察到的异常。各调用拿到同一个 IDE 地址，之后各自转发。
4. **校验缓存。** `cache.json` 里有这个项目的路由时，先对那个 IDE 做一次探测。匹配就直接用；不确定（IDE 繁忙）则抛 `IdeBusyError`，缓存原样保留，不会去全量重探；只有 IDE 明确说没打开，才清掉和它的会话、删掉缓存条目，进入下一步。
5. **发现。** `_discover_ide()` 对所有候选同时探测，任何一个匹配就取消其余的；停下时已完成的结果里有多个匹配，取端口最小的。没有匹配但有不确定的，抛 `IdeBusyError`，因为这不是项目已关闭的证据。全部明确不匹配才返回空。
6. **自动打开。** 返回空时才考虑：从 `recentProjects.xml` 找打开过该项目的 IDE，启动并等待（见下文「自动打开项目」）。`autoOpen` 关闭或没有 IDE 认识这个项目，报错并说明扫过哪些端点、哪个 IDE 最后打开过它。
7. **存储并转发。** 路由写回 `cache.json`，然后把 `tools/call` 发到目标 IDE 的 `/stream`，读取超时按工具的 `timeout` 参数推导（见下文）。结果经 `_to_call_tool_result()` 交回客户端；如果这次调用拉起了一个 IDE，末尾追加一条「可能还在索引」的文本块，并在后台刷新工具列表、必要时发 `tools/list_changed`。

路由与调用的耗时以 `elapsed_ms` 记在 DEBUG 日志里，用来区分「IDE 慢」和「找 IDE 慢」。

## 三态探测与握手校验

探测就是向 IDE 发一次 `tools/call`，工具名 `get_repositories`，参数带上 `projectPath`。结果有三种：

| 结果 | 含义 |
|---|---|
| `MATCHED` | IDE 接受了这个项目 |
| `NOT_MATCHED` | 端口上没人听、不是 MCP Server，或 IDE 明确说没打开这个项目 |
| `INDETERMINATE` | 连上了但没得到明确答案：读超时、连接被掐断、HTTP 5xx / 408 / 429，或 IDE 自己出错了 |

**`isError` 怎么判。** IDE 返回 `isError: true` 时不一律当作「不匹配」，而是看它有没有说出打开了哪些项目：列表里有目标项目，说明它打开了但没能回答，判不确定；列表里没有，哪怕列表是空的，判不匹配。没有列表但文本里写着 `doesn't correspond to any open project`，是 IDE 自己的说法，判不匹配；其余情况都是 IDE 内部错误，判不确定。项目列表既认新版的 `structuredContent.projects`，也认旧版嵌在 `"Currently open projects:"` 后面的 JSON。

**失败怎么分类。** `_classify_probe_failure()` 的规则按顺序是：

- 对方返回非 MCP 响应（`NotAnMcpServerError`）：如果路由器持有该端口的会话，或本轮此前已经出现过不确定结果，仍判不确定（它的 MCP Server 可能正在启停）；否则判不匹配。
- HTTP 错误状态：5xx、408、429 判不确定，其余（含 401，IDE 的受限端点）判不匹配。
- 读超时判不确定：连上了却没在时限内回答，繁忙的 IDE 就长这样。
- 连接建立后被掐断（`RemoteProtocolError`）判不确定：空端口做不到这一点。
- 同一轮探测里之前已经不确定过（`inconclusive_before`），之后的连接失败也判不确定：过载的 IDE 会从不回答恶化到不接受连接，这不是项目关闭的证据。
- 路由器持有会话的端口上连接超时（`ConnectTimeout`），在非 Windows 平台判不确定，因为空端口会立刻拒绝而不是超时；Windows 上空端口也会超时，所以不区分。
- 以上都不是，判不匹配。

**预算内重试。** `_probe_project()` 对不确定的结果在 `probeBudget` 内重试，间隔 1 秒，最后一次尝试缩短到剩余预算，任一候选匹配时通过 `stop` 事件提前退出。预算耗尽仍不确定，记一条 warning 并返回不确定。

**握手校验。** 发业务请求前先 `_initialize()`：`protocolVersion` 固定为 `2024-11-05`，`clientInfo` 带包版本。响应从 JSON 或 SSE 里取出 JSON-RPC 结果，校验 `serverInfo.name` 是字符串、`capabilities.tools` 是对象；不是 JSON-RPC、是 JSON-RPC 错误、或校验不过，都抛 `NotAnMcpServerError`。校验通过后，先用本次握手返回的会话 ID 和协议版本发送 `notifications/initialized`；通知成功后，才将会话 ID 和协议版本登记为该 IDE 可用的会话状态。握手失败一律中止，不向那个端口发业务参数；异常按类型转成和业务请求相同的异常（连接错误、超时、HTTP 错误、非 MCP Server），这样探测用同一套分类规则处理它们。

## 非幂等工具的重试保护

连接被 IDE 掐断（`RemoteProtocolError`）或收到 HTTP 404（会话失效，通常是 IDE 重启了）都说明之前握手的结果作废了，`_post()` 先 `_clear_session()`。接下来只有**只读请求**会自动重新握手并重放一次：`tools/list`，以及 `tools/call` 的 `get_repositories`。其他任何工具都可能已经在断连前执行过，重发就是执行两次，所以直接抛 `ConnectionError`，错误信息写明 `Outcome unknown; check before retrying.`，由调用方决定怎么办。

## IDE 协议版本协商

路由器向 IDE 请求的版本固定为 `2024-11-05`，不取 SDK 的 `LATEST_PROTOCOL_VERSION`：那个常量随 SDK 升级漂移，旧版 IDE 不认识新版本。每个 IDE 在握手里返回的 `protocolVersion` 按它的地址单独记录；之后的请求按规范处理，协商结果在 `2025-06-18` 及以上的才带 `MCP-Protocol-Version` 头，更早的版本不认识这个头。会话 ID 和协议版本由 `_clear_session()` 一起清理，触发点是 `_post()` 的 404 / 断连和缓存路由失效；下一次请求重新握手、重新协商，不同 IDE 之间互不影响。

## 超时推导与快照

不少 IDE 工具自带一个 `timeout` 参数（毫秒）。路由器从 `tools/list` 的 `inputSchema` 里判断：`properties.timeout` 存在、类型是 `integer` 或 `number`、描述里提到 `milliseconds`、`millisecond` 或 ` ms`，就记为「毫秒」。调用时若 `args.timeout` 是数字且该工具已记为毫秒，读取超时按

```text
router_read_timeout = timeout_ms / 1000 + timeoutGrace
```

推导，`timeout` 参数本身原样转发；`timeout ≤ 0` 表示不限。工具记为「不明确」（同名工具在某个 IDE 里的定义不满足条件）、或者还没被分类过，就不推导，用默认 `readTimeout` 并记 warning。

分类结果放在一张快照 `_timeout_is_ms` 里，每次工具列表定下来后**整体替换**，而不是逐条增删，这样不再提供的工具不会残留旧分类，而且中途失败时旧快照原样保留。一张快照里，任一定义说不明确就把该工具记为不明确，与列表到达顺序无关。`handle_list_tools()` 按来源分五种情况：

| 情况 | 快照处理 |
|---|---|
| 所有在线 IDE 都给出了列表 | 按本轮全部定义重建 |
| 有 IDE 在线但没给出列表 | 保留已有的「不明确」结论，从文件补入的工具定义也参与；避免暂时繁忙的 IDE 让冲突判定丢失 |
| 没有 IDE 在线，只用缓存 | 按缓存里的定义恢复，保留「不明确」 |
| 只给出了路由器自带的 `open_project` | 不算一次 IDE 工具刷新，快照不动 |
| 拉取或校验失败 | 异常在替换之前抛出，旧快照保留 |

多 IDE 同名工具的 `inputSchema` 不一致时记一条 DEBUG 日志；首个定义保留，其余的只读来参与超时分类。

## 工具列表与结果透传

**`tools/list`** 并发向所有候选发请求，读取超时用 `probeTimeout`（关闭时用 `readTimeout`）。每个定义经 `types.Tool.model_validate()` 保留全部字段，`annotations`、`outputSchema` 都在，客户端看到的就是直连 IDE 会看到的；整体校验不通过的定义降级为只带名字、描述和 `inputSchema`。同名工具首个定义保留；`outputSchema` 例外，只有所有提供该工具的 IDE 声明的完全一致才保留，任一 IDE 缺失或不一致就省略，一旦省略，后来与首个定义一致的 IDE 也不会让它恢复——客户端 SDK 会按 `outputSchema` 校验 `structuredContent`，而调用按 `projectPath` 路由到哪个 IDE 是另一回事。省略在写缓存之前完成，`tools.json` 与客户端拿到的一致。每轮完整刷新按当次收到的定义重新判定；有 IDE 静默时，先前已确认冲突的工具继续保守省略——静默的可能正是给出另一个 `outputSchema` 的那个，直到所有 IDE 都响应且定义一致的完整刷新才恢复。在线但没给出列表的 IDE 记为「静默」，这时缓存按合并方式写（见下文）。没有 IDE 在线就用 `tools.json` 里的缓存；缓存也没有且 `autoOpen` 开启，只返回 `open_project` 一个工具，否则报错。`denyTools` 在最后一步统一过滤，覆盖所有来源。

**`tools/call`** 的结果用 `types.CallToolResult.model_validate()` 读取，协议定义的每种内容块（`text`、`image`、`audio`、`resource`、`resource_link`）和 `_meta` 原样透传；`isError` 只在 IDE 给的是字面 `true` 时置位，`structuredContent` 只在是对象时保留，所以 IDE 端的失败（未知工具、拒绝 `projectPath`）到客户端仍是失败，而不是「成功 + 一段错误文本」。没有 `content`、或包含 SDK 无法解析的内容块时，整个结果包成一段 JSON 文本，不因为看不懂就丢掉。

调用抛出的异常在 `_on_call_tool()` 里转成 `isError` 结果，文本是异常信息，客户端拿到的是可读的工具失败而不是协议错误。`tools/list_changed` 由路由器自己发：拉起 IDE 后在后台重新取列表，和上次给客户端的比较，工具名与各工具的 `outputSchema` 都算，变了才通知；同一客户端会话对同一 IDE 同一时间只跑一个刷新任务。退出时先取消并等完这些后台任务，再关 HTTP 客户端，否则通知会在已关闭的客户端里静默失败。

## 多进程缓存与文件锁

每个 AI 客户端会话各跑一个路由器进程，它们共用 `cache.json` 和 `tools.json`。写之前先拿旁边的 `.lock` 文件锁（POSIX 用 `fcntl.flock`，Windows 用 `msvcrt.locking` 轮询）。路由缓存的每次写入只把**一条**变更合并进磁盘上的最新内容，而不是写回本进程的全部内存副本，否则会把别的进程加的路由抹掉、把它们删的路由复活。工具列表缓存则是整个写入，后写者赢；只有在部分 IDE 静默时才和磁盘内容合并，本轮工具优先、其余保留。落盘统一走「写临时文件 → `os.replace`」，读者看到的要么是旧内容要么是新内容。损坏的文件当作空处理，缓存只是捷径，缺的下次重新发现。

## 自动打开项目

`autoOpen` 开启后，路由发现没有 IDE 打开项目时：

1. 从所有已安装 IDE 的 `recentProjects.xml` 里找打开过该项目的 IDE，取记录的项目根目录（传入子目录也打开根目录）。
2. 选 IDE：`ideForProject` 命中就用它；否则在候选里优先选 MCP Server 此刻可达的，再选最近打开过它的。
3. 先直接问这个 IDE 自己的端点（配置端口，自动发现模式下加实例文件地址）是否已经打开了项目，免得范围扫描漏掉它再启动一次。这里不确定也抛 `IdeBusyError`，不启动。
4. 该 IDE 最新版本配置里关闭了 MCP Server，或 `openCommands` 没有它的命令，报错说明原因。
5. 启动也走 Single-flight：同一项目的并发调用只启动一次。命令按参数列表直接执行、不经 shell，IDE 不随路由器退出；启动器 2 秒内以非 0 退出算失败。
6. 等待：只问这个 IDE 自己的端点，每 0.5 秒一轮、每 3 秒重读一次端点列表（它可能换了端口），上限 `openTimeout`。刚启动的 IDE 响应较慢且可能短暂拒绝连接，所以这里的拒绝和超时不像发现阶段那样计入判定。超时报错并提示可能是信任弹窗或 MCP Server 未开启。
7. 项目打开后再等 `openSettleSeconds`，返回时附上索引提示，后台刷新工具列表。

## 开发、测试与离线使用

```sh
git clone https://github.com/YuLaiZ/jetbrains-mcp-router.git
cd jetbrains-mcp-router

uv run pytest            # pytest + pytest-asyncio，asyncio_mode = auto
uvx ruff check .         # 与 pyproject.toml 里的 [tool.ruff] 一致

uvx --from . jetbrains-mcp-router            # 从本地目录运行
uvx --no-cache --from . jetbrains-mcp-router # 改过源码后强制重建
uvx --offline jetbrains-mcp-router           # 依赖和 wheel 缓存好后可离线
```

版本号只有一个来源：包的 `__init__.py` 里用 `importlib.metadata` 读已安装分发版的版本，各处（含握手的 `serverInfo.version` 和 IDE 侧 initialize 的 `clientInfo`）都从它取；直接在源码树里跑而没有安装分发版时为 `unknown`。

仓库布局：

```text
pyproject.toml             # 包元数据、依赖、入口脚本、ruff 与 pytest 配置
src/jetbrains_mcp_router/  # 上表十个模块
tests/                     # pytest 套件
scripts/                   # 打包产物的 stdio 冒烟脚本，CI 与发包后运行
docs/                      # 配置参考与本文
```

向 IDE 发请求的 HTTP 客户端以 `trust_env=False` 创建，不继承代理环境变量：目标是本机 IDE，一个 `ALL_PROXY=socks5://…` 会在没装 socks 支持时让启动直接崩溃。
