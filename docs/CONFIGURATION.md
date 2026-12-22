# 配置参考

简体中文 · [English](https://github.com/YuLaiZ/jetbrains-mcp-router/blob/main/docs/CONFIGURATION.en.md) · [GitHub](https://github.com/YuLaiZ/jetbrains-mcp-router)

路由器的每一项设置都可以写在环境变量或 `config.json` 里，没写的用内置默认值。本文列出全部 24 项，以及端口候选是怎么算出来的、运行时会落哪些文件。

## 配置来源与优先级

优先级从高到低：**环境变量 → `config.json` → 内置默认值**。多数设置在环境变量里设了非空值后，文件里的同名键就不再看，空字符串视为未设置，继续看 `config.json` 或默认值；`JBMCP_LOG_FILE`、`JBMCP_PORT_START`、`JBMCP_PORT_COUNT`、`JBMCP_HOST`、`JBMCP_CACHE` 例外，空字符串也按给定值处理（不再回落 `config.json`），其中 `JBMCP_LOG_FILE=""` 表示不写文件日志，数字类设为空会直接解析失败。

- 配置文件默认在 `~/.jetbrains-mcp-router/config.json`，可以用 `JBMCP_CONFIG` 换位置，路径支持 `~`。
- 文件只在启动时读一次，之后改动要重启路由器。
- 文件读不到、不是合法 JSON 或顶层不是对象，整个文件被忽略并记一条 warning；文件里有不认识的键，或某个值类型不对，也只记 warning 并回落默认值，不会中断启动。
- 环境变量写错了则直接报错退出，例如把 `JBMCP_PORT_COUNT` 写成 `abc`。

## 值的写法

**类型是严格的。** 文件里要用原生 JSON 类型：数字写数字，布尔写 `true` / `false`，`denyTools` 写字符串数组，`openCommands` 和 `ideForProject` 写对象。`"portCount": "10"` 这样的字符串会被拒绝。

**可关闭的项。** `readTimeout`、`probeTimeout`、`probeBudget`、`openSettleSeconds` 和 `timeoutGrace` 可以关掉：文件里写 `null`，环境变量写 `0`、`none`、`null`、`off` 或 `disabled`（不分大小写）。关闭的含义各不相同，见下表。

**开关。** `autoDiscoverPorts` 和 `autoOpen` 在文件里必须是布尔值，在环境变量里接受 `1` / `true` / `yes` / `on` 和 `0` / `false` / `no` / `off`。`JBMCP_DEBUG` 是例外：沿用了最早的用法，环境变量里任何非空值都算开，包括 `0` 和 `false`；要关就别设它。

**路径。** 所有路径类设置都支持 `~` 展开：`cachePath`、`toolsCachePath`、`defaultProject`、`logFile`、`jetbrainsConfigDir`、`JBMCP_CONFIG`，以及 `ideForProject` 的键和 `openCommands` 里的参数。

## 全部配置项

### 端口与主机

| 环境变量 | 配置键 | 默认值 | 说明 |
|---|---|---|---|
| `JBMCP_PORT_START` | `portStart` | `64342` | 范围扫描的起始端口，整数 |
| `JBMCP_PORT_COUNT` | `portCount` | `10` | 范围扫描的端口个数，至少 1 |
| `JBMCP_HOST` | `host` | `127.0.0.1` | IDE 所在主机。只有本机回环地址（`127.0.0.1`、`localhost`、`::1`）时才启用端口自动发现 |

显式设置了 `portStart` 或 `portCount`（无论来自环境变量还是文件）就不走自动发现，普通发现严格按这个范围扫描，详见下文「端口候选」。

### 超时（单位秒）

| 环境变量 | 配置键 | 默认值 | 说明 |
|---|---|---|---|
| `JBMCP_CONNECT_TIMEOUT` | `connectTimeout` | `1.5` | HTTP 连接超时，必须大于 0 |
| `JBMCP_READ_TIMEOUT` | `readTimeout` | `60` | 默认 HTTP 读取超时；关闭表示不限 |
| `JBMCP_WRITE_TIMEOUT` | `writeTimeout` | `10` | HTTP 写入超时，必须大于 0 |
| `JBMCP_POOL_TIMEOUT` | `poolTimeout` | `5` | 从连接池取连接的等待上限，必须大于 0 |
| `JBMCP_TIMEOUT_GRACE` | `timeoutGrace` | `5` | 从工具自身 `timeout` 参数推导读取超时时额外加的秒数；关闭或 0 表示不加 |
| `JBMCP_PROBE_TIMEOUT` | `probeTimeout` | `10` | 单次路由探测和 `tools/list` 的读取超时；关闭后探测不再限时，`tools/list` 改用 `readTimeout` |
| `JBMCP_PROBE_BUDGET` | `probeBudget` | `60` | 一轮发现里所有候选共享的总预算，结果不确定的探测在其中重试；关闭表示一直重试到有明确结果 |

### 缓存、路径与日志

| 环境变量 | 配置键 | 默认值 | 说明 |
|---|---|---|---|
| `JBMCP_CACHE` | `cachePath` | `~/.jetbrains-mcp-router/cache.json` | 路由缓存文件，记录「项目 → IDE」 |
| `JBMCP_TOOLS_CACHE` | `toolsCachePath` | `~/.jetbrains-mcp-router/tools.json` | 最近一次工具列表并集，没有 IDE 在线时兜底 |
| `JBMCP_DEFAULT_PROJECT` | `defaultProject` | 空 | 调用没带 `projectPath` 时用的项目路径；为空就用路由器自己的工作目录 |
| `JBMCP_LOG_FILE` | `logFile` | `cachePath` 同目录下的 `router.log` | 日志文件，记 INFO 及以上；空字符串表示不写文件日志 |
| `JBMCP_DEBUG` | `debug` | `false` | 开启后 stderr 也输出 DEBUG 日志。环境变量里任何非空值都算开 |
| `JBMCP_CONFIG` | — | `~/.jetbrains-mcp-router/config.json` | 配置文件本身的位置，只能通过环境变量指定 |

### 端口发现

| 环境变量 | 配置键 | 默认值 | 说明 |
|---|---|---|---|
| `JBMCP_AUTO_DISCOVER_PORTS` | `autoDiscoverPorts` | `true` | 从运行中 IDE 的实例发现文件和已安装 IDE 的配置取候选端口；关闭则只扫范围 |
| `JBMCP_JETBRAINS_CONFIG_DIR` | `jetbrainsConfigDir` | 空 | JetBrains 配置根目录；为空用平台默认位置 |

### 工具

| 环境变量 | 配置键 | 默认值 | 说明 |
|---|---|---|---|
| `JBMCP_DENY_TOOLS` | `denyTools` | 空 | 不交给客户端的工具名。环境变量逗号分隔，文件里是字符串数组 |

被点名的工具不会出现在 `tools/list` 里，直接调用也会在路由前被拒绝并返回 `isError`。路由器自己用来选路的 `get_repositories` 不受影响。

### 自动打开项目

| 环境变量 | 配置键 | 默认值 | 说明 |
|---|---|---|---|
| `JBMCP_AUTO_OPEN` | `autoOpen` | `false` | 没有 IDE 打开项目时，启动曾打开过它的 IDE 并等待。还需要 `openCommands` 才真正生效 |
| — | `openCommands` | `{}` | IDE 名 → 启动命令的参数列表。只能在文件里写 |
| — | `ideForProject` | `{}` | 项目路径 → IDE 名，强制指定用哪个 IDE 打开。只能在文件里写 |
| `JBMCP_OPEN_TIMEOUT` | `openTimeout` | `150` | 等新启动的 IDE 打开项目的上限，必须大于 0 |
| `JBMCP_OPEN_SETTLE_SECONDS` | `openSettleSeconds` | `5` | 项目打开后再等一会儿让它加载；关闭表示不等 |

`openCommands` 和 `ideForProject` 的细节见下文「自动打开项目」。

## 端口候选

路由器探测哪些端口按下面的规则决定，每次探测前都重新算一遍，所以 IDE 启动、退出或换端口都不需要重启路由器。

### 显式范围或关闭自动发现

设置了 `portStart` 或 `portCount`，或者把 `autoDiscoverPorts` 关掉，候选就是 `portStart` 到 `portStart + portCount - 1` 这一段，别的都不看：不读实例发现文件，也不读 `mcpServer.xml`。默认范围是 `64342`–`64351`，只覆盖 IntelliJ IDEA 的默认端口。

### 默认：自动发现

`autoDiscoverPorts` 默认开启，且没有显式设置范围时，候选来自两处，合并去重后按端口升序：

1. **运行中 IDE 的实例发现文件。** 较新的 IDE 构建会在 `<配置根>/discovery/` 下写 `<pid>-ide-instance.json`，`properties.mcpServerUrl` 就是它的 MCP Server 地址。一个文件要同时满足这几条才会被采信：`pid` 对应的进程还活着；JSON 完整；`mcpServerUrl` 是 `http`、主机是本机回环地址、端口在 1–65535 之间。不满足的文件整个跳过，不影响其他文件。`properties.openProjectPaths` 只用来给探测排序，不会因为项目不在里面就否定它已经打开。
2. **已安装 IDE 的配置。** 配置根目录下每个「IDE 名 + 版本号」的目录（例如 `GoLand2026.3`）都算一个已安装的 IDE；带 `-backup` 之类后缀的目录和不在下表里的产品不算。每个 IDE 贡献它的默认端口，加上各个版本 `options/mcpServer.xml` 里 `McpServerSettings` 组件记录过的 `mcpServerPort`（IDE 发现默认端口被占时会换一个并写在这里）。某个 IDE 最新版本的配置里明确写了 `enableMcpServer="false"`，它就不贡献任何端口。

没有任何可用的实例文件、配置根目录下也没有任何已识别的 IDE（包括目录不存在或读不到）时，回退到默认端口范围，保证还能找到跑在默认端口上的 IDE。

`host` 不是本机回环地址时，直接按端口范围（`portStart` 起 `portCount` 个）扫描：实例发现文件描述的是本机上的 IDE，已安装 IDE 的配置目录读到的也是本机的端口和开关，都不能套用到远程主机。

### 作用域

显式范围和关闭自动发现只约束上面的普通候选发现。

**校验历史路由缓存**不受它们影响：缓存命中时直接探测缓存里记录的那个 URL，不看候选列表，所以即使那个端口被范围排除、或者自动发现已关闭，缓存指向的 IDE 照样先被问一次。

`autoOpen` 的两条路径按该 IDE 自己的配置端口（含默认端口和 `mcpServer.xml` 记录的端口）去问，自动发现模式下再加上它的实例文件地址：启动 IDE 之前先问这个 IDE 自己的端点有没有打开该项目，启动之后等它就绪。这样即使你把范围限制得很窄，也不会因为范围里没有某个 IDE 的端口就把它重复启动一次。

### 探测顺序

所有候选同时开始探测，顺序只决定谁先发出：先是实例文件 `openProjectPaths` 里命中了目标项目的 IDE，然后是路由器已经和它握过手的端口，最后是其余。任何一个匹配就取消其他的，所以一个卡住的 IDE 不会拖住别的候选。

## IDE 默认端口与配置目录

内置 MCP Server 的默认端口从 `64342` 起、步长 20：

| IDE（配置目录前缀） | 默认端口 | IDE（配置目录前缀） | 默认端口 |
|---|---|---|---|
| `IntelliJIdea` | 64342 | `PyCharm` | 64462 |
| `CLion` | 64362 | `Rider` | 64482 |
| `DataGrip` | 64402 | `RubyMine` | 64502 |
| `GoLand` | 64422 | `RustRover` | 64522 |
| `PhpStorm` | 64442 | `WebStorm` | 64542 |

`openCommands` 和 `ideForProject` 也只接受这十个 IDE 名。配置根目录的默认位置：macOS 为 `~/Library/Application Support/JetBrains`，Linux 为 `$XDG_CONFIG_HOME/JetBrains`（未设置时 `~/.config/JetBrains`），Windows 为 `%APPDATA%\JetBrains`。要用别的目录，设 `jetbrainsConfigDir`。

## 自动打开项目

`autoOpen` 默认关闭。开启并配好 `openCommands` 后，没有 IDE 打开目标项目时，路由器会从各 IDE 的 `recentProjects.xml` 里找出曾打开过这个项目的 IDE，启动它并等到项目打开。从没在任何 IDE 里打开过的目录不会被启动。

**`openCommands`** 的键是上表的 IDE 名，值是非空字符串列表，按原样执行、不经过 shell，每个参数都支持 `~`。参数里写了 `{project}` 就替换成项目根目录，没写就把根目录追加到末尾，正好是 macOS `open … --args <目录>` 和其他平台直接可执行文件的写法。命令的输出全部丢弃，IDE 也不随路由器退出。启动器在 2 秒内退出且状态非 0 时视为启动失败。

**`ideForProject`** 的键是项目路径（支持 `~`），值是 IDE 名，用来强制指定某个项目用哪个 IDE 打开。没命中时，在打开过该项目的 IDE 里优先选 MCP Server 当前可达的，再选最近打开过它的。

**等待与提示。** 等待上限是 `openTimeout`，期间每隔几秒重读一次该 IDE 的端点（它可能因为端口被占而换了端口）。项目打开后再等 `openSettleSeconds`。返回结果末尾会附一条文本块说明项目刚打开、可能还在索引；工具列表因此变化时会发 `tools/list_changed`。

**客户端超时。** 开启自动打开后，客户端的单次工具调用超时至少要覆盖 `openTimeout + openSettleSeconds + readTimeout`，默认是 `150 + 5 + 60 = 215` 秒。

**没有 IDE 在线时。** `tools/list` 先返回 `tools.json` 里缓存的工具列表；连缓存也没有，就只返回路由器自带的 `open_project`。该工具接受 `projectPath` 参数；省略时优先使用 `defaultProject`，未配置时使用路由器当前工作目录，调用它会按上面的流程把 IDE 拉起来，再通知客户端重新拉取真正的工具列表。

## 运行时文件

默认都在 `~/.jetbrains-mcp-router/` 下：

| 文件 | 用途 | 由哪项决定 |
|---|---|---|
| `config.json` | 配置文件，启动时读一次 | `JBMCP_CONFIG` |
| `cache.json` / `cache.json.lock` | 路由缓存（项目路径 → IDE URL）及写入锁 | `cachePath` |
| `tools.json` / `tools.json.lock` | 未经 `denyTools` 过滤的工具列表缓存及写入锁 | `toolsCachePath` |
| `router.log` | 运行日志，INFO 及以上；stderr 在非 debug 下只出 WARNING 及以上 | `logFile` |

多个客户端各跑一个路由器进程时，这些文件是共享的。写 `cache.json` 和 `tools.json` 之前先拿对应的 `.lock` 文件锁，读出磁盘上的最新内容合并后再原子替换，所以一个进程的写入不会覆盖另一个进程的。想重置缓存时，先关闭正在使用路由器的客户端会话，再删除 `cache.json` 或 `tools.json`，重启后会自动重新发现；旁边的 `.lock` 文件无需删除（运行中删除持锁文件会破坏多进程互斥）。
