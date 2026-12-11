# JetBrains MCP Router

A **single stdio MCP entry point** for all JetBrains built-in MCP servers: automatically routes every tool call to the IDE that owns the active project path, so you never have to maintain per-IDE MCP entries or chase shifting ports.

> **简体中文**: [README_zh.md](README_zh.md)

## Features

- **One entry point for all JetBrains IDEs**: Run IntelliJ IDEA, GoLand, WebStorm, PyCharm, etc. side by side while configuring only one MCP server in your coding agent.
- **Merged tool catalog**: Exposes the union of tools from all connected IDEs (including IDE-specific tools such as PyCharm notebooks or RustRover inspections) and emits `tools/list_changed` when the catalog changes.
- **Port auto-discovery**: Reads installed IDEs' configuration files to discover their ports dynamically — no fixed port range guesswork, and no router restart needed if an IDE shifts ports.
- **Auto-Open closed projects**: Starts the IDE that previously opened a project and waits until it is ready, with a built-in `open_project` stand-in tool when no IDE is running yet.
- **Tool exclusion (`denyTools`)**: Hide and block specific tools (such as `execute_tool`) at the router layer across all clients.
- **Resilient by design**: Three-state probing avoids evicting routes when an IDE is merely busy; preserves IDE `isError` and `structuredContent`; shares caches safely across multiple client processes with file locks.

---

## Quick Start

### 1. Prerequisites

- Python **3.11+**
- **[uv](https://docs.astral.sh/uv/)** (provides `uvx` for zero-install execution)
- **JetBrains IDE 2025.2+** with the built-in MCP server enabled: **Settings → Tools → MCP Server → Enable MCP Server**

### 2. Configure Your Coding Agent

Add a **stdio** MCP server entry directly in your client configuration — **no clone or local install required**:

**Option A: Run from PyPI (Recommended)**

```json
{
  "command": "uvx",
  "args": ["jetbrains-mcp-router"]
}
```

**Option B: Run directly from GitHub (no clone, latest `main`)**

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

> **First-run note**: The first start fetches and caches dependencies; subsequent starts are fast. On a slow network, you can warm the cache by running the `uvx` command once in your terminal and pressing `Ctrl+C` once it waits on stdin.

#### Codex example (`~/.codex/config.toml`)

```toml
[mcp_servers.jetbrains-mcp]
command = "uvx"
args = ["jetbrains-mcp-router"]
startup_timeout_sec = 600
tool_timeout_sec = 600
```

> `startup_timeout_sec` bounds startup and initial tool discovery; `tool_timeout_sec` applies only to individual tool calls. Restart the Codex session after changing this file.

### 3. Recommended Config (Optional)

The router works out of the box with defaults. To enable **port auto-discovery**, **tool exclusion**, and **Auto-Open** across all coding agents at once, create `~/.jetbrains-mcp-router/config.json`:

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

## Core Capabilities

### Port Auto-Discovery (`autoDiscoverPorts`)

By default, the router scans 10 consecutive ports (`64342–64351`), which misses several JetBrains products. With `autoDiscoverPorts: true`, the router reads your JetBrains configuration directory on every probe:

| IDE | Default port | IDE | Default port |
|-----|--------------|-----|--------------|
| `IntelliJIdea` | 64342 | `PyCharm` | 64462 |
| `CLion` | 64362 | `Rider` | 64482 |
| `DataGrip` | 64402 | `RubyMine` | 64502 |
| `GoLand` | 64422 | `RustRover` | 64522 |
| `PhpStorm` | 64442 | `WebStorm` | 64542 |

- **Skips disabled servers**: Any IDE whose newest version sets `enableMcpServer="false"` in `options/mcpServer.xml` is skipped.
- **Tracks port reassignments**: Collects both each IDE's default port and any reassigned `mcpServerPort` recorded across its installed versions.
- **Explicit range wins**: Setting `portStart` or `portCount` explicitly takes precedence and turns off auto-discovery.
- **Config directory defaults**: macOS `~/Library/Application Support/JetBrains`, Linux `$XDG_CONFIG_HOME/JetBrains` (default `~/.config/JetBrains`), Windows `%APPDATA%\JetBrains`; override via `jetbrainsConfigDir` (verified on macOS).

### Excluded Tools (`denyTools`)

Hide and block tools you do not want agents to invoke (such as `execute_tool`):

- **Enforced on both list and call**: Excluded tools are omitted from `tools/list`, and direct calls fail immediately with `isError: true` before any routing occurs.
- **Internal probes unaffected**: The router's own `get_repositories` probes bypass `denyTools`.
- Use a JSON string array in `config.json` (`["execute_tool"]`) or a comma-separated list in `JBMCP_DENY_TOOLS`.

### Auto-Open (`autoOpen`)

Off by default. When enabled with `openCommands`, a call targeting a closed project starts the IDE that previously opened it and waits until the project is ready, all within one tool call.

- **Known & trusted projects only**: Uses JetBrains `recentProjects.xml`. Unknown directories are never launched; projects must already be trusted by the IDE so startup does not stall on a trust dialog.
- **Always opens the project root**: Subdirectory paths resolve to their enclosing project root before launching the IDE.
- **IDE selection order** (when multiple IDEs opened the project): `ideForProject` override → currently running IDE → most recently activated IDE.
  ```json
  { "ideForProject": { "/path/to/project": "GoLand" } }
  ```
- **Command execution**: Executed directly without a shell. Replaces an exact `{project}` argument if present, otherwise appends the project path at the end; on macOS, `-g` keeps the IDE in the background.
- **Waiting & notifications**: Waits up to `openTimeout` (default 150s), then settles for `openSettleSeconds` (default 5s). Appends a note block to the response indicating the project may still be indexing, and sends `tools/list_changed` if the tool union changed.
- **Client timeout sizing**: Your client's per-call timeout should accommodate at least `openTimeout + openSettleSeconds + readTimeout` (default `150 + 5 + 60 = 215` seconds).
- **Cold start with no IDE running**: Serves the cached tool union from `tools.json` when available; if no cache exists yet, exposes a built-in `open_project` tool that launches the IDE and announces the real tool list once ready.

---

## Configuration Reference

### Precedence & Rules

- **Precedence**: **Environment variable > Config file (`~/.jetbrains-mcp-router/config.json`) > Built-in default**.
- **Strict JSON types**: Use native JSON types in `config.json` (numbers, booleans, arrays, objects) and `null` to disable optional timeouts (in env vars, use `0`, `none`, `null`, `off`, or `disabled`).
- **Fault tolerance**: Unknown keys or invalid values in `config.json` log a warning and fall back to defaults; invalid environment variables still fail fast at startup.
- **No `~` expansion**: Paths are used as given.

### All Settings

| Environment variable | Config key | Default | Description |
|---|---|---|---|
| `JBMCP_PORT_START` | `portStart` | `64342` | First port for range scanning |
| `JBMCP_PORT_COUNT` | `portCount` | `10` | Number of consecutive ports to scan (at least 1) |
| `JBMCP_HOST` | `host` | `127.0.0.1` | IDE host address |
| `JBMCP_CACHE` | `cachePath` | `~/.jetbrains-mcp-router/cache.json` | Route cache file path |
| `JBMCP_DEFAULT_PROJECT` | `defaultProject` | — | Fallback project path when `projectPath` and CWD are absent |
| `JBMCP_CONNECT_TIMEOUT` | `connectTimeout` | `1.5` | HTTP connect timeout (seconds) |
| `JBMCP_READ_TIMEOUT` | `readTimeout` | `60` | Default HTTP read timeout (seconds); `0`/`none`/`null` disables |
| `JBMCP_WRITE_TIMEOUT` | `writeTimeout` | `10` | HTTP write timeout (seconds) |
| `JBMCP_POOL_TIMEOUT` | `poolTimeout` | `5` | HTTP connection-pool timeout (seconds) |
| `JBMCP_TIMEOUT_GRACE` | `timeoutGrace` | `5` | Extra seconds added when deriving HTTP timeout from a tool's `timeout` arg |
| `JBMCP_PROBE_TIMEOUT` | `probeTimeout` | `10` | Read timeout for routing probes and `tools/list` (seconds); disabling falls back `tools/list` to `readTimeout` |
| `JBMCP_PROBE_BUDGET` | `probeBudget` | `60` | Total retry budget for inconclusive probes (seconds); disable for unlimited retries |
| `JBMCP_DEBUG` | `debug` | `false` | Any non-empty env value enables debug logging |
| `JBMCP_LOG_FILE` | `logFile` | `~/.jetbrains-mcp-router/router.log` | Log file path; set to empty string to disable file logging |
| `JBMCP_CONFIG` | — | `~/.jetbrains-mcp-router/config.json` | Config file path |
| `JBMCP_AUTO_DISCOVER_PORTS` | `autoDiscoverPorts` | `false` | Enable port auto-discovery (`1`/`true`/`yes`/`on` or `0`/`false`/`no`/`off`) |
| `JBMCP_JETBRAINS_CONFIG_DIR` | `jetbrainsConfigDir` | — | Override the JetBrains configuration root directory |
| `JBMCP_DENY_TOOLS` | `denyTools` | none | Tools hidden and blocked by the router (comma-separated in env, array in JSON) |
| `JBMCP_AUTO_OPEN` | `autoOpen` | `false` | Enable Auto-Open for closed projects |
| — | `openCommands` | `{}` | Map of IDE product name to launch argv list (config file only) |
| — | `ideForProject` | `{}` | Map of project path to preferred IDE product name (config file only) |
| `JBMCP_OPEN_TIMEOUT` | `openTimeout` | `150` | Max seconds to wait for a started IDE to open the project |
| `JBMCP_OPEN_SETTLE_SECONDS` | `openSettleSeconds` | `5` | Extra settle seconds after the project opens; disable to skip |
| `JBMCP_TOOLS_CACHE` | `toolsCachePath` | `~/.jetbrains-mcp-router/tools.json` | Cached tool-union file for when no IDE is running |

### Runtime Files (`~/.jetbrains-mcp-router/`)

| File | Purpose | Override |
|---|---|---|
| `config.json` | Optional config file (read once at startup) | `JBMCP_CONFIG` |
| `cache.json` / `cache.json.lock` | Route cache (project path → IDE URL) & lock | `JBMCP_CACHE` |
| `tools.json` / `tools.json.lock` | Unfiltered tool-union cache & lock | `JBMCP_TOOLS_CACHE` |
| `router.log` | Log file (`stderr` keeps warning/error) | `JBMCP_LOG_FILE` |

---

## How It Works

### 1. Routing Pipeline

1. **Resolve project path**: `projectPath` arg → `JBMCP_DEFAULT_PROJECT` → CWD, normalized to an absolute path and injected into the forwarded arguments.
2. **Validate cache**: A cached route in `cache.json` is verified via `get_repositories`; it is evicted only if the IDE conclusively reports it no longer owns the project.
3. **Concurrent discovery**: On a cache miss, all candidate ports are probed concurrently (lowest matching port wins); restricted IDE endpoints returning HTTP `401` are skipped silently.
4. **Forward & preserve results**: Forwards `tools/call` to the matched IDE's `/stream` endpoint, preserving `isError`, `structuredContent`, and `text`/`image`/`resource` content blocks unchanged.

### 2. Three-State Probing for Busy IDEs

| Probe response | Classification | Router action |
|---|---|---|
| IDE accepts `projectPath` | Matched | Route to this IDE |
| Connection refused, path rejected, HTTP 401 | Not matched | Skip this port |
| Read timeout, dropped connection, HTTP 5xx/408/429 | Indeterminate (busy) | Retry within `probeBudget`; if exhausted, keep cached route and return an IDE-busy error without triggering Auto-Open |

### 3. Per-Call Timeout Derivation

When a tool's schema defines a numeric `timeout` parameter explicitly documented in milliseconds, the router derives the HTTP read timeout automatically while forwarding the original `timeout` untouched:

```text
router_read_timeout = timeout_ms / 1000 + timeoutGrace
```

For example, `execute_run_configuration(timeout=1200000)` uses a `1200 + 5 = 1205`s read timeout.

### 4. Multi-Process Safe Caching

Multiple coding agents can run separate router processes simultaneously. Every write to `cache.json` or `tools.json` acquires a sibling `.lock` file, merges its change into the latest on-disk state, and commits via an atomic temp-file replace. If an active IDE times out during `tools/list`, previously cached tools from other IDEs are preserved.

---

## Development & Offline Use

```sh
git clone https://github.com/YuLaiZ/jetbrains-mcp-router.git
cd jetbrains-mcp-router

# Run tests and linter
uv run pytest
uvx ruff check .

# Run from the local checkout (add --no-cache after editing source files)
uvx --from . jetbrains-mcp-router

# Run offline once dependencies and wheel are cached
uvx --offline jetbrains-mcp-router
uvx --offline --from . jetbrains-mcp-router
```

Repository layout:

```text
pyproject.toml             # Package metadata, dependencies, script entry point, ruff/pytest config
src/jetbrains_mcp_router/  # settings, ports, recent_projects, probe, cache,
                           # transport, discover, autoopen, server, cli
tests/                     # pytest test suite
```

---

## License

[Apache License 2.0](LICENSE)

Extended from [sandynz/jetbrains-mcp-servers-router](https://github.com/sandynz/jetbrains-mcp-servers-router) (Apache-2.0) and maintained independently as `jetbrains-mcp-router`.
