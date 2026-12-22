"""IDE discovery: find the IDE that owns a project by probing candidate ports."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path
from typing import Any

from . import ports, probe, transport
from .cache import _norm
from .ports import _url_port
from .probe import (
    IdeBusyError,
    IdeHTTPError,
    NotAnMcpServerError,
    ProbeResult,
    _classify_probe_failure,
    _log_http_failure,
    _probe_budget_label,
)
from .settings import _TIMEOUT_UNSET, settings
from .transport import _post

log = logging.getLogger("jetbrains-mcp-router")


def _append_project_path(paths: list[str], repo: Any) -> None:
    if not isinstance(repo, dict):
        return
    path = repo.get("path") or repo.get("projectPath") or repo.get("rootPath") or ""
    if isinstance(path, str) and path:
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


def _project_paths_from_result(result: dict[str, Any]) -> list[str] | None:
    """The open-project paths an answer carries, or ``None`` when it carries no list.

    ``[]`` is a list the IDE gave that happens to be empty: no project is open there.
    ``None`` is no list at all, which is what an error of the IDE's own looks like, and
    an answer the router cannot read. Newer IDE builds use ``structuredContent.projects``;
    some embed the same JSON after the ``Currently open projects:`` marker in
    ``content[0].text``. A list, or an object holding one as ``projects``, counts from
    wherever it comes; anything else does not.
    """
    found: list[Any] = [result.get("structuredContent")]
    content = result.get("content")
    for item in content if isinstance(content, list) else []:
        if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
            found.append(_parse_project_paths_json(item["text"]))
    for data in found:
        listed = data.get("projects") if isinstance(data, dict) else data
        if not isinstance(listed, list):
            continue
        paths: list[str] = []
        _append_project_paths(paths, data)
        # Only an empty list or a list whose every entry parses as a path is complete
        # enough to rule the target project out; a partial list skips ahead to the next
        # block, and yields None if no complete list is found.
        if len(paths) == len(listed):
            return paths
    return None


def _names_project(open_projects: list[str], project_path: str) -> bool:
    """Whether ``open_projects`` names ``project_path`` or a directory holding it.

    Asked about a path inside a project it has open, the IDE fails the call and
    lists the project's root: that is the IDE having the project, not rejecting
    the path. The paths on both sides are normalised, as the list was on its way in.
    """
    norm = _norm(project_path)
    if norm in open_projects:
        return True
    try:
        target = Path(norm)
    except (OSError, ValueError):
        return False
    for opened in open_projects:
        try:
            if target.is_relative_to(Path(opened)):
                return True
        except (OSError, ValueError):
            continue
    return False


async def _project_paths_at(url: str) -> list[str]:
    """Return normalised project paths open in the IDE at ``url``, or [] on failure.

    When ``get_repositories`` is called without ``projectPath`` the IDE returns
    ``isError: true`` but still reports the open-project list. Newer IDE builds may
    use ``structuredContent.projects``; some builds embed the same JSON after the
    ``Currently open projects:`` marker in ``content[0].text``.
    """
    try:
        result = await _post(url, "tools/call", {"name": "get_repositories", "arguments": {}})
        return _project_paths_from_result(result) or []
    except (ConnectionError, TimeoutError) as exc:
        log.debug("get_repositories at %s unreachable: %s", url, exc)
        return []
    except Exception as exc:
        log.warning("get_repositories at %s failed unexpectedly: %s", url, exc)
        return []


def _text_of(result: dict[str, Any]) -> str:
    """The text blocks of an answer, joined; an error text is read from here."""
    content = result.get("content")
    if not isinstance(content, list):
        return ""
    return "\n".join(
        item["text"]
        for item in content
        if isinstance(item, dict)
        and item.get("type") == "text"
        and isinstance(item.get("text"), str)
    )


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

    An ``isError`` answer is judged by what it says of the IDE's open projects, not
    as a rejection of ``project_path``: one that lists the project, or that names no
    list the router can read, leaves the question open the way a timeout does. Only
    the IDE's own word that the project is not open, or a list without it, settles it.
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

    if not isinstance(result, dict):
        log.debug("get_repositories at %s returned non-object result: %r", url, result)
        return ProbeResult.INDETERMINATE

    if result.get("isError") is True:
        open_projects = _project_paths_from_result(result)
        if open_projects is not None:
            if _names_project(open_projects, project_path):
                # The IDE lists the project and failed all the same: it has the
                # project open and could not say so. Not a match, and no proof of
                # anything else either.
                log.debug(
                    "get_repositories at %s failed although it has project %s open",
                    url, project_path,
                )
                return ProbeResult.INDETERMINATE
            # A list that does not name the project, empty or not: it is not open here.
            if open_projects:
                log.debug(
                    "IDE at %s rejected project %s; open projects: %s",
                    url,
                    project_path,
                    open_projects,
                )
            return ProbeResult.NOT_MATCHED
        text = _text_of(result)
        if "doesn't correspond to any open project" in text:
            # The IDE says so itself, where its list could not be read.
            log.debug("IDE at %s rejected project %s: %s", url, project_path, text)
            return ProbeResult.NOT_MATCHED
        # No list to go by, and the IDE does not say the project is closed: an
        # error of its own. It may well have the project open.
        log.debug(
            "get_repositories at %s failed without naming its open projects: %s",
            url, text or result,
        )
        return ProbeResult.INDETERMINATE
    has_content = isinstance(result.get("content"), list)
    has_structured = isinstance(result.get("structuredContent"), dict)
    if not has_content and not has_structured and result.get("isError") is not False:
        log.debug("get_repositories at %s returned incomplete tool result: %r", url, result)
        return ProbeResult.INDETERMINATE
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


def _instance_has_project(instance: ports._IdeInstance, normalized: str) -> bool:
    """Whether a running IDE's ``openProjectPaths`` names ``normalized`` or a directory above it."""
    for raw in instance.open_projects:
        try:
            if Path(normalized).is_relative_to(Path(_norm(raw))):
                return True
        except (OSError, ValueError):
            # A path the router cannot read is skipped; the one after it may be the project's.
            continue
    return False


def _probe_order(urls: list[str], project_path: str) -> list[str]:
    """The URLs in the order their probes are started.

    First the running IDEs whose ``openProjectPaths`` name the project or a directory
    above it, then the IDEs the router holds a session with, which have an IDE behind
    them for sure, then the rest in their order (a stable sort). Every URL is probed
    all the same, at once (see _discover_ide): the order decides which probe goes
    first, never which probes wait for which. The paths are a hint from files written
    as the IDEs started, so a project none of them names is routed all the same when
    an IDE has it open.
    """
    normalized = _norm(project_path)
    preferred: set[str] = set()
    if ports._discovery_allowed():
        for instance in ports._read_discovery_instances():
            if _instance_has_project(instance, normalized):
                preferred.add(instance.url)

    def rank(url: str) -> int:
        if url in preferred:
            return 0
        if url in transport._session_ids:
            return 1
        return 2

    return sorted(urls, key=rank)


async def _discover_ide(project_path: str) -> str | None:
    """Concurrently probe every candidate endpoint; return the URL that owns the project.

    Every candidate is probed at once, the most promising first (see _probe_order), and
    all share one deadline: the probe budget, counted from here. Probing stops as
    soon as one IDE matches, whatever the others are doing, so that an IDE which is
    busy, or one that does not answer at all while the probe timeout is off, holds
    nobody up and is cancelled with the rest. Returns ``None`` only when every port
    conclusively does not have the project. Raises :class:`IdeBusyError` when no IDE
    matched but at least one stayed inconclusive until the budget ran out: that is not
    evidence that the project is closed, so the caller must not treat it as such.
    """
    normalized = _norm(project_path)
    deadline = _probe_deadline()
    matched = asyncio.Event()

    async def probe(url: str) -> tuple[str, ProbeResult]:
        state = await _probe_project(
            url, normalized, deadline=deadline, stop=matched
        )
        if state is ProbeResult.MATCHED:
            matched.set()
        return url, state

    tasks = [asyncio.ensure_future(probe(u)) for u in _probe_order(ports._candidate_urls(), normalized)]
    states: dict[str, ProbeResult] = {}
    pending: set[asyncio.Future] = set(tasks)
    try:
        while pending:
            done, pending = await asyncio.wait(
                pending, return_when=asyncio.FIRST_COMPLETED
            )
            for task in done:
                url, state = task.result()
                states[url] = state
            if any(state is ProbeResult.MATCHED for state in states.values()):
                break
    finally:
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    # By port, so that of two IDEs that have the project the one on the lower port
    # is routed to, as it was when candidates were ports alone.
    for url, state in sorted(states.items(), key=lambda item: _url_port(item[0])):
        if state is ProbeResult.MATCHED:
            log.info("Discovered %s → %s", normalized, url)
            return url

    inconclusive = [url for url, state in states.items() if state is ProbeResult.INDETERMINATE]
    if inconclusive:
        raise IdeBusyError(
            f"No JetBrains IDE answered for project: {normalized}\n"
            f"{', '.join(inconclusive)} kept timing out or failing for "
            f"{_probe_budget_label()}. The IDE may be busy, or the project is simply "
            "not open; nothing was changed. Retry the call once the IDE responds."
        )
    return None
