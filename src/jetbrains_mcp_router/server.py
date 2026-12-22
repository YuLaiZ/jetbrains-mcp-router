"""MCP server: collect the tool list from all responding IDEs and route each tool call."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections.abc import Coroutine
from pathlib import Path
from typing import Any

from mcp import UrlElicitationRequiredError, types
from mcp.server import Server
from mcp.server.session import ServerSession

from . import __version__, autoopen, ports, transport
from .cache import _load_tools_cache, _store_tools_cache
from .ports import _scanned_ports_description
from .probe import (
    IdeHTTPError,
    NotAnMcpServerError,
    ProbeResult,
    _classify_probe_failure,
    _log_http_failure,
)
from .recent_projects import _recent_projects_for
from .settings import _TIMEOUT_UNSET, settings
from .transport import (
    _post,
    _resolve_tool_read_timeout,
    _tool_from_ide,
)

log = logging.getLogger("jetbrains-mcp-router")

_listed_tools: frozenset[str] = frozenset()  # the tool names returned to the client last time
_listed_output_schemas: dict[str, str | None] = {}  # name → the outputSchema returned last time, as _output_schema_key() gives it
_stand_in_listed = False  # the list given out last time was the router's own open_project
# Tools whose outputSchema the IDEs disagreed on in a round that heard from every one of
# them, or confirmed before one fell silent. Kept in memory only: an IDE that stays silent
# may be the one whose definition conflicted, so its verdict stands until a complete round
# finds the IDEs agreed again (see handle_list_tools). Empty as a router that just started.
_output_schema_conflicts: set[str] = set()


def _output_schema_key(schema: dict[str, Any] | None) -> str | None:
    """``schema`` as canonical JSON, ``None`` when there is none: what two are compared by.

    Python's ``==`` on dicts takes ``True`` for ``1`` and ``False`` for ``0``, which
    JSON Schema does not: ``const: true`` is not ``const: 1``. Serialised with its keys
    sorted, two schemas are equal exactly as JSON sees them.
    """
    return None if schema is None else json.dumps(schema, sort_keys=True)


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
                    "Defaults to defaultProject, or the router's working directory if unset."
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

    All candidate endpoints are probed concurrently to avoid sequential timeouts on
    dead ports (each dead port takes ~2 s on Windows; sequential × 8 dead = 16+ s).

    When no IDE answers at all, the union from the last time one did is returned in
    its place, so that the client has a tool list before the first IDE is started.
    Should there be no such union either, the router's own ``open_project`` stands in
    when Auto-Open is on, and only then: it is the one call that can start an IDE.

    What the definitions say of each tool's timeout argument is recorded alongside, as
    one snapshot that replaces the record as a whole (see
    transport._adopt_timeout_snapshot). A list every IDE answered in settles it for
    good; one taken without an IDE, or from the file alone, keeps what was recorded
    as unclear; the stand-in alone is no tool list and leaves the record as it is.

    A tool that several IDEs offer keeps its first definition, with one exception:
    its ``outputSchema`` stays only where every IDE offering the tool gives the very
    same one. A client's SDK validates a result's ``structuredContent`` against the
    ``outputSchema`` it was given, while the call goes to whichever IDE has the
    project open, so one IDE's schema would be held to another IDE's answer. Where an
    IDE gives none, or a different one, the schema is left out for the rest of the
    round, whatever a later IDE gives; it is left out before the list is kept in the
    file, so that the file says what the client was told. Each round decides afresh,
    unless an IDE stayed silent: one that gave the other schema may merely be busy, so
    a conflict confirmed in a round that heard it stands until a round hears from
    every IDE again and finds them agreed (see ``_output_schema_conflicts``). With no
    IDE answering, the stand-in alone, or a failed listing, that record is left as it is.
    """
    global _listed_tools, _listed_output_schemas, _output_schema_conflicts, _stand_in_listed
    seen: dict[str, types.Tool] = {}  # name → Tool (first schema wins for duplicates)
    kept_from: dict[str, str] = {}  # name → the endpoint whose definition of it is kept
    # Names whose outputSchema is left out of the list: an IDE offering the tool gave
    # none, or one other than the first definition's. Once in, a later definition that
    # agrees with the first again does not take it out (X → Y → X stays out).
    output_schema_dropped: set[str] = set()
    offering_stand_in = False  # the router's own open_project is what is offered
    # Sent to every candidate port, dead or alive, so it waits no longer than a probe.
    list_read_timeout: float | None | object = (
        _TIMEOUT_UNSET if settings.probe_timeout_seconds is None else settings.probe_timeout_seconds
    )

    async def _fetch_from(url: str) -> tuple[str, list[dict], bool]:
        """The tools of the IDE at ``url``, and whether it may have more than it gave.

        Most endpoints have nothing to ask, which leaves the last value false. An IDE
        that is there but did not answer in time, or failed, may hold tools of its own
        that are missing from what the other IDEs gave, which leaves it true. An
        endpoint that cannot even be connected to is judged as a routing probe judges
        it, see :func:`_classify_probe_failure`.
        """
        ide_known_there = url in transport._session_ids
        try:
            result = await _post(url, "tools/list", {}, read_timeout=list_read_timeout)
            tools = result.get("tools")
            if not isinstance(tools, list):
                log.warning("tools/list at %s returned no tools list", url)
                return url, [], True
            log.info("Collected %d tools from %s", len(tools), url)
            return url, tools, False
        except (ConnectionError, TimeoutError, NotAnMcpServerError) as exc:
            log.debug("tools/list at %s unreachable: %s", url, exc)
            short = _classify_probe_failure(exc, ide_known_there=ide_known_there)
            return url, [], short is ProbeResult.INDETERMINATE
        except IdeHTTPError as exc:
            _log_http_failure(f"tools/list at {url}", exc.status_code)
            return url, [], _classify_probe_failure(exc) is ProbeResult.INDETERMINATE
        except Exception as exc:
            log.warning("tools/list at %s failed unexpectedly: %s", url, exc)
            return url, [], True

    urls = ports._candidate_urls()
    fetched = await asyncio.gather(
        *(_fetch_from(url) for url in urls),
        return_exceptions=False,
    )
    # What every definition given this round says of its tool's timeout argument, folded
    # into one record for the list. It is adopted as a whole once the list is settled,
    # so that a failure before then leaves the record as it was. ``unclear`` keeps the
    # argument's schema of each tool found unclear, for the warning.
    classified: dict[str, bool] = {}
    unclear: dict[str, Any] = {}

    def _fold(name: str, schema: dict[str, Any]) -> None:
        if transport._fold_tool_timeout(classified, name, schema):
            unclear[name] = schema.get("properties", {}).get("timeout")

    for url, tools, _ in fetched:
        for t in tools:
            tool = _tool_from_ide(t)
            if tool.name not in seen:
                seen[tool.name] = tool
                kept_from[tool.name] = url
            else:
                if tool.input_schema != seen[tool.name].input_schema:
                    # The first definition is the one offered; the others are read for
                    # the timeout argument all the same, see _fold().
                    log.debug(
                        "Tool %s: inputSchema differs between %s (kept) and %s (ignored)",
                        tool.name,
                        kept_from[tool.name],
                        url,
                    )
                if (
                    tool.name not in output_schema_dropped
                    and _output_schema_key(tool.output_schema)
                    != _output_schema_key(seen[tool.name].output_schema)
                ):
                    output_schema_dropped.add(tool.name)
                    log.debug(
                        "Tool %s: outputSchema is not the same from %s (kept) and %s; "
                        "left out of the list",
                        tool.name,
                        kept_from[tool.name],
                        url,
                    )
            _fold(tool.name, tool.input_schema)
    silent = sum(1 for _, _, short in fetched if short)  # ports with an IDE that gave nothing

    if seen:
        if silent:
            # An IDE that stayed silent may be the one whose definition conflicted, and
            # merely busy: what a round that heard it confirmed stands, as the record of
            # the timeout argument does, until a round hears from every IDE again.
            output_schema_dropped |= _output_schema_conflicts
        # Replaced as a whole: a complete round decides afresh, a silent round adds to it.
        _output_schema_conflicts = set(output_schema_dropped)
        if output_schema_dropped:
            # Off the kept definitions before they go to the file, so that the file
            # holds what the client is told. Copies: the definitions stay as read.
            seen = {
                name: tool.model_copy(update={"output_schema": None})
                if name in output_schema_dropped
                else tool
                for name, tool in seen.items()
            }
        collected = frozenset(seen)
        # Another router process may hold the file's lock: wait for it away from the
        # event loop. What an IDE that stayed silent may have held is kept from the file.
        seen = await asyncio.to_thread(_store_tools_cache, seen, complete=not silent)
        if silent and len(seen) > len(collected):
            log.info(
                "%d port(s) with an IDE gave no list; kept %d tool(s) from the file "
                "that no IDE gave this time",
                silent,
                len(seen) - len(collected),
            )
        # What was kept from the file counts as much as what an IDE gave, for the
        # router's read timeout too. With an IDE unheard from, a tool it reported
        # unclear stays so: this round's definitions do not overrule it.
        for name in seen.keys() - collected:
            _fold(name, seen[name].input_schema)
        transport._adopt_timeout_snapshot(classified, unclear=unclear, keep_conflicts=silent > 0)
    else:
        seen = _load_tools_cache()
        if seen:
            # No IDE answered: the file is all there is to go by, and it keeps one
            # definition per tool, so a conflict another IDE reported is kept.
            for name, tool in seen.items():
                _fold(name, tool.input_schema)
            transport._adopt_timeout_snapshot(classified, unclear=unclear, keep_conflicts=True)
    if not seen:
        if not settings.auto_open:
            raise RuntimeError(
                f"No JetBrains IDE found. {_scanned_ports_description(urls)} "
                "Start an IDE with MCP server enabled."
            )
        # Nothing to offer and no list to stand in: without one tool the client has
        # no call to make, and so no way to get an IDE started. The router's own tool
        # is that call.
        log.info("No IDE answered and no tool list is kept; offering %s alone", _OPEN_PROJECT_TOOL.name)
        seen = {_OPEN_PROJECT_TOOL.name: _OPEN_PROJECT_TOOL}
        offering_stand_in = True
    # denyTools and confirmed outputSchema conflicts are applied here, at the exit,
    # so that they cover every source of the list (including entries loaded from a
    # shared tools.json updated by another router process).
    tools = [
        tool.model_copy(update={"output_schema": None})
        if tool.name in _output_schema_conflicts and tool.output_schema is not None
        else tool
        for tool in seen.values()
        if tool.name not in settings.deny_tools
    ]
    if len(tools) != len(seen):
        log.info("Left out %d tool(s) named by denyTools", len(seen) - len(tools))
    log.info("Returning %d tools (union of all responding IDEs)", len(tools))
    _listed_tools = frozenset(tool.name for tool in tools)
    # What each of them said of its output, for the change check alongside the names:
    # a schema left out or restored is a changed list too, see _announce_tools_if_changed.
    _listed_output_schemas = {tool.name: _output_schema_key(tool.output_schema) for tool in tools}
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

    The result is read by the SDK's own ``CallToolResult``, so every content block the
    protocol defines goes through as it came, ``text``, ``image``, ``audio``,
    ``resource`` and ``resource_link`` alike, as does ``_meta``. ``isError`` and
    ``structuredContent`` are passed through as the IDE gave them: ``isError`` only
    when it is literally true, ``structuredContent`` only when it is an object, so an
    IDE-side failure (unknown tool, rejected ``projectPath``) reaches the client as a
    failure instead of "success + error text".

    A result without content, or with a block the SDK cannot read, is wrapped whole as
    a JSON text block instead: nothing the IDE said is dropped for not being understood.
    """
    structured = result.get("structuredContent")
    fields: dict[str, Any] = {
        **result,
        "isError": result.get("isError") is True,
        "structuredContent": structured if isinstance(structured, dict) else None,
    }
    content = result.get("content")
    if isinstance(content, list) and content:
        try:
            return types.CallToolResult.model_validate(fields)
        except Exception as exc:  # pydantic's ValidationError; pydantic is mcp's dependency
            log.debug(
                "A content block of a tool result does not read as one; "
                "passing the result on as JSON text: %s",
                exc,
            )
    # Fallback: wrap entire result as JSON text
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=json.dumps(result))],
        structuredContent=fields["structuredContent"],
        isError=fields["isError"],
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
    # Routing included, and failure too: how long a call took is what tells a slow IDE
    # from a slow route to it.
    started = time.perf_counter()
    try:
        if name in settings.deny_tools:
            # Refused before any routing, so that a denied tool neither reaches an IDE
            # nor makes the router probe for one. The router's own probes bypass this
            # function.
            log.warning("Refusing to call %s: it is named in denyTools", name)
            return _denied_tool_result(name)
        if name == _OPEN_PROJECT_TOOL.name and _stand_in_listed:
            # The tool the router offered because no IDE could be asked. It goes by the
            # list last given out, not by the name alone, which an IDE's tool may carry.
            return await _open_project_tool(arguments or {}, session=session)

        args = dict(arguments or {})

        # Resolve projectPath: arg → setting → CWD; always re-inject normalised absolute
        # path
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
    finally:
        log.debug("tool=%s: elapsed_ms=%.2f", name, (time.perf_counter() - started) * 1000)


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
    What the IDEs say of a tool's output counts as well as its name: a list with the
    same names but an ``outputSchema`` left out or restored is not the list the client
    got, and it validates results by that schema.

    ``session`` is the client's session, as the caller had it during its request. The
    list is taken afresh either way, so that the router knows what it offers now;
    without a session there is nobody to tell, and no notice goes out. Returns whether
    the client was told.
    """
    try:
        before = _listed_tools, _listed_output_schemas
        await handle_list_tools()
        if (_listed_tools, _listed_output_schemas) != before:
            if session is None:
                return False
            await session.send_tool_list_changed()
            log.info("Told the client that the tool list changed")
            return True
    except Exception as exc:
        log.debug("Could not announce a tool list change: %s", exc)
    return False


