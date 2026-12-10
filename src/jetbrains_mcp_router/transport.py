"""HTTP client and MCP Streamable HTTP helpers shared by discovery, routing and tool calls."""

from __future__ import annotations

import json
import logging
from typing import Any

import httpx
from mcp import types

from . import __version__
from .probe import IdeHTTPError, _log_http_failure
from .settings import _TIMEOUT_UNSET, settings

log = logging.getLogger("jetbrains-mcp-router")

_http: httpx.AsyncClient  # initialised in _run()
_req_id = 0
_session_ids: dict[str, str] = {}  # IDE URL → Mcp-Session-Id (empty string = none)
_millisecond_timeout_tools: set[str] = set()
_ambiguous_timeout_tools: set[str] = set()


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


def _build_headers(url: str) -> dict[str, str]:
    headers = {"Accept": "application/json, text/event-stream"}
    sid = _session_ids.get(url, "")
    if sid:
        headers["Mcp-Session-Id"] = sid
    return headers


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


def _remember_tool_timeout_semantics(name: str, schema: dict[str, Any]) -> None:
    has_millisecond_timeout = _has_millisecond_timeout(schema)
    if has_millisecond_timeout is None:
        return
    if has_millisecond_timeout:
        if name not in _ambiguous_timeout_tools:
            _millisecond_timeout_tools.add(name)
        return
    _millisecond_timeout_tools.discard(name)
    if name not in _ambiguous_timeout_tools:
        log.warning(
            "Tool %s has a timeout argument with unclear semantics; "
            "router will not derive HTTP read timeout from it. schema=%s",
            name,
            json.dumps(schema.get("properties", {}).get("timeout"), ensure_ascii=False),
        )
    _ambiguous_timeout_tools.add(name)


def _resolve_tool_read_timeout(name: str, args: dict[str, Any]) -> float | None | object:
    if type(args.get("timeout")) not in (int, float):
        return _TIMEOUT_UNSET
    if name in _ambiguous_timeout_tools:
        log.warning(
            "Tool %s timeout argument is not known to be milliseconds; "
            "using default router HTTP read timeout",
            name,
        )
        return _TIMEOUT_UNSET
    if name not in _millisecond_timeout_tools:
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


async def _initialize(
    url: str, *, read_timeout: float | None | object = _TIMEOUT_UNSET
) -> None:
    """Run MCP initialize + initialized handshake; cache session ID if provided.

    The handshake uses the caller's ``read_timeout`` so that a probe's own timeout also
    bounds the handshake, not just the request that follows it.
    """
    payload = {
        "jsonrpc": "2.0",
        "id": _next_id(),
        "method": "initialize",
        "params": {
            "protocolVersion": "2024-11-05",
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
    _session_ids[url] = resp.headers.get("Mcp-Session-Id", "")

    # Send initialized notification (fire-and-forget; response may be empty 202)
    try:
        await _http.post(  # noqa: F821
            url,
            json={"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
            headers=_build_headers(url),
            timeout=timeout,
        )
    except Exception:
        pass


async def _post(
    url: str,
    method: str,
    params: dict,
    *,
    read_timeout: float | None | object = _TIMEOUT_UNSET,
    _retry: bool = True,
    timeout_log_level: int = logging.WARNING,
) -> dict:
    """POST a JSON-RPC request; auto-initialises session and retries once on stale.

    ``timeout_log_level`` lets callers that retry a failure themselves (routing probes,
    which warn once when their budget runs out) keep each attempt out of the warnings:
    a timeout, and a connection the IDE cuts, which such a caller retries as well.

    A port that cannot be connected to is skipped quietly. A connection that is not even
    opened in time is as quiet, but it ends the call: nothing would reach that endpoint.
    An endpoint that accepts the connection and then times out during the handshake is
    reported at ``timeout_log_level`` and ends the call the same way, since the request
    that follows would only wait out the same timeout again.
    """
    if url not in _session_ids:
        try:
            await _initialize(url, read_timeout=read_timeout)
        except httpx.ConnectError as exc:
            # Port unreachable — expected during startup probing of dead ports.
            # Do NOT mark url as initialized — allows re-init on the next call
            # so IDEs that start up after the router can be discovered later.
            log.debug("initialize at %s unreachable: %s", url, exc)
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
        except httpx.HTTPStatusError as exc:
            _log_http_failure(f"initialize at {url}", exc.response.status_code)
        except Exception as exc:
            # At the caller's level: a routing probe comes here again on each retry.
            log.log(timeout_log_level, "initialize at %s failed unexpectedly: %s", url, exc)

    payload = {"jsonrpc": "2.0", "id": _next_id(), "method": method, "params": params}
    try:
        resp = await _http.post(  # noqa: F821
            url, json=payload, headers=_build_headers(url), timeout=_timeout(read_timeout)
        )
    except httpx.RemoteProtocolError as exc:
        # Stale keepalive connection (IDE closed it while router was idle).
        # httpx removes the dead connection from its pool; reinitialise and retry once.
        if _retry:
            log.log(
                timeout_log_level,
                "Stale connection to %s (%s); reinitialising and retrying",
                url,
                exc,
            )
            _session_ids.pop(url, None)
            return await _post(
                url,
                method,
                params,
                read_timeout=read_timeout,
                _retry=False,
                timeout_log_level=timeout_log_level,
            )
        raise ConnectionError(f"IDE at {url} protocol error: {exc}") from exc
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

    if resp.status_code == 404 and _retry:
        # Session expired (IDE restarted); reinitialise and retry once
        log.warning("Session at %s expired (404); reinitialising", url)
        _session_ids.pop(url, None)
        return await _post(
            url,
            method,
            params,
            read_timeout=read_timeout,
            _retry=False,
            timeout_log_level=timeout_log_level,
        )

    try:
        resp.raise_for_status()
    except httpx.HTTPStatusError as exc:
        raise IdeHTTPError(url, method, resp.status_code) from exc

    ct = resp.headers.get("content-type", "")
    if "text/event-stream" in ct:
        messages = _extract_sse(resp.text)
    else:
        raw = resp.json()
        messages = [raw] if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])

    for msg in messages:
        if "result" in msg:
            return msg["result"]
        if "error" in msg:
            err = msg["error"]
            raise RuntimeError(err.get("message", str(err)))

    raise RuntimeError(f"No JSON-RPC result from {url}: {resp.text[:300]}")




