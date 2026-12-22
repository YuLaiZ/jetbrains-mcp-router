"""HTTP client and MCP Streamable HTTP helpers shared by discovery, routing and tool calls."""

from __future__ import annotations

import json
import logging
import re
from typing import Any

import httpx
from mcp import types

from . import __version__
from .probe import IdeHTTPError, NotAnMcpServerError
from .settings import _TIMEOUT_UNSET, settings

log = logging.getLogger("jetbrains-mcp-router")

# The protocol version the router asks an IDE for. Pinned rather than taken from the
# SDK's LATEST_PROTOCOL_VERSION, which moves with each SDK release: an IDE of an
# older build would be asked for a version it has never heard of. Every IDE with a
# built-in MCP server answers this one. What an IDE settles on instead is recorded
# per IDE (see _initialize()) and sent back to it from then on (see _build_headers()).
_IDE_PROTOCOL_VERSION = "2024-11-05"
# From this negotiated version on, the protocol wants every request after the
# handshake to carry MCP-Protocol-Version; an earlier one does not know the header.
_PROTOCOL_VERSION_HEADER_MIN = "2025-06-18"

_http: httpx.AsyncClient  # initialised in _run()
_req_id = 0
_session_ids: dict[str, str] = {}  # IDE URL → Mcp-Session-Id (empty string = none)
_protocol_versions: dict[str, str] = {}  # IDE URL → the protocol version it settled on
# Tool name → whether its ``timeout`` argument is in milliseconds. True says it is;
# False says the unit is unclear, by at least one IDE that offers the tool, and the
# router leaves its HTTP read timeout alone for it. A tool without the argument is not
# in it. The whole record is replaced each time a tool list is settled (see
# _adopt_timeout_snapshot()), never added to bit by bit, so that a tool the IDEs no
# longer offer does not stay classified as it once was.
_timeout_is_ms: dict[str, bool] = {}


def _clear_session(url: str) -> None:
    """Forget what was settled with the IDE at ``url``: its session and its protocol version.

    Called whenever the session is known to be gone, so that the next request shakes
    hands again rather than going on with what is stale; see _post() and
    autoopen._resolve_route(). The two go together: a version settled with one session
    says nothing about the next.
    """
    _session_ids.pop(url, None)
    _protocol_versions.pop(url, None)


def _next_id() -> int:
    global _req_id
    _req_id += 1
    return _req_id


def _extract_sse(text: str) -> list[dict]:
    """Return all JSON-RPC objects from ``data:`` lines in an SSE response body."""
    out: list[dict] = []
    for block in text.split("\n\n"):
        for line in block.splitlines():
            if line.startswith("data: "):
                raw = line[6:].strip()
                if raw and raw != "[DONE]":
                    try:
                        obj = json.loads(raw)
                        if isinstance(obj, dict):
                            out.append(obj)
                    except json.JSONDecodeError:
                        pass
    return out


def _headers(sid: str, version: str | None) -> dict[str, str]:
    """Build request headers from a session ID and negotiated protocol version."""
    headers = {"Accept": "application/json, text/event-stream"}
    if sid:
        headers["Mcp-Session-Id"] = sid
    if version is not None and version >= _PROTOCOL_VERSION_HEADER_MIN:
        headers["MCP-Protocol-Version"] = version
    return headers


def _build_headers(url: str) -> dict[str, str]:
    """The headers for a request to the IDE at ``url`` after their handshake.

    The session ID goes in when the IDE gave one. So does the protocol version the IDE
    settled on, from the version on that asks for it: an IDE on an earlier one would
    not know the header.
    """
    return _headers(_session_ids.get(url, ""), _protocol_versions.get(url))


def _timeout(read_timeout: float | None | object = _TIMEOUT_UNSET) -> httpx.Timeout:
    resolved_read_timeout = (
        settings.read_timeout_seconds if read_timeout is _TIMEOUT_UNSET else read_timeout
    )
    return httpx.Timeout(
        connect=settings.connect_timeout_seconds,
        read=resolved_read_timeout,
        write=settings.write_timeout_seconds,
        pool=settings.pool_timeout_seconds,
    )


def _milliseconds_to_seconds(value: Any, name: str) -> float | None:
    if type(value) not in (int, float):
        raise ValueError(f"{name} must be a number of milliseconds, got {value!r}")
    if value <= 0:
        return None
    return float(value) / 1000.0


def _has_millisecond_timeout(schema: dict[str, Any]) -> bool | None:
    properties = schema.get("properties")
    if not isinstance(properties, dict) or "timeout" not in properties:
        return None
    timeout_schema = properties["timeout"]
    if not isinstance(timeout_schema, dict):
        return False
    timeout_type = timeout_schema.get("type")
    description = str(timeout_schema.get("description", "")).lower()
    has_numeric_type = timeout_type in {"integer", "number"}
    mentions_milliseconds = any(
        keyword in description for keyword in ("milliseconds", "millisecond", " ms")
    )
    return has_numeric_type and mentions_milliseconds



def _fold_tool_timeout(snapshot: dict[str, bool], name: str, schema: dict[str, Any]) -> bool:
    """Fold one definition of tool ``name`` into ``snapshot``; say whether it is newly unclear.

    ``snapshot`` is the record being built for one tool list, see
    :func:`_adopt_timeout_snapshot`. A definition whose timeout argument is in
    milliseconds makes the entry True, unless one already made it False: a tool that
    several IDEs offer counts as unclear as soon as one of them says so, whatever
    order their lists arrive in. A definition without the argument leaves the entry
    as it is. Returns whether this definition made the entry False and it was not False
    before, which is when the caller has it warned about.
    """
    has_millisecond_timeout = _has_millisecond_timeout(schema)
    if has_millisecond_timeout is None:
        return False
    if has_millisecond_timeout:
        snapshot.setdefault(name, True)
        return False
    newly_unclear = snapshot.get(name) is not False
    snapshot[name] = False
    return newly_unclear


def _adopt_timeout_snapshot(
    snapshot: dict[str, bool],
    *,
    unclear: dict[str, Any] | None = None,
    keep_conflicts: bool = False,
) -> None:
    """Make ``snapshot`` the router's record of which tools take a timeout in milliseconds.

    The record is replaced in one step: a tool not in ``snapshot`` is no longer
    classified, and should the caller fail to get this far, nothing changes.

    ``keep_conflicts`` is for a list taken without every IDE that is there. The tools
    that were False stay False whatever the definitions of this round say, since the
    IDE that reported the unclear unit may merely be busy and is not heard from this
    time (see server.handle_list_tools). Only tools in ``snapshot`` are kept that way:
    one that is no longer offered at all goes with its classification.

    ``unclear`` names, by the timeout argument's schema, the tools this round found
    unclear. Each one that is False in ``snapshot`` and was not False before is warned
    about once: the router will not derive its HTTP read timeout from the argument.
    """
    global _timeout_is_ms
    if keep_conflicts:
        for name, is_ms in _timeout_is_ms.items():
            if is_ms is False and name in snapshot:
                snapshot[name] = False
    for name, schema in (unclear or {}).items():
        if snapshot.get(name) is False and _timeout_is_ms.get(name) is not False:
            log.warning(
                "Tool %s has a timeout argument with unclear semantics; "
                "router will not derive HTTP read timeout from it. schema=%s",
                name,
                json.dumps(schema, ensure_ascii=False),
            )
    _timeout_is_ms = snapshot


def _resolve_tool_read_timeout(name: str, args: dict[str, Any]) -> float | None | object:
    if type(args.get("timeout")) not in (int, float):
        return _TIMEOUT_UNSET
    if _timeout_is_ms.get(name) is False:
        log.warning(
            "Tool %s timeout argument is not known to be milliseconds; "
            "using default router HTTP read timeout",
            name,
        )
        return _TIMEOUT_UNSET
    if name not in _timeout_is_ms:
        log.warning(
            "Tool %s provided timeout before its schema was classified; "
            "using default router HTTP read timeout",
            name,
        )
        return _TIMEOUT_UNSET
    tool_timeout = _milliseconds_to_seconds(args["timeout"], "timeout")
    if tool_timeout is None:
        return None
    return tool_timeout + settings.timeout_grace_seconds


def _tool_schema(schema: dict[str, Any]) -> dict[str, Any]:
    if isinstance(schema, dict):
        return schema
    return {"type": "object", "properties": {}}


def _tool_from_ide(data: dict[str, Any]) -> types.Tool:
    """The ``Tool`` for one entry of an IDE's ``tools/list``, passed on as it came.

    A tool definition is more than name, description and inputSchema. ``annotations``
    carry the hints by which a client tells the tools it may run in parallel and how
    risky they are, ``outputSchema`` what a tool returns, and the protocol allows a few
    more fields. They are all kept, so that the client sees what it would with a direct
    connection to the IDE. One definition that does not read as a tool as a whole is
    passed on reduced to the three fields every tool has, rather than left out.
    """
    fields = {
        **data,
        "description": data.get("description", ""),
        "inputSchema": _tool_schema(data.get("inputSchema")),
    }
    try:
        return types.Tool.model_validate(fields)
    except Exception:  # pydantic's ValidationError; pydantic is mcp's dependency
        log.warning(
            "Tool %s has a definition that does not read as a tool as a whole; "
            "passing on its name, description and inputSchema only",
            data.get("name"),
        )
        description = fields["description"]  # not even a string: nothing to pass on
        return types.Tool(
            name=data["name"],
            description=description if isinstance(description, str) else "",
            inputSchema=fields["inputSchema"],
        )


def _rpc_result(resp: httpx.Response, url: str) -> Any:
    """The ``result`` of the JSON-RPC response ``resp``, from a JSON body or an SSE one.

    Raises :class:`NotAnMcpServerError` when the body is no JSON-RPC response at all,
    and ``RuntimeError`` with the server's message when it is an error response.
    """
    ct = resp.headers.get("content-type", "")
    if "text/event-stream" in ct:
        messages = _extract_sse(resp.text)
    else:
        try:
            raw = resp.json()
        except ValueError as exc:  # json.JSONDecodeError: the body is not JSON
            raise NotAnMcpServerError(url, "its body is not JSON") from exc
        messages = [raw] if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        if "result" in msg:
            return msg["result"]
        if "error" in msg:
            err = msg["error"]
            raise RuntimeError(err.get("message", str(err)) if isinstance(err, dict) else str(err))
    raise NotAnMcpServerError(url, "its body holds no JSON-RPC response")


def _is_initialize_result(result: Any) -> bool:
    """Whether ``result`` reads as an MCP initialize result that offers tools."""
    if not isinstance(result, dict):
        return False
    server_info = result.get("serverInfo")
    capabilities = result.get("capabilities")
    return (
        isinstance(server_info, dict)
        and isinstance(server_info.get("name"), str)
        and isinstance(capabilities, dict)
        and isinstance(capabilities.get("tools"), dict)
    )


async def _initialize(
    url: str, *, read_timeout: float | None | object = _TIMEOUT_UNSET
) -> None:
    """Run MCP initialize + initialized handshake; settle session and protocol version.

    The handshake uses the caller's ``read_timeout`` so that a probe's own timeout also
    bounds the handshake, not just the request that follows it.

    The IDE's answer is checked before anything is settled: a server that does not
    name itself and offer tools is none the router can use, and
    :class:`NotAnMcpServerError` says so. The ``initialized`` notification is sent
    using the candidate session ID and protocol version locally, and only once it
    succeeds are they recorded for ``url``, each replacing what an earlier handshake
    had settled. A failed handshake therefore never exposes an unconfirmed session to
    concurrent callers or clears a session settled by another call. Connection and
    HTTP failures are left as they come: _post() classifies them the way it does the
    request's own.
    """
    payload = {
        "jsonrpc": "2.0",
        "id": _next_id(),
        "method": "initialize",
        "params": {
            "protocolVersion": _IDE_PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "jetbrains-mcp-router", "version": __version__},
        },
    }
    timeout = _timeout(read_timeout)
    resp = await _http.post(  # noqa: F821
        url,
        json=payload,
        headers={"Accept": "application/json, text/event-stream"},
        timeout=timeout,
    )
    resp.raise_for_status()
    try:
        result = _rpc_result(resp, url)
    except RuntimeError as exc:
        # A JSON-RPC error: an answer, but not the handshake's.
        raise NotAnMcpServerError(url, f"its initialize was refused: {exc}") from exc
    if not _is_initialize_result(result):
        raise NotAnMcpServerError(
            url, "its answer to initialize names no server or offers no tools"
        )

    sid = resp.headers.get("Mcp-Session-Id", "")
    version = result.get("protocolVersion")
    negotiated_version = (
        version
        if isinstance(version, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", version)
        else None
    )

    # Send the initialized notification using the candidate session locally. Any 2xx
    # answer (200, an empty 202, 204) is all the protocol asks for; the body is not
    # read. Only once the IDE confirms the session is it recorded globally, so
    # concurrent requests cannot jump ahead on an unconfirmed session and a failed
    # notification cannot clear a session settled by another handshake.
    notif_resp = await _http.post(  # noqa: F821
        url,
        json={"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
        headers=_headers(sid, negotiated_version),
        timeout=timeout,
    )
    notif_resp.raise_for_status()

    _session_ids[url] = sid
    if negotiated_version is not None:
        _protocol_versions[url] = negotiated_version
    else:
        _protocol_versions.pop(url, None)


async def _post(
    url: str,
    method: str,
    params: dict,
    *,
    read_timeout: float | None | object = _TIMEOUT_UNSET,
    _retry: bool = True,
    timeout_log_level: int = logging.WARNING,
) -> dict:
    """POST a JSON-RPC request; auto-initialises session and replays a plain read once.

    ``timeout_log_level`` lets callers that retry a failure themselves (routing probes,
    which warn once when their budget runs out) keep each attempt out of the warnings:
    a timeout, and a connection the IDE cuts, which such a caller retries as well.

    A port that cannot be connected to is skipped quietly. A connection that is not even
    opened in time is as quiet, but it ends the call: nothing would reach that endpoint.
    An endpoint that accepts the connection and then times out during the handshake is
    reported at ``timeout_log_level`` and ends the call the same way, since the request
    that follows would only wait out the same timeout again.

    A handshake that fails ends the call whatever the failure: nothing is sent to an
    endpoint that did not settle as an MCP server. The failure is raised as the
    request's own would be, so that a probe classifies it alike (see
    probe._classify_probe_failure): a connection not made is a ConnectionError, a
    timeout a TimeoutError, an HTTP error status an IdeHTTPError, an answer that is
    no MCP server's a NotAnMcpServerError, the httpx error, where there is one, as
    the cause.

    A connection the IDE cuts (RemoteProtocolError) and HTTP 404 both mean the session
    is gone: what was settled with the IDE is forgotten, see _clear_session(). Only a
    request that is a plain read, ``tools/list`` or ``get_repositories``, is then sent
    again once, after a fresh handshake. Any other request may have been carried out
    before the connection went, so it is not repeated: the call fails with a
    ConnectionError that says the outcome is unknown.
    """
    if url not in _session_ids:
        try:
            await _initialize(url, read_timeout=read_timeout)
        except httpx.ConnectError as exc:
            # Port unreachable — expected during startup probing of dead ports.
            # Do NOT mark url as initialized — allows re-init on the next call
            # so IDEs that start up after the router can be discovered later.
            log.debug("initialize at %s unreachable: %s", url, exc)
            raise ConnectionError(f"IDE at {url} unreachable: {exc}") from exc
        except httpx.TimeoutException as exc:
            if isinstance(exc, httpx.ConnectTimeout):
                # What a dead port looks like where a connection is not refused at once.
                log.debug("initialize at %s unreachable: %s", url, exc)
            else:
                log.log(
                    timeout_log_level,
                    "IDE at %s timed out during initialize: %s",
                    url,
                    exc,
                )
            raise TimeoutError(
                f"IDE at {url} timed out during initialize: {exc}"
            ) from exc
        except httpx.RemoteProtocolError as exc:
            # The connection was made; the endpoint cut it without answering.
            log.debug("initialize at %s cut off without an answer: %s", url, exc)
            raise ConnectionError(
                f"IDE at {url} protocol error during initialize: {exc}"
            ) from exc
        except httpx.HTTPStatusError as exc:
            raise IdeHTTPError(url, "initialize", exc.response.status_code) from exc
        # Anything else, NotAnMcpServerError included, goes up as it is.

    payload = {"jsonrpc": "2.0", "id": _next_id(), "method": method, "params": params}
    # Only a plain read may be sent again: anything else may have been carried out
    # before the connection went, and sending it again would carry it out twice.
    can_retry = _retry and (
        method == "tools/list"
        or (method == "tools/call" and params.get("name") == "get_repositories")
    )
    try:
        resp = await _http.post(  # noqa: F821
            url, json=payload, headers=_build_headers(url), timeout=_timeout(read_timeout)
        )
    except httpx.RemoteProtocolError as exc:
        # The IDE closed the connection: a keep-alive it closed while the router was
        # idle, or the IDE went away. httpx removes the dead connection from its pool;
        # what was settled with the IDE is stale all the same.
        _clear_session(url)
        if can_retry:
            log.log(
                timeout_log_level,
                "Stale connection to %s (%s); reinitialising and retrying",
                url,
                exc,
            )
            return await _post(
                url,
                method,
                params,
                read_timeout=read_timeout,
                _retry=False,
                timeout_log_level=timeout_log_level,
            )
        raise ConnectionError(
            f"IDE at {url} protocol error: {exc} Outcome unknown; check before retrying."
        ) from exc
    except httpx.ConnectError as exc:
        raise ConnectionError(f"IDE at {url} unreachable: {exc}") from exc
    except httpx.TimeoutException as exc:
        log.log(
            timeout_log_level,
            "IDE at %s timed out while handling %s: %s",
            url,
            method,
            exc,
        )
        raise TimeoutError(f"IDE at {url} timed out while handling {method}: {exc}") from exc

    if resp.status_code == 404:
        # The session is gone (the IDE restarted); so is what was settled with it.
        _clear_session(url)
        if can_retry:
            log.log(timeout_log_level, "Session at %s expired (404); reinitialising", url)
            return await _post(
                url,
                method,
                params,
                read_timeout=read_timeout,
                _retry=False,
                timeout_log_level=timeout_log_level,
            )
        raise ConnectionError(
            f"IDE at {url} returned HTTP 404 for {method}. "
            "Outcome unknown; check before retrying."
        )

    try:
        resp.raise_for_status()
    except httpx.HTTPStatusError as exc:
        raise IdeHTTPError(url, method, resp.status_code) from exc

    return _rpc_result(resp, url)


