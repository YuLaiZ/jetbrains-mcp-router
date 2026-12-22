"""MCP server: collect the tool list from all responding IDEs and route each tool call."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import Coroutine
from pathlib import Path
from typing import Any

from mcp import UrlElicitationRequiredError, types
from mcp.server import Server
from mcp.server.session import ServerSession

from . import __version__, autoopen, transport
from .cache import _load_tools_cache, _store_tools_cache
from .ports import _candidate_ports, _scanned_ports_description
from .probe import (
    IdeHTTPError,
    NotAnMcpServerError,
    ProbeResult,
    _classify_probe_failure,
    _log_http_failure,
)
from .recent_projects import _recent_projects_for, _stream_url
from .settings import _TIMEOUT_UNSET, settings
from .transport import (
    _post,
    _remember_tool_timeout_semantics,
    _resolve_tool_read_timeout,
    _tool_from_ide,
)

log = logging.getLogger("jetbrains-mcp-router")

_listed_tools: frozenset[str] = frozenset()  # the tool names returned to the client last time
_stand_in_listed = False  # the list given out last time was the router's own open_project


# The one tool the router has of its own. It stands in for the IDEs' tools when there
# are none to be had and an IDE could be started for the project, see handle_list_tools();
# _open_project_tool() answers it. Its name is free for an IDE to use at any other time.
_OPEN_PROJECT_TOOL = types.Tool(
    name="open_project",
    description=(
        "No IDE is running, so none of the IDE's tools can be offered yet. Call this "
        "with the project's path to start the IDE that opened that project before, and "
        "to wait until it has the project open. The IDE's tools then take the place of "
        "this one and the client fetches them, after which the tool you wanted can be "
        "called. Nothing is started for a project that no IDE has opened before."
    ),
    inputSchema={
        "type": "object",
        "properties": {
            "projectPath": {
                "type": "string",
                "description": (
                    "Absolute path of the project, or of a folder inside it. "
                    "Defaults to the router's working directory."
                ),
            }
        },
    },
    annotations=types.ToolAnnotations(
        title="Open a project",
        readOnlyHint=False,
        destructiveHint=False,  # it starts an IDE, and undoes nothing
        idempotentHint=True,  # a project that is open already is left as it is
        openWorldHint=False,
    ),
)


async def handle_list_tools() -> list[types.Tool]:
    """Return the union of tool lists from all responding IDEs.

    Different JetBrains IDEs expose IDE-specific tools (e.g. ``runNotebookCell``
    in PyCharm, ``run_inspection_kts`` in RustRover). Returning the union ensures
    the coding agent can see and invoke all available tools regardless of which
    IDE happens to respond first.

    All candidate ports are probed concurrently to avoid sequential timeouts on
    dead ports (each dead port takes ~2 s on Windows; sequential × 8 dead = 16+ s).

    When no IDE answers at all, the union from the last time one did is returned in
    its place, so that the client has a tool list before the first IDE is started.
    Should there be no such union either, the router's own ``open_project`` stands in
    when Auto-Open is on, and only then: it is the one call that can start an IDE.
    """
    global _listed_tools, _stand_in_listed
    seen: dict[str, types.Tool] = {}  # name → Tool (first schema wins for duplicates)
    offering_stand_in = False  # the router's own open_project is what is offered
    # Sent to every candidate port, dead or alive, so it waits no longer than a probe.
    list_read_timeout: float | None | object = (
        _TIMEOUT_UNSET if settings.probe_timeout_seconds is None else settings.probe_timeout_seconds
    )

    async def _fetch_from(port: int) -> tuple[list[dict], bool]:
        """The tools of the IDE at ``port``, and whether it may have more than it gave.

        Most ports have nothing to ask, which leaves the second value false. An IDE
        that is there but did not answer in time, or failed, may hold tools of its own
        that are missing from what the other IDEs gave, which leaves it true. A port
        that cannot even be connected to is judged as a routing probe judges it, see
        :func:`_classify_probe_failure`.
        """
        url = _stream_url(port)
        ide_known_there = url in transport._session_ids
        try:
            result = await _post(url, "tools/list", {}, read_timeout=list_read_timeout)
            tools = result.get("tools", [])
            log.info("Collected %d tools from port %d", len(tools), port)
            return tools, False
        except (ConnectionError, TimeoutError, NotAnMcpServerError) as exc:
            log.debug("tools/list at port %d unreachable: %s", port, exc)
            short = _classify_probe_failure(exc, ide_known_there=ide_known_there)
            return [], short is ProbeResult.INDETERMINATE
        except IdeHTTPError as exc:
            _log_http_failure(f"tools/list at port {port}", exc.status_code)
            return [], _classify_probe_failure(exc) is ProbeResult.INDETERMINATE
        except Exception as exc:
            log.warning("tools/list at port %d failed unexpectedly: %s", port, exc)
            return [], True

    ports = _candidate_ports()
    fetched = await asyncio.gather(
        *(_fetch_from(p) for p in ports),
        return_exceptions=False,
    )
    for tools, _ in fetched:
        for t in tools:
            tool = _tool_from_ide(t)
            _remember_tool_timeout_semantics(tool.name, tool.input_schema)
            if tool.name not in seen:
                seen[tool.name] = tool
    silent = sum(1 for _, short in fetched if short)  # ports with an IDE that gave nothing

    if seen:
        collected = frozenset(seen)
        # Another router process may hold the file's lock: wait for it away from the
        # event loop. What an IDE that stayed silent may have held is kept from the file.
        seen = await asyncio.to_thread(_store_tools_cache, seen, complete=not silent)
        for name in seen.keys() - collected:
            _remember_tool_timeout_semantics(name, seen[name].input_schema)
        if silent and len(seen) > len(collected):
            log.info(
                "%d port(s) with an IDE gave no list; kept %d tool(s) from the file "
                "that no IDE gave this time",
                silent,
                len(seen) - len(collected),
            )
    else:
        seen = _load_tools_cache()
    if not seen:
        if not settings.auto_open:
            raise RuntimeError(
                f"No JetBrains IDE found. {_scanned_ports_description(ports)} "
                "Start an IDE with MCP server enabled."
            )
        # Nothing to offer and no list to stand in: without one tool the client has
        # no call to make, and so no way to get an IDE started. The router's own tool
        # is that call.
        log.info("No IDE answered and no tool list is kept; offering %s alone", _OPEN_PROJECT_TOOL.name)
        seen = {_OPEN_PROJECT_TOOL.name: _OPEN_PROJECT_TOOL}
        offering_stand_in = True
    # denyTools is applied here, at the exit, so that it covers every source of the list.
    tools = [tool for tool in seen.values() if tool.name not in settings.deny_tools]
    if len(tools) != len(seen):
        log.info("Left out %d tool(s) named by denyTools", len(seen) - len(tools))
    log.info("Returning %d tools (union of all responding IDEs)", len(tools))
    _listed_tools = frozenset(tool.name for tool in tools)
    # By what was offered, not by the name alone: an IDE may have a tool of that name,
    # and then the name is the IDE's, as at any other time (see _OPEN_PROJECT_TOOL).
    _stand_in_listed = offering_stand_in and _OPEN_PROJECT_TOOL.name in _listed_tools
    return tools


def _denied_tool_result(name: str) -> types.CallToolResult:
    """The failure returned for a tool that ``denyTools`` keeps from the client."""
    return types.CallToolResult(
        content=[
            types.TextContent(
                type="text",
                text=f"Tool {name} is excluded on this router (denyTools) and cannot "
                "be called.",
            )
        ],
        isError=True,
    )


def _to_call_tool_result(result: dict[str, Any]) -> types.CallToolResult:
    """Convert an IDE ``tools/call`` result into the result returned to the client.

    ``isError`` and ``structuredContent`` are passed through unchanged, so an IDE-side
    failure (unknown tool, rejected ``projectPath``) reaches the client as a failure
    instead of "success + error text".
    """
    items: list[types.TextContent | types.ImageContent | types.EmbeddedResource] = []
    for item in result.get("content", []):
        t = item.get("type")
        if t == "text":
            items.append(types.TextContent(type="text", text=item["text"]))
        elif t == "image":
            items.append(
                types.ImageContent(
                    type="image",
                    data=item["data"],
                    mimeType=item.get("mimeType", "image/png"),
                )
            )
        elif t == "resource":
            items.append(
                types.EmbeddedResource(type="resource", resource=item["resource"])
            )
    if not items:
        # Fallback: wrap entire result as JSON text
        items.append(types.TextContent(type="text", text=json.dumps(result)))
    structured = result.get("structuredContent")
    return types.CallToolResult(
        content=items,
        structuredContent=structured if isinstance(structured, dict) else None,
        isError=result.get("isError") is True,
    )


async def _open_project_tool(
    arguments: dict[str, Any], session: ServerSession | None = None
) -> types.CallToolResult:
    """Answer the router's own ``open_project``: get an IDE up for a project, tools and all.

    The project is routed for as any call is, which starts an IDE for it when none has
    it open and one opened it before. The tool list is then taken afresh, and where that
    changes it the client is asked to fetch it again, all before the answer returns:
    the point of the call is that the IDE's tools take the place of this one.

    ``session`` is the client's session, as handed in for the call; without one there
    is nobody to tell about the changed list.
    """
    # Resolve projectPath as for any tool: argument → setting → CWD.
    project_path: str = arguments.get("projectPath") or settings.default_project or os.getcwd()
    resolved = str(Path(project_path).resolve())
    log.info("tool=%s (project: %s)", _OPEN_PROJECT_TOOL.name, resolved)
    _, opened_in = await autoopen._resolve_route(resolved)
    opened = resolved
    if opened_in is not None:
        # The project root is what was opened, where the path asked for lies inside it.
        recent = _recent_projects_for(Path(resolved))
        opened = str(recent[0].path) if recent else resolved
    told = await _announce_tools_if_changed(session)

    if _stand_in_listed:
        # The IDE gave no tool list yet, so there was nothing to tell the client.
        how = (
            f"{resolved} is open in an IDE again, but"
            if opened_in is None
            else f"{opened} was just opened in {opened_in}, and"
        )
        text = (
            f"{how} that IDE has not answered the router's request for its tools yet: "
            "call this tool again in a moment."
        )
    else:
        text = (
            f"{resolved} is open in an IDE again."
            if opened_in is None
            else f"The router just had {opened_in} open {opened}."
        )
        text += " Its tools have taken the place of this one"
        if told:
            text += ", and the client has been told to fetch the list again"
        text += ", so the tool you wanted can be called now."
        if opened_in is not None:
            text += (
                " The project may still be indexing: results can be incomplete, and "
                "retrying a little later can help."
            )
    return types.CallToolResult(content=[types.TextContent(type="text", text=text)])


async def handle_call_tool(
    name: str,
    arguments: dict[str, Any] | None,
    session: ServerSession | None = None,
) -> types.CallToolResult:
    """Route a tool call to the IDE that owns the resolved ``projectPath``."""
    if name in settings.deny_tools:
        # Refused before any routing, so that a denied tool neither reaches an IDE nor
        # makes the router probe for one. The router's own probes bypass this function.
        log.warning("Refusing to call %s: it is named in denyTools", name)
        return _denied_tool_result(name)
    if name == _OPEN_PROJECT_TOOL.name and _stand_in_listed:
        # The tool the router offered because no IDE could be asked. It goes by the
        # list last given out, not by the name alone, which an IDE's tool may carry.
        return await _open_project_tool(arguments or {}, session=session)

    args = dict(arguments or {})

    # Resolve projectPath: arg → setting → CWD; always re-inject normalised absolute path
    project_path: str = args.get("projectPath") or settings.default_project or os.getcwd()
    resolved = str(Path(project_path).resolve())
    args["projectPath"] = resolved
    read_timeout = _resolve_tool_read_timeout(name, args)

    url, opened_in = await autoopen._resolve_route(resolved)
    open_id = autoopen._last_open_id.get(url) if opened_in is not None else None
    log.info("tool=%s → %s (project: %s)", name, url, resolved)
    result = await _post(
        url, "tools/call", {"name": name, "arguments": args}, read_timeout=read_timeout
    )
    call_result = _to_call_tool_result(result)
    if opened_in is not None:
        # Its own block, appended: the IDE's blocks go through untouched, and their
        # text is often JSON that must stay exactly what the IDE sent.
        call_result.content.append(
            types.TextContent(
                type="text",
                text=(
                    f"The router just had {opened_in} open this project, which may "
                    "still be indexing: results can be incomplete, and retrying a "
                    "little later can help."
                ),
            )
        )
        # In the background, so that the result is not held up for it. The session
        # is taken here and handed over: the task must not depend on inheriting the
        # session of the call that started it.
        _announce_in_background(session, url, open_id=open_id)
    return call_result


async def _on_list_tools(
    ctx,
    params: types.PaginatedRequestParams | None,
) -> types.ListToolsResult:
    """The SDK's tools/list entry point: hand out the router's tool list."""
    return types.ListToolsResult(tools=await handle_list_tools())


async def _on_call_tool(
    ctx,
    params: types.CallToolRequestParams,
) -> types.CallToolResult:
    """The SDK's tools/call entry point, keeping the failure shape of the 1.x SDK.

    A failing call is reported to the client as a result with ``isError`` set, with
    the exception's message as its text, so that the client sees a tool failure it
    can read and act on rather than a protocol error.
    """
    try:
        return await handle_call_tool(params.name, params.arguments or {}, session=ctx.session)
    except UrlElicitationRequiredError:
        # The SDK answers this one with a protocol error of its own: it is not a
        # failure of the tool, so it goes up as it is. The 1.x SDK did the same.
        raise
    except Exception as exc:
        # A failed call is an expected outcome here (project not open, IDE busy or
        # absent), so it is reported the way the other failures are: no stack trace.
        log.warning("Tool %s failed: %s", params.name, exc)
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=str(exc))],
            isError=True,
        )


server = Server(
    "jetbrains-mcp-router",
    version=__version__,
    on_list_tools=_on_list_tools,
    on_call_tool=_on_call_tool,
)


_background: set[asyncio.Task[Any]] = set()  # keeps such tasks alive until they end
_announcing: dict[tuple[ServerSession | None, str], asyncio.Task[bool]] = {}  # (session, IDE URL) → its refresh of the list, while it runs
_announced_open_id: dict[tuple[ServerSession | None, str], int] = {}  # (session, IDE URL) → latest auto-open already announced
_pending_open_id: dict[tuple[ServerSession | None, str], int] = {}  # (session, IDE URL) → newer auto-open waiting on a running refresh


def _run_in_background(work: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
    task = asyncio.ensure_future(work)
    _background.add(task)
    task.add_done_callback(_background.discard)
    return task


def _forget_announcing(key: tuple[ServerSession | None, str], task: asyncio.Task[bool]) -> None:
    if _announcing.get(key) is task:
        del _announcing[key]
    if task.cancelled():
        _pending_open_id.pop(key, None)
        return
    pending = _pending_open_id.pop(key, None)
    if pending is not None and pending > _announced_open_id.get(key, 0):
        session, url = key
        _announce_in_background(session, url, open_id=pending)


def _announce_in_background(
    session: ServerSession | None, url: str, *, open_id: int | None = None
) -> None:
    """Tell ``session`` in the background that the tool list may have changed, once per opening.

    Calls that waited on one opening of a project (autoopen._resolve_route()) all
    come back with the IDE it started, and each would otherwise refresh the list
    for the session on its own. When ``open_id`` is given, the same session and IDE
    skip any call from that opening or an older one, even after the first refresh has
    finished. If a newer opening arrives while a refresh is already running, its
    sequence number is kept and one follow-up refresh runs once the current one ends
    (unless it was cancelled). Another session, or the same session with another IDE,
    gets a refresh of its own, as the notice goes to the session handed in and
    nowhere else.
    """
    key = (session, url)
    if open_id is not None and open_id <= _announced_open_id.get(key, 0):
        return
    running = _announcing.get(key)
    if running is not None and not running.done():
        if open_id is not None and open_id > _pending_open_id.get(key, 0):
            _pending_open_id[key] = open_id
        return
    if open_id is not None:
        _announced_open_id[key] = open_id
    task = _run_in_background(_announce_tools_if_changed(session))
    _announcing[key] = task
    task.add_done_callback(lambda done: _forget_announcing(key, done))


async def _cancel_background() -> None:
    """Cancel the background tasks and wait until each has finished unwinding.

    cli._close() runs this before it closes the IDE HTTP client: an announcement
    still in flight would send through that client, and closing the client first
    would leave the task to fail inside its own error handling. The tasks are
    cancelled rather than awaited, because a router on its way out must not wait
    for a fresh probe of its own to time out.
    """
    tasks = [task for task in _background if not task.done()]
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


async def _announce_tools_if_changed(session: ServerSession | None) -> bool:
    """Ask the client to fetch the tool list again, if it is not what the client last got.

    An IDE that has just been started can bring tools of its own, which the client
    only hears of through this notification. Whether a client acts on it is its call.

    ``session`` is the client's session, as the caller had it during its request. The
    list is taken afresh either way, so that the router knows what it offers now;
    without a session there is nobody to tell, and no notice goes out. Returns whether
    the client was told.
    """
    try:
        before = _listed_tools
        await handle_list_tools()
        if _listed_tools != before:
            if session is None:
                return False
            await session.send_tool_list_changed()
            log.info("Told the client that the tool list changed")
            return True
    except Exception as exc:
        log.debug("Could not announce a tool list change: %s", exc)
    return False



