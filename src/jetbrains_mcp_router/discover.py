"""IDE discovery: find the IDE that owns a project by probing candidate ports."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

from . import probe, transport
from .cache import _norm
from .ports import _candidate_ports
from .probe import (
    IdeBusyError,
    IdeHTTPError,
    NotAnMcpServerError,
    ProbeResult,
    _classify_probe_failure,
    _log_http_failure,
    _probe_budget_label,
)
from .recent_projects import _stream_url
from .settings import _TIMEOUT_UNSET, settings
from .transport import _post

log = logging.getLogger("jetbrains-mcp-router")


def _append_project_path(paths: list[str], repo: Any) -> None:
    if not isinstance(repo, dict):
        return
    path = repo.get("path") or repo.get("projectPath") or repo.get("rootPath") or ""
    if path:
        paths.append(_norm(path))


def _append_project_paths(paths: list[str], data: Any) -> None:
    if isinstance(data, dict) and isinstance(data.get("projects"), list):
        repos = data["projects"]
    elif isinstance(data, list):
        repos = data
    else:
        repos = [data]
    for repo in repos:
        _append_project_path(paths, repo)


def _parse_project_paths_json(text: str) -> Any:
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass

    marker = "Currently open projects:"
    marker_index = text.find(marker)
    if marker_index < 0:
        return None
    fragment = text[marker_index + len(marker):].strip()
    if not fragment:
        return None
    try:
        data, _ = json.JSONDecoder().raw_decode(fragment)
        return data
    except json.JSONDecodeError:
        return None


def _project_paths_from_result(result: dict[str, Any]) -> list[str]:
    paths: list[str] = []

    struct = result.get("structuredContent") or {}
    if "projects" in struct:
        _append_project_paths(paths, struct)
        return paths

    for item in result.get("content", []):
        if item.get("type") != "text":
            continue
        data = _parse_project_paths_json(item["text"])
        if data is not None:
            _append_project_paths(paths, data)
    return paths


async def _project_paths_at(url: str) -> list[str]:
    """Return normalised project paths open in the IDE at ``url``, or [] on failure.

    When ``get_repositories`` is called without ``projectPath`` the IDE returns
    ``isError: true`` but still reports the open-project list. Newer IDE builds may
    use ``structuredContent.projects``; some builds embed the same JSON after the
    ``Currently open projects:`` marker in ``content[0].text``.
    """
    try:
        result = await _post(url, "tools/call", {"name": "get_repositories", "arguments": {}})
        return _project_paths_from_result(result)
    except (ConnectionError, TimeoutError) as exc:
        log.debug("get_repositories at %s unreachable: %s", url, exc)
        return []
    except Exception as exc:
        log.warning("get_repositories at %s failed unexpectedly: %s", url, exc)
        return []


async def _project_matches_at(
    url: str,
    project_path: str,
    *,
    read_timeout: float | None | object = _TIMEOUT_UNSET,
    inconclusive_before: bool = False,
) -> ProbeResult:
    """Ask the IDE at ``url`` (one attempt) whether it has ``project_path`` open.

    A single attempt is enough to conclude ``MATCHED`` or ``NOT_MATCHED``. A timeout or
    server-side failure is reported as ``INDETERMINATE``: a busy IDE looks exactly like
    that, and only repeated attempts can tell. :func:`_probe_project` does the retrying,
    and passes ``inconclusive_before`` once an attempt came out that way, so that a
    connection which then fails is not taken for an empty port; see
    :func:`_classify_probe_failure`. The handshake before the request is held to the
    same rules: a port that cannot be connected to, or that is not an MCP server's,
    does not route the project, and an IDE that is known to be there and does not
    answer as itself for the moment may still have it open.
    """
    # Whether the router holds a session with the port is read before the request: a
    # request that finds the session gone forgets it (see transport._clear_session),
    # and the IDE behind it is known all the same.
    ide_known_there = url in transport._session_ids
    # Inconclusive failures are retried by _probe_project, which warns once if its
    # budget runs out, so the individual attempts stay at DEBUG.
    try:
        result = await _post(
            url,
            "tools/call",
            {"name": "get_repositories", "arguments": {"projectPath": project_path}},
            read_timeout=read_timeout,
            timeout_log_level=logging.DEBUG,
        )
    except (ConnectionError, TimeoutError, NotAnMcpServerError) as exc:
        log.debug("get_repositories at %s failed: %s", url, exc)
        return _classify_probe_failure(
            exc, inconclusive_before=inconclusive_before, ide_known_there=ide_known_there
        )
    except IdeHTTPError as exc:
        state = _classify_probe_failure(exc)
        if state is ProbeResult.NOT_MATCHED:
            _log_http_failure(f"get_repositories at {url}", exc.status_code)
        else:
            log.debug("get_repositories at %s failed: %s", url, exc)
        return state
    except Exception as exc:
        log.warning("get_repositories at %s failed unexpectedly: %s", url, exc)
        return ProbeResult.NOT_MATCHED

    if result.get("isError") is True:
        open_projects = _project_paths_from_result(result)
        if open_projects:
            log.debug(
                "IDE at %s rejected project %s; open projects: %s",
                url,
                project_path,
                open_projects,
            )
        return ProbeResult.NOT_MATCHED
    return ProbeResult.MATCHED


def _probe_deadline() -> float | None:
    if settings.probe_budget_seconds is None:
        return None
    return time.monotonic() + settings.probe_budget_seconds


async def _probe_project(
    url: str,
    project_path: str,
    *,
    deadline: float | None = None,
    stop: asyncio.Event | None = None,
) -> ProbeResult:
    """Ask the IDE at ``url`` about ``project_path``, retrying while it stays inconclusive.

    Inconclusive answers are retried until the probe budget (``deadline``, counted from
    the first attempt) runs out, so that an IDE which is merely slow to answer still ends
    up routed. ``stop`` ends the retrying early, once a sibling probe has matched. The
    last attempt is shortened to whatever is left of the budget, the pause before the
    next attempt never outlives it, and the result is ``INDETERMINATE`` when the budget
    runs out first.

    An IDE that was inconclusive once stays so for the rest of the probe, connections
    that now fail outright included: an overloaded IDE goes from not answering to not
    accepting, which is no sign of the project being closed. Its own definite answer,
    that it does not have the project, still ends the probe as usual.
    """
    if deadline is None:
        deadline = _probe_deadline()

    def spent() -> ProbeResult:
        log.warning(
            "IDE at %s kept timing out or failing for %s (project: %s)",
            url,
            _probe_budget_label(),
            project_path,
        )
        return ProbeResult.INDETERMINATE

    inconclusive_before = False
    while True:
        if stop is not None and stop.is_set():
            log.debug("Skipping probe at %s: another IDE already matched", url)
            return ProbeResult.INDETERMINATE
        attempt_timeout = settings.probe_timeout_seconds
        remaining = None if deadline is None else deadline - time.monotonic()
        if remaining is not None:
            if remaining <= 0:
                return spent()
            if attempt_timeout is None or attempt_timeout > remaining:
                attempt_timeout = remaining
        state = await _project_matches_at(
            url,
            project_path,
            read_timeout=attempt_timeout,
            inconclusive_before=inconclusive_before,
        )
        if state is not ProbeResult.INDETERMINATE:
            return state
        inconclusive_before = True
        # The attempt took time: decide on what is left now, not on what was left
        # before it, so that an attempt which used up the budget is not followed by
        # one more pause.
        remaining = None if deadline is None else deadline - time.monotonic()
        if remaining is not None:
            if remaining <= 0:
                return spent()
            pause = min(probe._PROBE_RETRY_SECONDS, remaining)
        else:
            pause = probe._PROBE_RETRY_SECONDS
        await asyncio.sleep(pause)


async def _discover_ide(project_path: str) -> str | None:
    """Concurrently probe all candidate ports; return the URL that owns the project.

    Probing stops as soon as one IDE matches. Returns ``None`` only when every port
    conclusively does not have the project. Raises :class:`IdeBusyError` when no IDE
    matched but at least one stayed inconclusive until the budget ran out: that is not
    evidence that the project is closed, so the caller must not treat it as such.
    """
    normalized = _norm(project_path)
    deadline = _probe_deadline()
    matched = asyncio.Event()

    async def probe(port: int) -> tuple[int, str, ProbeResult]:
        url = _stream_url(port)
        state = await _probe_project(
            url, normalized, deadline=deadline, stop=matched
        )
        if state is ProbeResult.MATCHED:
            matched.set()
        return port, url, state

    tasks = [asyncio.ensure_future(probe(p)) for p in _candidate_ports()]
    states: dict[int, tuple[str, ProbeResult]] = {}
    pending: set[asyncio.Future] = set(tasks)
    try:
        while pending:
            done, pending = await asyncio.wait(
                pending, return_when=asyncio.FIRST_COMPLETED
            )
            for task in done:
                port, url, state = task.result()
                states[port] = (url, state)
            if any(state is ProbeResult.MATCHED for _, state in states.values()):
                break
    finally:
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    for _, (url, state) in sorted(states.items()):
        if state is ProbeResult.MATCHED:
            log.info("Discovered %s → %s", normalized, url)
            return url

    inconclusive = [
        url for url, state in states.values() if state is ProbeResult.INDETERMINATE
    ]
    if inconclusive:
        raise IdeBusyError(
            f"No JetBrains IDE answered for project: {normalized}\n"
            f"{', '.join(inconclusive)} kept timing out or failing for "
            f"{_probe_budget_label()}. The IDE may be busy, or the project is simply "
            "not open; nothing was changed. Retry the call once the IDE responds."
        )
    return None




