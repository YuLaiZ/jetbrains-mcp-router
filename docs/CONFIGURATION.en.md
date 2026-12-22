# Configuration Reference

[简体中文](https://github.com/YuLaiZ/jetbrains-mcp-router/blob/main/docs/CONFIGURATION.md) · English · [GitHub](https://github.com/YuLaiZ/jetbrains-mcp-router)

Every setting of the router can be given as an environment variable or in `config.json`; whatever neither sets falls back to the built-in default. This page lists all 24 settings, how the candidate ports are worked out, and which files the router writes at runtime.

## Sources and precedence

From highest to lowest: **environment variable → `config.json` → built-in default**. For most settings, a non-empty environment variable means the file's key for it is not looked at, and an empty string counts as unset, going on to `config.json` or the default; `JBMCP_LOG_FILE`, `JBMCP_PORT_START`, `JBMCP_PORT_COUNT`, `JBMCP_HOST` and `JBMCP_CACHE` are the exceptions, where an empty string is treated as a provided value (never falling back to `config.json`): `JBMCP_LOG_FILE=""` disables file logging, and empty numeric variables fail parsing.

- The file is `~/.jetbrains-mcp-router/config.json` by default; `JBMCP_CONFIG` moves it, and the path takes `~`.
- The file is read once at startup; later edits need a restart.
- A file that cannot be read, is not valid JSON or is not an object at the top level is ignored whole with a warning. An unknown key, or a value of the wrong type, also only warns and falls back to the default; none of this stops the router from starting.
- An environment variable that does not parse fails startup outright, for example `JBMCP_PORT_COUNT=abc`.

## How values are written

**Types are strict.** The file takes native JSON types: numbers as numbers, booleans as `true` / `false`, `denyTools` as an array of strings, `openCommands` and `ideForProject` as objects. A string such as `"portCount": "10"` is rejected.

**Settings that can be off.** `readTimeout`, `probeTimeout`, `probeBudget`, `openSettleSeconds` and `timeoutGrace` may be switched off: `null` in the file, or `0`, `none`, `null`, `off` or `disabled` in the environment (case-insensitive). What "off" means differs per setting; see the table.

**Switches.** `autoDiscoverPorts` and `autoOpen` must be booleans in the file and take `1` / `true` / `yes` / `on` and `0` / `false` / `no` / `off` in the environment. `JBMCP_DEBUG` is the exception: it keeps its original behaviour, where any non-empty value turns it on, `0` and `false` included. Leave it unset to keep debug off.

**Paths.** Every path setting expands `~`: `cachePath`, `toolsCachePath`, `defaultProject`, `logFile`, `jetbrainsConfigDir`, `JBMCP_CONFIG`, the keys of `ideForProject` and the arguments in `openCommands`.

## All settings

### Ports and host

| Environment variable | Config key | Default | Description |
|---|---|---|---|
| `JBMCP_PORT_START` | `portStart` | `64342` | First port of the range scan, an integer |
| `JBMCP_PORT_COUNT` | `portCount` | `10` | Number of ports in the range scan, at least 1 |
| `JBMCP_HOST` | `host` | `127.0.0.1` | Host the IDEs run on. Port auto-discovery is only enabled for a loopback host (`127.0.0.1`, `localhost`, `::1`) |

Setting `portStart` or `portCount` explicitly, in the environment or in the file, turns auto-discovery aside: ordinary discovery scans exactly that range. See "Candidate ports" below.

### Timeouts (seconds)

| Environment variable | Config key | Default | Description |
|---|---|---|---|
| `JBMCP_CONNECT_TIMEOUT` | `connectTimeout` | `1.5` | HTTP connect timeout, must be greater than 0 |
| `JBMCP_READ_TIMEOUT` | `readTimeout` | `60` | Default HTTP read timeout; off means no limit |
| `JBMCP_WRITE_TIMEOUT` | `writeTimeout` | `10` | HTTP write timeout, must be greater than 0 |
| `JBMCP_POOL_TIMEOUT` | `poolTimeout` | `5` | Wait for a connection from the pool, must be greater than 0 |
| `JBMCP_TIMEOUT_GRACE` | `timeoutGrace` | `5` | Seconds added on top of a tool's own `timeout` argument when deriving the read timeout; off or 0 adds nothing |
| `JBMCP_PROBE_TIMEOUT` | `probeTimeout` | `10` | Read timeout of one routing probe and of `tools/list`; off leaves probes untimed and `tools/list` on `readTimeout` |
| `JBMCP_PROBE_BUDGET` | `probeBudget` | `60` | Budget shared by every candidate in one discovery round, within which inconclusive probes are retried; off keeps retrying until a definite answer |

### Cache, paths and logging

| Environment variable | Config key | Default | Description |
|---|---|---|---|
| `JBMCP_CACHE` | `cachePath` | `~/.jetbrains-mcp-router/cache.json` | Route cache file, "project → IDE" |
| `JBMCP_TOOLS_CACHE` | `toolsCachePath` | `~/.jetbrains-mcp-router/tools.json` | Last union of tool lists, for when no IDE is running |
| `JBMCP_DEFAULT_PROJECT` | `defaultProject` | empty | Project path used when a call carries no `projectPath`; empty means the router's own working directory |
| `JBMCP_LOG_FILE` | `logFile` | `router.log` next to `cachePath` | Log file, INFO and above; empty string means no file logging |
| `JBMCP_DEBUG` | `debug` | `false` | Also logs DEBUG to stderr. Any non-empty environment value turns it on |
| `JBMCP_CONFIG` | — | `~/.jetbrains-mcp-router/config.json` | Where the config file itself is; environment variable only |

### Port discovery

| Environment variable | Config key | Default | Description |
|---|---|---|---|
| `JBMCP_AUTO_DISCOVER_PORTS` | `autoDiscoverPorts` | `true` | Take candidate ports from the discovery files of running IDEs and the installed IDEs' configuration; off scans the range only |
| `JBMCP_JETBRAINS_CONFIG_DIR` | `jetbrainsConfigDir` | empty | Root of the JetBrains configuration; empty means the platform default |

### Tools

| Environment variable | Config key | Default | Description |
|---|---|---|---|
| `JBMCP_DENY_TOOLS` | `denyTools` | empty | Tool names withheld from the client. Comma-separated in the environment, an array of strings in the file |

A named tool is left out of `tools/list`, and calling it directly is refused before any routing with an `isError` result. The router's own `get_repositories` probes are not affected.

### Opening projects

| Environment variable | Config key | Default | Description |
|---|---|---|---|
| `JBMCP_AUTO_OPEN` | `autoOpen` | `false` | When no IDE has the project open, start an IDE that opened it before and wait. Needs `openCommands` to have any effect |
| — | `openCommands` | `{}` | IDE name → argument list that starts it. File only |
| — | `ideForProject` | `{}` | Project path → IDE name, pinning which IDE opens a project. File only |
| `JBMCP_OPEN_TIMEOUT` | `openTimeout` | `150` | How long to wait for a started IDE to open the project, must be greater than 0 |
| `JBMCP_OPEN_SETTLE_SECONDS` | `openSettleSeconds` | `5` | Extra wait after the project is open, so the IDE can load it; off means no wait |

`openCommands` and `ideForProject` are described under "Opening projects" below.

## Candidate ports

Which ports the router probes is decided under the following rules, recomputed before every round of probing, so an IDE that starts, quits or moves to another port needs no restart.

### Explicit range, or discovery off

With `portStart` or `portCount` set, or `autoDiscoverPorts` off, the candidates are the ports from `portStart` to `portStart + portCount - 1` and nothing else: no discovery files, no `mcpServer.xml`. The default range is `64342`–`64351`, which covers only the default port of IntelliJ IDEA.

### Default: auto-discovery

With `autoDiscoverPorts` on, its default, and no explicit range, the candidates come from two sources, merged and deduplicated by port, in ascending order:

1. **Discovery files of running IDEs.** Newer IDE builds write `<pid>-ide-instance.json` under `<config root>/discovery/`; `properties.mcpServerUrl` is the address of that IDE's MCP server. A file counts only when all of this holds: a process still runs under its `pid`; the JSON is intact; `mcpServerUrl` is `http`, on a loopback host, with a port between 1 and 65535. A file that fails any of these is skipped whole and holds up nothing else. `properties.openProjectPaths` only orders the probes; a project missing from it is not taken as closed.
2. **Configuration of installed IDEs.** Every directory under the config root named "IDE name + version", such as `GoLand2026.3`, is an installed IDE; directories with a suffix like `-backup`, and products not in the table below, are not. Each IDE contributes its default port plus every `mcpServerPort` recorded in any of its versions' `options/mcpServer.xml` (`McpServerSettings` component), which is where an IDE writes the port it moved to when the default was taken. An IDE whose newest version says `enableMcpServer="false"` contributes nothing.

When there is no usable discovery file and no recognised IDE under the config root (the directory may be missing or unreadable), the default port range is used after all, so an IDE on a default port is still found.

With a `host` that is not loopback, the configured port range (`portCount` ports from `portStart`) is used outright: the discovery files describe IDEs on this machine, and the installed IDEs' configuration yields this machine's ports and switches, neither of which says anything about the remote host.

### Scope

An explicit range and discovery off constrain ordinary discovery only.

**Checking a cached route** is not subject to them: a cache hit probes the URL the cache records, without consulting the candidate list, so the IDE the cache points to is asked first all the same when its port lies outside the range or discovery is off.

The two paths around `autoOpen` go by that IDE's configured ports (default and `mcpServer.xml`) directly, plus its discovery file in auto-discovery mode: asking the IDE's own endpoints whether it already has the project open before starting it, and waiting for it after the start. A narrow range therefore does not make the router start an IDE a second time merely because the range stops short of its port.

### Probe order

Every candidate is probed at once; the order only decides which probe goes out first: IDEs whose discovery file's `openProjectPaths` names the project, then ports the router already holds a session with, then the rest. The first match cancels the others, so a stuck IDE holds nobody up.

## Default ports and config directory

The built-in MCP servers default to ports from `64342` in steps of 20:

| IDE (config directory prefix) | Default port | IDE (config directory prefix) | Default port |
|---|---|---|---|
| `IntelliJIdea` | 64342 | `PyCharm` | 64462 |
| `CLion` | 64362 | `Rider` | 64482 |
| `DataGrip` | 64402 | `RubyMine` | 64502 |
| `GoLand` | 64422 | `RustRover` | 64522 |
| `PhpStorm` | 64442 | `WebStorm` | 64542 |

These ten names are also the only IDE names `openCommands` and `ideForProject` accept. The config root defaults to `~/Library/Application Support/JetBrains` on macOS, `$XDG_CONFIG_HOME/JetBrains` on Linux (`~/.config/JetBrains` when unset) and `%APPDATA%\JetBrains` on Windows. Set `jetbrainsConfigDir` to use another one.

## Opening projects

`autoOpen` is off by default. With it on and `openCommands` filled in, a call for a project no IDE has open makes the router look through the IDEs' `recentProjects.xml`, pick an IDE that opened the project before, start it and wait until the project is open. A directory no IDE has ever opened is never launched.

**`openCommands`** maps an IDE name from the table to a non-empty list of argument strings. It runs as given, not through a shell, and every argument expands `~`. An argument `{project}` is replaced by the project root; without one the root is appended, which is what `open … --args <directory>` on macOS and a bare executable elsewhere expect. The command's output is dropped and the IDE does not go down with the router. A launcher that exits within 2 seconds with a non-zero status counts as a failed start.

**`ideForProject`** maps a project path (with `~`) to an IDE name and pins which IDE opens it. Without a match, of the IDEs that opened the project before, one whose MCP server answers right now is preferred over one that would have to be started, then the one that used it most recently.

**Waiting and notices.** The wait is bounded by `openTimeout`, during which the IDE's endpoints are re-read every few seconds (it may have moved ports because the default was taken). Once the project is open, `openSettleSeconds` is waited on top. A text block is appended to the result saying the project was just opened and may still be indexing, and `tools/list_changed` goes out if the tool list changed because of it.

**Client timeouts.** With auto-open on, the client's per-call timeout should cover at least `openTimeout + openSettleSeconds + readTimeout`, by default `150 + 5 + 60 = 215` seconds.

**When no IDE runs.** `tools/list` first returns the list cached in `tools.json`; with no cache either, it returns only the router's own `open_project`. It accepts a `projectPath` argument (falling back to `defaultProject`, or the router's working directory if unset); calling it starts an IDE as above and then tells the client to fetch the real tool list.

## Runtime files

All under `~/.jetbrains-mcp-router/` by default:

| File | Purpose | Decided by |
|---|---|---|
| `config.json` | Config file, read once at startup | `JBMCP_CONFIG` |
| `cache.json` / `cache.json.lock` | Route cache (project path → IDE URL) and its write lock | `cachePath` |
| `tools.json` / `tools.json.lock` | Tool list before `denyTools` is applied, and its write lock | `toolsCachePath` |
| `router.log` | Log file, INFO and above; stderr carries WARNING and above unless debug is on | `logFile` |

When several clients each run their own router process, these files are shared. Before writing `cache.json` or `tools.json` a process takes the matching `.lock` file lock, reads what is on disk at the moment, merges its change into that and replaces the file atomically, so one process's write does not clobber another's. To reset the caches, close client sessions using the router first, then delete `cache.json` or `tools.json` so they are rediscovered on restart; leave the adjacent `.lock` files alone (removing a held lock file can break multi-process mutual exclusion).
