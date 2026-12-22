# How It Works

[简体中文](https://github.com/YuLaiZ/jetbrains-mcp-router/blob/main/docs/ARCHITECTURE.md) · English · [GitHub](https://github.com/YuLaiZ/jetbrains-mcp-router)

To the client the router is one stdio MCP server; to the IDEs it is a client of several JetBrains MCP Streamable HTTP endpoints. This page explains how a tool call reaches the right IDE, and what keeps the router correct when an IDE is busy, drops a connection, restarts or runs a different protocol version. Settings are covered in the [Configuration Reference](https://github.com/YuLaiZ/jetbrains-mcp-router/blob/main/docs/CONFIGURATION.en.md).

## Modules

| Module | Responsibility |
|---|---|
| `settings.py` | The `Settings` dataclass; parsing, validating and loading the 24 settings |
| `ports.py` | Candidate ports: discovery files, `mcpServer.xml`, the default port table, PID liveness |
| `recent_projects.py` | Reads the IDEs' `recentProjects.xml` to find the IDEs that opened a project |
| `probe.py` | The `ProbeResult` outcomes, the exception types, and `_classify_probe_failure()` that maps a failure to one |
| `transport.py` | HTTP client, handshake, session and protocol version, `_post()`, timeout derivation and its snapshot |
| `discover.py` | Asks one IDE whether it has a project open, retries within the budget, discovers concurrently |
| `autoopen.py` | Routing entry point: cache check, discovery, auto-open, single-flight, starting an IDE and waiting |
| `cache.py` | Path normalisation, route cache and tool-list cache, file lock, atomic writes |
| `server.py` | The MCP server: `tools/list` union, `tools/call` forwarding, the `open_project` stand-in, `tools/list_changed` |
| `cli.py` | Entry point: load settings, logging, start the stdio server, shutdown order |

## Routing pipeline

A `tools/call` passes through these steps:

1. **Refuse denied tools.** A name in `denyTools` returns `isError` at once; no port is probed.
2. **Resolve the project path.** The `projectPath` argument → the `defaultProject` setting → the current working directory, `resolve()`d to an absolute path and written back into the arguments.
3. **Route (single-flight).** `_resolve_route()` keys on the normalised project path: of the concurrent calls for one project, the first starts the routing task and the others wait on it, so the ports are probed once and an IDE is started once. Each waiter waits behind `asyncio.shield()`, so one caller being cancelled leaves the others their result; only when the last waiter is gone is the task cancelled, which matters with `probeBudget` off, where it would otherwise probe forever. The entry is removed when the task is done and an exception nobody saw is consumed there. Every call receives the same IDE address and forwards on its own.
4. **Check the cache.** When `cache.json` holds a route for the project, that IDE is probed once. A match is used as is; inconclusive (the IDE is busy) raises `IdeBusyError` and keeps the cache untouched rather than re-probing every port; only the IDE's own word that it no longer has the project open clears the session with it and the cache entry, and moves on.
5. **Discover.** `_discover_ide()` probes every candidate at once and cancels the rest as soon as one matches; if several of the results in by then match, the lowest port wins. No match but some inconclusive raises `IdeBusyError`, since that is no evidence the project is closed. Only when every candidate conclusively does not have it does it return nothing.
6. **Auto-open.** Only then is starting an IDE considered: the IDEs whose `recentProjects.xml` lists the project, start and wait (see "Opening projects"). With `autoOpen` off or no IDE that knows the project, the error says which endpoints were scanned and which IDE opened it last.
7. **Store and forward.** The route goes back into `cache.json`, then `tools/call` is posted to the matched IDE's `/stream` with a read timeout derived from the tool's `timeout` argument where possible (see below). The result goes to the client through `_to_call_tool_result()`; if this call started an IDE, a text block about possible indexing is appended, and the tool list is refreshed in the background with a `tools/list_changed` notice where it changed.

Routing and call durations are logged at DEBUG as `elapsed_ms`, to tell a slow IDE from a slow route to it.

## Three-state probing and the handshake check

A probe is one `tools/call` to the IDE for the tool `get_repositories` with `projectPath` set. It ends in one of three outcomes:

| Outcome | Meaning |
|---|---|
| `MATCHED` | The IDE accepted the project |
| `NOT_MATCHED` | Nothing listens on the port, it is not an MCP server, or the IDE says it does not have the project open |
| `INDETERMINATE` | The connection was made but no definite answer came: read timeout, connection cut, HTTP 5xx / 408 / 429, or an error of the IDE's own |

**Reading `isError`.** An `isError: true` answer is not read as "not matched" across the board; it depends on what the IDE said about its open projects. A list that names the project means it has the project open and could not say so: inconclusive. A list without it, empty included, is not matched. No list but the text `doesn't correspond to any open project` is the IDE's own word: not matched. Anything else is an internal error: inconclusive. The list is read from the newer `structuredContent.projects` as well as from the JSON some builds embed after `"Currently open projects:"`.

**Classifying a failure.** `_classify_probe_failure()` applies these rules in order:

- Not an MCP server (`NotAnMcpServerError`): inconclusive when the router holds a session with the port or an earlier attempt in the same probe was already inconclusive (the IDE's MCP server may be starting or stopping); otherwise not matched.
- An HTTP error status: 5xx, 408 and 429 are inconclusive, everything else (401 included, an IDE's restricted endpoint) is not matched.
- A read timeout is inconclusive: the connection was made and nothing answered in time, which is what a busy IDE looks like.
- A connection cut after it was made (`RemoteProtocolError`) is inconclusive: an empty port cannot do that.
- Once an attempt of the same probe was inconclusive (`inconclusive_before`), later connection failures are inconclusive too: an overloaded IDE goes from not answering to not accepting, which is no sign the project was closed.
- A connect timeout on a port the router holds a session with is inconclusive off Windows, where an empty port refuses at once rather than timing out; on Windows such a port times out too, so there it says nothing.
- Anything else is not matched.

**Retrying within the budget.** `_probe_project()` retries an inconclusive outcome within `probeBudget`, one second apart, the last attempt shortened to what is left, and leaves early through the `stop` event once a sibling probe matched. When the budget runs out still inconclusive, one warning is logged and the outcome stays inconclusive.

**The handshake check.** Before any request goes out, `_initialize()` runs with `protocolVersion` fixed at `2024-11-05` and `clientInfo` carrying the package version. The JSON-RPC result is taken from a JSON or an SSE body and checked: `serverInfo.name` must be a string and `capabilities.tools` an object. A body that is no JSON-RPC, a JSON-RPC error, or a failed check raises `NotAnMcpServerError`. Once the check passes, `notifications/initialized` is sent using the candidate session ID and protocol version from that handshake; only after the notification succeeds are they recorded as the active session state for that IDE. A failed handshake ends the call whatever the failure; nothing is sent to that port. The exception is converted by type into the same exceptions a request raises (connection error, timeout, HTTP error, not an MCP server), so probing classifies them with the same rules.

## Protection against repeating non-idempotent tools

A connection the IDE cut (`RemoteProtocolError`) and an HTTP 404 (the session is gone, usually because the IDE restarted) both mean what was settled with the IDE is stale, so `_post()` calls `_clear_session()` first. After that only a **plain read** is sent again, after a fresh handshake, once: `tools/list`, and `tools/call` for `get_repositories`. Any other tool may have been carried out before the connection went, and sending it again would carry it out twice, so the call fails with a `ConnectionError` whose message says `Outcome unknown; check before retrying.` and leaves the decision to the caller.

## IDE protocol version negotiation

The version the router asks for is pinned to `2024-11-05` rather than taken from the SDK's `LATEST_PROTOCOL_VERSION`, which moves with each SDK release and names versions older IDEs have never heard of. The `protocolVersion` each IDE returns in its handshake is recorded per IDE address; later requests follow the spec in that the `MCP-Protocol-Version` header goes in only from `2025-06-18` on, as earlier versions do not know the header. Session ID and protocol version are cleared together by `_clear_session()`, triggered by the 404 / cut connection in `_post()` and by a cached route going invalid; the next request shakes hands and negotiates afresh, and IDEs do not affect one another.

## Timeout derivation and its snapshot

Many IDE tools take a `timeout` argument in milliseconds. The router reads it off the `inputSchema` in `tools/list`: when `properties.timeout` exists, is typed `integer` or `number`, and its description mentions `milliseconds`, `millisecond` or ` ms`, the tool is recorded as "milliseconds". On a call whose `args.timeout` is a number and whose tool is so recorded, the read timeout is

```text
router_read_timeout = timeout_ms / 1000 + timeoutGrace
```

and the `timeout` argument itself is forwarded untouched; a `timeout` of 0 or less means no limit. A tool recorded as "unclear" (some IDE's definition of a shared name does not qualify), or one not yet classified, gets the default `readTimeout` and a warning instead of a derived value.

The classification lives in one snapshot, `_timeout_is_ms`, which is **replaced as a whole** each time a tool list is settled rather than edited entry by entry, so a tool the IDEs no longer offer does not keep an old classification, and a failure on the way leaves the previous snapshot as it was. Within one snapshot, any definition that is unclear makes the tool unclear, whatever order the lists arrive in. `handle_list_tools()` tells five cases apart:

| Case | Snapshot |
|---|---|
| Every IDE that is there gave its list | Rebuilt from all definitions of this round |
| An IDE is there but gave no list | Existing "unclear" verdicts are kept, and definitions filled in from the file take part; a temporarily busy IDE must not lose a conflict |
| No IDE is there, cache only | Restored from the definitions in the file, keeping "unclear" |
| Only the router's own `open_project` offered | Not an IDE tool refresh; the snapshot is left alone |
| Fetching or validation failed | The exception is raised before the replacement; the old snapshot stays |

When the `inputSchema` of a tool name differs between IDEs, a DEBUG line is logged; the first definition is kept and the others are only read for the timeout classification.

## Tool list and result pass-through

**`tools/list`** is sent to every candidate at once, with `probeTimeout` as the read timeout (`readTimeout` when that is off). Every definition goes through `types.Tool.model_validate()` with all of its fields kept, `annotations` and `outputSchema` included, so the client sees what it would with a direct connection; a definition that does not read as a whole is reduced to name, description and `inputSchema`. The first definition of a name is kept; `outputSchema` is the exception: it stays only where every IDE offering the tool declares the very same one, is left out as soon as one gives none or a different one, and once left out a later IDE agreeing with the first does not bring it back — a client's SDK validates `structuredContent` against the `outputSchema` it was given, while which IDE a call goes to is decided by `projectPath`. It is left out before the cache is written, so `tools.json` says what the client got. Each complete round decides afresh by the definitions it received; while an IDE is silent, a conflict confirmed before keeps the schema conservatively left out — the silent IDE may be the very one giving the other `outputSchema` — until a complete round hears from every IDE and finds them agreed. An IDE that is there but gave no list counts as silent, in which case the cache is written by merging (see below). With no IDE running the list comes from `tools.json`; with no cache either and `autoOpen` on, `open_project` alone is offered, otherwise the call fails. `denyTools` is applied at the very end, so it covers every source.

**`tools/call`** results are read with `types.CallToolResult.model_validate()`, so every content block the protocol defines (`text`, `image`, `audio`, `resource`, `resource_link`) and `_meta` go through as they came; `isError` is set only when the IDE gave a literal `true`, and `structuredContent` kept only when it is an object, so a failure on the IDE side (unknown tool, rejected `projectPath`) reaches the client as a failure rather than as "success plus an error text". A result without `content`, or with a block the SDK cannot read, is wrapped whole as JSON text; nothing is dropped for not being understood.

An exception from a call is turned by `_on_call_tool()` into an `isError` result carrying the exception's message, so the client sees a readable tool failure instead of a protocol error. `tools/list_changed` is sent by the router itself: after an IDE was started the list is taken afresh in the background, compared, tool names and each tool's `outputSchema` alike, with what the client last got, and the notice goes out only on a change; one refresh runs per client session and IDE at a time. On shutdown these background tasks are cancelled and awaited before the HTTP client closes, or a notice in flight would fail silently inside the closed client.

## Multi-process cache and file lock

Every agent session runs its own router process, and all of them share `cache.json` and `tools.json`. Before writing, a process takes the matching `.lock` file lock (`fcntl.flock` on POSIX, `msvcrt.locking` polled on Windows). Each route-cache write merges **one** change into what is on disk at the moment rather than writing back this process's whole in-memory copy, which would drop routes other processes added and bring back ones they removed. The tool-list cache is written whole, last writer wins, and merged with the file only when some IDE was silent, this round's tools winning and the rest kept. Everything lands through "temporary file → `os.replace`", so a reader sees either the old or the new content. A damaged file counts as empty: the caches are shortcuts, and what is missing is discovered again.

## Opening projects

With `autoOpen` on, when discovery finds no IDE with the project open:

1. The IDEs whose `recentProjects.xml` lists the project are collected, and the project root they recorded is what gets opened (a subdirectory opens its root).
2. The IDE is chosen: `ideForProject` decides when it names the project; otherwise of the candidates, one whose MCP server answers right now is preferred over one that would have to be started, then the one that used the project most recently.
3. That IDE's own endpoints (configured ports, plus its discovery file in auto-discovery mode) are asked first whether it already has the project open, so a range scan that missed it does not start it a second time. Inconclusive here raises `IdeBusyError` as well; nothing is started.
4. If the IDE's newest configuration switches its MCP server off, or `openCommands` has no command for it, the call fails with the reason.
5. Starting is single-flight too: concurrent calls for one project start it once. The command runs as an argument list without a shell and the IDE outlives the router; a launcher that exits within 2 seconds with a non-zero status counts as a failure.
6. Waiting asks only that IDE's endpoints, one round every 0.5 seconds and the endpoint list re-read every 3 seconds (it may have moved ports), bounded by `openTimeout`. An IDE that has just started is slow and rejects what it accepts a moment later, so a rejection or a timeout here does not count against it the way it does in discovery. A timeout fails with a hint about a trust dialog or the MCP server being off.
7. After the project is open, `openSettleSeconds` is waited, the result carries an indexing note, and the tool list is refreshed in the background.

## Development, tests and offline use

```sh
git clone https://github.com/YuLaiZ/jetbrains-mcp-router.git
cd jetbrains-mcp-router

uv run pytest            # pytest + pytest-asyncio, asyncio_mode = auto
uvx ruff check .         # as configured under [tool.ruff] in pyproject.toml

uvx --from . jetbrains-mcp-router            # run from the checkout
uvx --no-cache --from . jetbrains-mcp-router # rebuild after editing source files
uvx --offline jetbrains-mcp-router           # offline once dependencies and wheel are cached
```

The version has one source: the package's `__init__.py` reads the installed distribution's version through `importlib.metadata`, and every place that names one takes it from there, the handshake's `serverInfo.version` and the `clientInfo` sent to IDEs included. Running straight from the source tree with no distribution installed gives `unknown`.

Repository layout:

```text
pyproject.toml             # package metadata, dependencies, entry point, ruff and pytest config
src/jetbrains_mcp_router/  # the ten modules above
tests/                     # pytest suite
scripts/                   # the stdio smoke test of the built wheel, run in CI and after a release
docs/                      # configuration reference and this page
```

The HTTP client that talks to the IDEs is created with `trust_env=False` and does not inherit proxy environment variables: the target is a local IDE, and an `ALL_PROXY=socks5://…` would crash startup outright without SOCKS support installed.
