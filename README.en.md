# JetBrains MCP Router

[![PyPI version](https://img.shields.io/pypi/v/jetbrains-mcp-router)](https://pypi.org/project/jetbrains-mcp-router/) [![Python versions](https://img.shields.io/pypi/pyversions/jetbrains-mcp-router)](https://pypi.org/project/jetbrains-mcp-router/) [![CI](https://img.shields.io/github/actions/workflow/status/YuLaiZ/jetbrains-mcp-router/ci.yml)](https://github.com/YuLaiZ/jetbrains-mcp-router/actions/workflows/ci.yml) [![License: Apache-2.0](https://img.shields.io/badge/License-Apache--2.0-blue.svg)](https://github.com/YuLaiZ/jetbrains-mcp-router/blob/main/LICENSE)

[简体中文](https://github.com/YuLaiZ/jetbrains-mcp-router/blob/main/README.md) · English · [GitHub](https://github.com/YuLaiZ/jetbrains-mcp-router)

![Three AI assistants deliver code parcels to an orange robot that sorts them for IntelliJ IDEA, GoLand, and WebStorm](https://raw.githubusercontent.com/YuLaiZ/jetbrains-mcp-router/main/assets/router.webp)

**You already have IDEA, GoLand, and WebStorm open—why does your coding agent still need one MCP entry per IDE?**

Every JetBrains IDE ships its own built-in MCP server, each on a different port. Adding them one by one in Claude Code, Codex, or Cursor is tedious enough; when an IDE switches ports or you move to another machine, you get to do it all over again.

**One entry for every JetBrains IDE.** JetBrains MCP Router sits behind a single stdio MCP server: it picks the IDE that has `projectPath` open and forwards the call there, exposes the union of every online IDE's tools, and can start an IDE when no IDE has the project open. The client configures this one entry and nothing else.

---

## Highlights

- **Unified tool list across IDEs.** The tool list is the union of all responding IDEs—PyCharm notebooks and RustRover inspections included—and a `tools/list_changed` notice goes out when starting an IDE changes it.
- **Finds old and new IDEs, even after a port change.** By default, running IDEs' discovery files and installed IDEs' `mcpServer.xml` are merged into the candidate ports, with the default port table filling in older builds; if an IDE moves to another port, the router picks it up without a restart.
- **A busy IDE is not mistaken for a closed one.** Probing has three outcomes (matched / not matched / inconclusive), and inconclusive ones are retried within `probeBudget`. When the budget runs out, the router reports "IDE busy" and keeps the cached route instead of dropping it or starting an IDE by mistake.
- **Read-only retries only—writes never run twice.** When a connection drops or a session expires, only plain reads such as `tools/list` are replayed once; everything else fails immediately with an error stating the outcome is unknown and to check before retrying.
- **Project closed? Start the IDE for you (optional).** With `autoOpen` on, the router launches an IDE that opened the project before and waits until it is ready. When no IDE is running, it serves the cached tool list first; only when no cached list exists either does it fall back to the built-in `open_project`.

---

## Quick Start

You need Python 3.11+, [uv](https://docs.astral.sh/uv/) and a JetBrains IDE 2025.2+ with its built-in MCP server enabled: **Settings → AI → MCP Server** (**Settings → Tools → MCP Server** on some versions), then tick Enable MCP Server.

Add one stdio server to your coding agent's MCP configuration. No clone, no manual install:

```json
{
  "command": "uvx",
  "args": ["jetbrains-mcp-router"]
}
```

The configuration above reuses the cached version for faster startup. **Want the router to check for and use the latest version from PyPI on every launch?** Set `args` to `["jetbrains-mcp-router@latest"]`. This also works in the Codex example below. The network check may slow down startup.

Pass the project's absolute path as `projectPath` when calling a tool. Without it the router goes by its own working directory, which need not be the project you meant. On a slow network, run the same `uvx` command once in a terminal to warm the cache and press `Ctrl+C` once it sits waiting on stdin.

<details>
<summary>Codex (<code>~/.codex/config.toml</code>)</summary>

```toml
[mcp_servers.jetbrains-mcp]
command = "uvx"
args = ["jetbrains-mcp-router"]
startup_timeout_sec = 600
tool_timeout_sec = 600
```

`startup_timeout_sec` bounds startup and the first tool listing; `tool_timeout_sec` applies to a single tool call. Restart the Codex session after editing the file.

</details>

<details>
<summary>Run the latest <code>main</code> straight from GitHub (no clone)</summary>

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
<summary>Recommended <code>config.json</code>: deny tools, auto-open projects</summary>

Create `~/.jetbrains-mcp-router/config.json`; every client shares it. Port auto-discovery is already on by default, so only list what you want to change:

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

`openCommands` maps an IDE name to the command that starts it; it runs as given, not through a shell. An argument `{project}` is replaced by the project root, otherwise the root is appended. On macOS, `open -g` keeps the IDE in the background. With `autoOpen` on, set the client's per-call timeout to at least `openTimeout + openSettleSeconds + readTimeout` (`150 + 5 + 60 = 215` seconds by default).

</details>

---

## How Routing Works

1. **Resolve the project path**: the `projectPath` argument → the `defaultProject` setting → the current working directory, normalised to an absolute path and injected into the forwarded arguments.
2. **Check the cache**: `cache.json` holds "project → IDE" routes. A cached route is confirmed with `get_repositories` first; it is dropped only when the IDE itself says the project is not open.
3. **Probe concurrently**: on a cache miss every candidate port is probed at once, and the first match ends it. Ports of running IDEs whose `openProjectPaths` names the project, and ports the router already holds a session with, go first without blocking the remaining candidates.
4. **Forward**: `tools/call` goes to the matched IDE's `/stream`, and `isError`, `structuredContent` and every content block come back to the client as they were.

Concurrent calls for the same project share one round of probing and each forwards on its own; cancelling one caller leaves the others their result. The handshake checks that the other side really is an MCP server, records the protocol version it settled on, and applies it per the spec on later requests (sending the `MCP-Protocol-Version` header only for `2025-06-18` and later).

What a probe makes of the IDE's reaction:

| IDE reaction | Outcome | Router action |
|---|---|---|
| Accepts `projectPath` | Matched | Route to this IDE |
| Connection refused, IDE says the project is not open, HTTP 401 | Not matched | Skip this port |
| Read timeout, connection cut, HTTP 5xx / 408 / 429 | Inconclusive (IDE busy) | Retry within `probeBudget`; when it runs out, keep the cache and return an "IDE busy" error |

Handshake checks, protocol negotiation, the protection against repeating non-idempotent tools and the cache file lock are covered in [How It Works](https://github.com/YuLaiZ/jetbrains-mcp-router/blob/main/docs/ARCHITECTURE.en.md).

---

## Configuration

Environment variables take precedence over `~/.jetbrains-mcp-router/config.json`; whatever neither sets falls back to the built-in default. All 24 settings with their names, defaults and accepted spellings, the rules that decide which ports are probed, and the runtime files are in the [Configuration Reference](https://github.com/YuLaiZ/jetbrains-mcp-router/blob/main/docs/CONFIGURATION.en.md).

---

## Troubleshooting

- **How do I upgrade to the latest version?** If your client runs `uvx jetbrains-mcp-router`, restarting it may reuse a cached version. Run `uvx jetbrains-mcp-router@latest` once in a terminal to refresh the cache. When installation finishes and the router waits for input, press `Ctrl+C` to exit, then restart your AI client. Keep the original launch command.
- **Cannot reach an IDE / no ports found**: make sure **Enable MCP Server** is ticked in the IDE, then check `~/.jetbrains-mcp-router/router.log`. For more detail, set `JBMCP_DEBUG=1` to emit DEBUG logs to stderr.
- **"IDE busy" error**: usually the IDE is indexing or responding slowly. The router keeps its cached route instead of dropping it; retry in a moment, or increase `probeBudget` / `probeTimeout`.
- **`autoOpen` times out**: check whether the IDE is stopped at a "Trust Project" dialog or has its MCP server switched off in the newest version. Also confirm the client's per-call timeout exceeds `openTimeout + openSettleSeconds + readTimeout`.
- **Reset route or tool caches**: close client sessions using the router first, then delete `~/.jetbrains-mcp-router/cache.json` or `tools.json` so they are rediscovered on restart. Leave the adjacent `.lock` files alone.

---

## Development & Offline Use

```sh
git clone https://github.com/YuLaiZ/jetbrains-mcp-router.git
cd jetbrains-mcp-router

# Tests and lint
uv run pytest
uvx ruff check .

# Run from the local checkout; add --no-cache after editing source files
uvx --from . jetbrains-mcp-router

# Run offline once dependencies and the wheel are cached
uvx --offline jetbrains-mcp-router
```

---

## Guides

[Configuration](https://github.com/YuLaiZ/jetbrains-mcp-router/blob/main/docs/CONFIGURATION.en.md) · [How It Works](https://github.com/YuLaiZ/jetbrains-mcp-router/blob/main/docs/ARCHITECTURE.en.md) · [Changelog](https://github.com/YuLaiZ/jetbrains-mcp-router/blob/main/CHANGELOG.md) · [简体中文](https://github.com/YuLaiZ/jetbrains-mcp-router/blob/main/README.md)

## License

[Apache License 2.0](https://github.com/YuLaiZ/jetbrains-mcp-router/blob/main/LICENSE). Extended from [sandynz/jetbrains-mcp-servers-router](https://github.com/sandynz/jetbrains-mcp-servers-router) (Apache-2.0) and maintained independently as `jetbrains-mcp-router`.
