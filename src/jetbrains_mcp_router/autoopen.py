"""Opening a project: start an IDE when needed and resolve a project path to a route."""

from __future__ import annotations

import asyncio
import logging
import subprocess
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TypeVar

from . import cache, ports, transport
from .cache import _norm, _store_route
from .discover import _discover_ide, _probe_project, _project_matches_at
from .ports import (
    _ide_config_dirs,
    _jetbrains_config_root,
    _mcp_server_switched_off,
    _scanned_ports_description,
)
from .probe import IdeBusyError, ProbeResult, _probe_budget_label
from .recent_projects import _recent_projects_for, _RecentProject
from .settings import settings
from .transport import _initialize

log = logging.getLogger("jetbrains-mcp-router")

_T = TypeVar("_T")


class IdeOpenError(RuntimeError):
    """An IDE that was to be started for a project could not be, or did not open it in time."""


def _configured_ide(project_root: Path) -> str | None:
    """The IDE that ``ideForProject`` names for ``project_root``, if it names one."""
    normalized = _norm(str(project_root))
    for project, product in settings.ide_for_project.items():
        if _norm(project) == normalized:
            return product
    return None


async def _ide_reachable(product: str) -> bool:
    """Whether the MCP server of IDE ``product`` answers on one of its endpoints."""
    for url in ports._urls_of_ide(product):
        try:
            await _initialize(url, read_timeout=settings.probe_timeout_seconds)
        except Exception:
            continue
        return True
    return False


async def _choose_ide(candidates: list[_RecentProject], project_root: Path) -> str:
    """The IDE to open ``project_root`` with.

    ``ideForProject`` decides when it names the project. Otherwise, of the IDEs that
    opened the project before, one whose MCP server answers right now is preferred
    over one that would have to be started, and among those the one that used the
    project most recently. ``candidates`` is not empty; see :func:`_recent_projects_for`.
    """
    configured = _configured_ide(project_root)
    if configured is not None:
        return configured
    if len(candidates) > 1:
        reachable = await asyncio.gather(*(_ide_reachable(c.product) for c in candidates))
        answering = [c for c, up in zip(candidates, reachable, strict=True) if up]
        if answering:
            candidates = answering
    return max(candidates, key=lambda candidate: candidate.activated).product


async def _project_open_at(product: str, project_root: Path) -> str | None:
    """The URL of IDE ``product`` if it has ``project_root`` open, else ``None``.

    The IDE's own endpoints are asked directly, from its configuration and, where
    auto-discovery is on, from its running instance's file. Discovery only scans the
    candidates, which need not include all of them: with a port range that stops short
    of the IDE's port, an IDE can have the project open and still be missed, and that
    is no reason to start it again.

    Each port gets the usual probe budget, as in discovery. One that stays inconclusive
    is not proof that the project is closed: the IDE may merely be busy, so
    :class:`IdeBusyError` is raised and nothing is started.
    """
    normalized = _norm(str(project_root))
    for url in ports._urls_of_ide(product):
        state = await _probe_project(url, normalized)
        if state is ProbeResult.MATCHED:
            log.info("%s has %s open already; nothing to start", product, project_root)
            return url
        if state is ProbeResult.INDETERMINATE:
            raise IdeBusyError(
                f"IDE at {url} did not answer for project {normalized} within "
                f"{_probe_budget_label()} (it may be busy or unresponsive). It may have "
                f"the project open, so {product} was not started; retry the call once "
                "the IDE responds."
            )
    return None


_LAUNCH_EXIT_SECONDS = 2.0  # how long a launcher has to fail by exiting before it is left alone
_OPEN_POLL_SECONDS = 0.5  # pause between two probes of an IDE that is opening a project
_OPEN_PORT_REREAD_SECONDS = 3.0  # how often a starting IDE's settings are read again


def _launch_command(product: str, project_root: Path) -> list[str]:
    """The command that starts ``product`` with ``project_root``.

    The project is one argument of its own. It replaces an argument that is exactly
    ``{project}``, and otherwise goes last, which is what ``open … --args <directory>``
    on macOS and a bare executable elsewhere expect.
    """
    command = settings.open_commands[product]
    if "{project}" in command:
        return [str(project_root) if arg == "{project}" else arg for arg in command]
    return [*command, str(project_root)]


def _launch_ide(product: str, project_root: Path) -> None:
    """Start ``product`` with ``project_root``, and return without waiting for the IDE.

    The command comes from ``openCommands`` and runs as it is, not through a shell,
    with the project as one argument. Its output is dropped: an IDE started this way
    outlives the router, which must not be what it blocks on.
    """
    command = _launch_command(product, project_root)
    log.info("Starting %s to open %s: %s", product, project_root, command)
    process = subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,  # the IDE is not to go down with the router
    )
    # A launcher such as macOS' open exits at once, and a non-zero status is the only
    # way it has to say that the IDE could not be started. One that stays in front of
    # the IDE never exits, so waiting any longer would only delay the project.
    try:
        status = process.wait(timeout=_LAUNCH_EXIT_SECONDS)
    except subprocess.TimeoutExpired:
        return
    if status != 0:
        raise IdeOpenError(
            f"Starting {product} to open {project_root} failed: {command} exited with "
            f"status {status}. Check its command under openCommands."
        )


async def _wait_for_project(product: str, project_root: Path) -> str:
    """Wait until IDE ``product`` has ``project_root`` open, and return its URL.

    Only the IDE's own endpoints are asked, one probe at a time, and ``openTimeout``
    alone bounds the wait. An IDE that has just been started is slow to answer and
    rejects what it accepts a moment later, so neither a rejection nor a timeout here
    counts against it, unlike in :func:`_probe_project`. Its endpoints are read again
    every few seconds, because an IDE that finds its default port taken moves to
    another one, which it records in its settings and, on newer builds, in its
    discovery file.

    Raises :class:`IdeOpenError` when the timeout runs out.
    """
    normalized = _norm(str(project_root))
    deadline = time.monotonic() + settings.open_timeout_seconds
    urls = ports._urls_of_ide(product)
    reread_at = time.monotonic() + _OPEN_PORT_REREAD_SECONDS
    while True:
        for url in urls:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            attempt_timeout = remaining
            if settings.probe_timeout_seconds is not None:
                attempt_timeout = min(settings.probe_timeout_seconds, remaining)
            state = await _project_matches_at(url, normalized, read_timeout=attempt_timeout)
            if state is ProbeResult.MATCHED:
                log.info("%s has opened %s", product, project_root)
                return url
        if time.monotonic() >= deadline:
            raise IdeOpenError(
                f"{product} was started to open {project_root} but did not have it open "
                f"within {settings.open_timeout_seconds:g}s. The IDE may be showing a dialog, "
                "for example asking whether to trust the project, or its MCP server "
                "may not be enabled. Look at the IDE, then retry the call."
            )
        if time.monotonic() >= reread_at:
            urls = ports._urls_of_ide(product)
            reread_at = time.monotonic() + _OPEN_PORT_REREAD_SECONDS
        await asyncio.sleep(min(_OPEN_POLL_SECONDS, deadline - time.monotonic()))


_open_seq = 0
_last_open_id: dict[str, int] = {}  # IDE URL → sequence number of the latest auto-open


async def _start_and_wait(product: str, project_root: Path) -> str:
    """Start the IDE, wait until it has ``project_root`` open, and let it settle.

    The settle time is optional. It gives the IDE a moment to load the project before
    the first call goes through; it is no promise that indexing is done.
    """
    global _open_seq
    try:
        await asyncio.to_thread(_launch_ide, product, project_root)
    except OSError as exc:
        raise IdeOpenError(f"Starting {product} to open {project_root} failed: {exc}") from exc
    url = await _wait_for_project(product, project_root)
    if settings.open_settle_seconds:
        log.info(
            "Giving %s %gs to load the project before the first call",
            product, settings.open_settle_seconds,
        )
        await asyncio.sleep(settings.open_settle_seconds)
    _open_seq += 1
    _last_open_id[url] = _open_seq
    return url


class _Shared:
    """A task that callers wait on together, and how many of them still do.

    The count is what lets the last of them let go of the task, see _wait_shared().
    """

    def __init__(self, task: asyncio.Task) -> None:
        self.task = task
        self.waiting = 0


def _forget_shared(
    shared_by: dict[str, _Shared], key: str, shared: _Shared, task: asyncio.Task
) -> None:
    """Forget ``task`` under ``key`` once it is done, and see its exception if no waiter did.

    Only the entry that holds this very task is forgotten: by the time a task is done,
    its last waiter may have given up on it and a new task may have taken its place.
    """
    if shared_by.get(key) is shared:
        del shared_by[key]
    if not task.cancelled():
        task.exception()  # seen here, so a failure nobody waited for is not reported


async def _wait_shared(
    shared_by: dict[str, _Shared], key: str, start: Callable[[], Awaitable[_T]]
) -> _T:
    """Wait for what ``start`` does for ``key``, once for all who ask while it runs.

    The first caller starts the task and puts it under ``key``; callers coming in
    meanwhile wait on that one. Each waits behind a shield, so that a caller which
    gives up leaves the others their result. A task that nobody waits for any more
    is cancelled: with the probe budget off it would otherwise go on probing, or
    wait for an IDE to open the project, for callers that are gone.
    """
    shared = shared_by.get(key)
    if shared is None or shared.task.done():
        # A task that is done, its done-callback not run yet in this very tick, is
        # not joined: that would hand out the finished or failed result of the
        # routing before, where one is to begin afresh.
        task = asyncio.ensure_future(start())
        shared = _Shared(task)
        shared_by[key] = shared
        task.add_done_callback(lambda done: _forget_shared(shared_by, key, shared, done))
    shared.waiting += 1
    try:
        return await asyncio.shield(shared.task)
    finally:
        shared.waiting -= 1
        if shared.waiting <= 0 and not shared.task.done():
            # Forgotten before it is cancelled, so that a caller coming in now
            # starts afresh instead of joining a task that is on its way out.
            if shared_by.get(key) is shared:
                del shared_by[key]
            shared.task.cancel()


_opening: dict[str, _Shared] = {}  # normalised project root → its opening in progress


async def _open_project(product: str, project_root: Path) -> str:
    """Open ``project_root`` in IDE ``product``; concurrent requests share one opening.

    Within this router process every caller that gets here while an opening is under
    way waits on that one, so the IDE is started once and all of them get its result.
    A caller that gives up does not end the opening for the others; only when the
    last one does is the opening called off (see _wait_shared()). Across processes
    nothing is shared: the IDE itself makes little of a repeated request to open a
    project it is already opening.
    """
    return await _wait_shared(
        _opening, _norm(str(project_root)), lambda: _start_and_wait(product, project_root)
    )


async def _open_if_possible(recent: list[_RecentProject]) -> tuple[str | None, str | None]:
    """Start an IDE for a project that none has open, and wait for it to open the project.

    ``recent`` are the IDEs that opened the project before, as :func:`_recent_projects_for`
    found them for the path that was asked for. The root they recorded is what gets
    opened, even when that path lies inside it. Returns the IDE's URL and name, or
    ``(None, None)`` when ``autoOpen`` is off or no IDE knows the project.
    """
    if not settings.auto_open or not recent:
        return None, None
    root = recent[0].path
    product = await _choose_ide(recent, root)

    url = await _project_open_at(product, root)
    if url is not None:
        return url, None

    installed = _ide_config_dirs(_jetbrains_config_root()).get(product, [])
    if _mcp_server_switched_off(installed):
        raise RuntimeError(
            f"{product}, which opened {root} before, was not started: its built-in MCP "
            "server is switched off in its settings, so the router could not route to "
            "it. Enable the server in that IDE, or open the project in another one."
        )
    if product not in settings.open_commands:
        raise RuntimeError(
            f"{product}, which opened {root} before, was not started: openCommands has "
            "no command for it. Add one in the config file, or name another IDE for "
            "the project in ideForProject."
        )
    return await _open_project(product, root), product


def _no_ide_error(project_path: str, recent: list[_RecentProject]) -> RuntimeError:
    """The error for a project that no IDE has open, saying what else is known about it.

    When an IDE opened the project before, which one is worth passing on: the agent
    can tell the user which IDE to start.
    """
    message = (
        f"No JetBrains IDE found for project: {project_path}\n"
        f"{_scanned_ports_description()} "
        "Is the IDE running with its built-in MCP server enabled?"
    )
    if recent and not settings.auto_open:
        last = max(recent, key=lambda candidate: candidate.activated).product
        message += f" The IDEs' recent project lists show it was last opened in {last}."
    return RuntimeError(message)


_inflight_routes: dict[str, _Shared] = {}  # normalised project path → its routing in progress


async def _resolve_route(project_path: str) -> tuple[str, str | None]:
    """Route ``project_path`` once for all the calls asking at the same time.

    Calls for the same project that come in while one routing is under way wait on
    that one (see _wait_shared()), so that the ports are probed once and not once
    per call, and an IDE is started once. The result is the same for all of them,
    as _resolve_route_alone() gives it; what each call then sends to the IDE is its
    own and goes through as ever.
    """
    return await _wait_shared(
        _inflight_routes, _norm(project_path), lambda: _resolve_route_alone(project_path)
    )


async def _resolve_route_alone(project_path: str) -> tuple[str, str | None]:
    """Route ``project_path``: return its IDE's URL, and the IDE started for it, if any.

    The second value is set only when no IDE had the project open and this call had it
    opened by starting an IDE that opened it before (see :func:`_open_if_possible`).
    That IDE may still be loading the project, which the caller may want to pass on.
    How long the routing took, an IDE started for it included, is logged at DEBUG.
    """
    started = time.perf_counter()
    try:
        normalized = _norm(project_path)

        if normalized in cache._route_cache:
            url = cache._route_cache[normalized]
            state = await _probe_project(url, normalized)
            if state is ProbeResult.MATCHED:
                return url, None
            if state is ProbeResult.INDETERMINATE:
                # A busy IDE is not proof that the project was closed: keep the cached
                # route and fail the call instead of re-probing every port.
                raise IdeBusyError(
                    f"IDE at {url} did not answer for project {normalized} within "
                    f"{_probe_budget_label()} (it may be busy or unresponsive). "
                    "The cached route was kept; retry the call once the IDE responds."
                )
            log.warning(
                "IDE at %s no longer has project %s (port reassigned?); re-discovering",
                url, normalized,
            )
            transport._clear_session(url)
            await asyncio.to_thread(_store_route, normalized, None)

        url = await _discover_ide(normalized)
        opened_in = None
        if url is None:
            # No IDE has the project open, and none was inconclusive, or _discover_ide
            # would have raised: only now is starting an IDE worth considering.
            recent = _recent_projects_for(Path(normalized))
            url, opened_in = await _open_if_possible(recent)
            if url is None:
                raise _no_ide_error(normalized, recent)
        await asyncio.to_thread(_store_route, normalized, url)
        return url, opened_in
    finally:
        log.debug(
            "Routing %s: elapsed_ms=%.2f", project_path, (time.perf_counter() - started) * 1000
        )


async def _route(project_path: str) -> str:
    """Return the IDE URL for ``project_path``, using the cache when valid."""
    url, _ = await _resolve_route(project_path)
    return url
