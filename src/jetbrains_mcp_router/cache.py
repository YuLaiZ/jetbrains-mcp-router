"""Path normalisation plus the persistent route and tool-list caches, guarded by a file lock."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from mcp import types

from .settings import settings
from .transport import _remember_tool_timeout_semantics

log = logging.getLogger("jetbrains-mcp-router")

if os.name == "nt":  # each of the two exists on one platform family only
    import msvcrt
else:
    import fcntl


def _norm(p: str) -> str:
    """Resolve and case-fold (Windows) a path for stable cache keys."""
    resolved = str(Path(p).resolve())
    return resolved.casefold() if sys.platform == "win32" else resolved


_route_cache: dict[str, str] = {}  # normalised project path → IDE stream URL
_LOCK_RETRY_SECONDS = 0.05  # Windows' lock call does not wait, so it is retried


def _lock_path_for(path: Path) -> Path:
    """The file the processes writing ``path`` take turns at."""
    return path.with_name(path.name + ".lock")


def _lock_path() -> Path:
    return _lock_path_for(settings.cache_path)


@contextmanager
def _exclusive_lock(path: Path) -> Iterator[None]:
    """Hold a lock on ``path`` that excludes other processes, for the duration of the block.

    Every coding-agent session runs its own router process and all of them share the
    cache file, so this is what keeps one process's write from clobbering another's.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+b") as handle:
        if os.name == "nt":
            # msvcrt.locking() locks from the current position and only tries once, so
            # seek to the start and retry until the lock is ours. Locking a byte past
            # the end of the empty lock file is allowed.
            handle.seek(0)
            while True:
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    time.sleep(_LOCK_RETRY_SECONDS)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)


def _read_cache_file() -> dict[str, str]:
    """The routes held by the cache file, or ``{}`` when there are none to use.

    A damaged file counts as empty: routes are only a shortcut, and anything missing is
    discovered again when it is next needed.
    """
    try:
        data = json.loads(settings.cache_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        log.warning("Cache file %s is unreadable (%s); starting it afresh", settings.cache_path, exc)
        return {}
    return data if isinstance(data, dict) else {}


def _write_json_atomically(path: Path, data: Any) -> None:
    """Replace the file at ``path`` with ``data`` as JSON, in one step.

    The content goes to a temporary file next to ``path``, which then takes its place.
    A reader therefore sees either the old content or the new one, never a half-written
    file.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    try:  # a temporary file is private by default; keep the permissions the file had
        permissions = path.stat().st_mode & 0o777
    except OSError:
        permissions = 0o644
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f"{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary = Path(handle.name)
            json.dump(data, handle, indent=2, ensure_ascii=False)
        temporary.chmod(permissions)
        os.replace(temporary, path)
    except BaseException:
        if temporary is not None:
            with contextlib.suppress(OSError):
                temporary.unlink()
        raise


def _write_cache_file(routes: dict[str, str]) -> None:
    """Replace the cache file with ``routes``; see :func:`_write_json_atomically`."""
    _write_json_atomically(settings.cache_path, routes)


def _load_cache() -> None:
    if not settings.cache_path.exists():
        return
    routes = _read_cache_file()
    _route_cache.update(routes)
    log.info("Loaded %d route(s) from %s", len(routes), settings.cache_path)


def _store_route(project_path: str, url: str | None) -> None:
    """Remember ``project_path → url``, or forget the route when ``url`` is ``None``.

    Both the in-memory copy and the cache file are updated. The file receives only this
    one change, merged into whatever it holds at the time: other router processes write
    to it too, and storing this process's whole in-memory copy would drop routes they
    added and bring back routes they removed.

    It blocks until the cache lock is free, so code running on the event loop awaits it
    through :func:`asyncio.to_thread`.
    """
    if url is None:
        _route_cache.pop(project_path, None)
    else:
        _route_cache[project_path] = url
    try:
        with _exclusive_lock(_lock_path()):
            routes = _read_cache_file()
            if url is None:
                routes.pop(project_path, None)
            else:
                routes[project_path] = url
            _write_cache_file(routes)
    except Exception as exc:
        log.error("Cache save failed: %s", exc)


def _save_cache() -> None:
    """Replace the cache file with this process's in-memory routes.

    For callers that hold the complete picture. Routing itself records one route at a
    time through :func:`_store_route`, which is the form that is safe across processes.
    """
    try:
        with _exclusive_lock(_lock_path()):
            _write_cache_file(dict(_route_cache))
    except Exception as exc:
        log.error("Cache save failed: %s", exc)


def _store_tools_cache(
    tools: dict[str, types.Tool], *, complete: bool = True
) -> dict[str, types.Tool]:
    """Keep the union of the IDEs' tool lists for when no IDE is running, and return it.

    The unfiltered union goes in, so that a tool named by ``denyTools`` later is still
    removed on the way out. Every router process that gets a list writes the whole
    file; the lock keeps two of them from interleaving, and the last one wins.

    ``complete`` says whether every IDE that is there gave its list. One that is there
    but did not answer in time may hold tools of its own, and a list taken without it
    is short of them. Such a list is not written over the file: under the lock it is
    merged into what the file holds at the moment, its own tools winning and every
    other kept. The list the file holds afterwards is returned; where the lock could
    not even be taken, that is ``tools`` as given.

    It blocks until that lock is free, so code running on the event loop awaits it
    through :func:`asyncio.to_thread`.
    """
    try:
        with _exclusive_lock(_lock_path_for(settings.tools_cache_path)):
            if not complete:
                kept = _read_tools_cache()
                kept.update(tools)
                tools = kept
            # By the names the protocol uses: without that a tool's ``_meta`` is
            # stored as ``meta``, and does not read back as one.
            data = {
                "tools": [
                    tool.model_dump(mode="json", exclude_none=True, by_alias=True)
                    for tool in tools.values()
                ]
            }
            _write_json_atomically(settings.tools_cache_path, data)
    except Exception as exc:
        log.warning("Could not keep the tool list in %s: %s", settings.tools_cache_path, exc)
    return tools


def _read_tools_cache() -> dict[str, types.Tool]:
    """The tool list kept in the file, or ``{}`` when there is none to use.

    A missing or damaged file counts as empty, and so does an entry that does not read
    as a tool: the list only stands in until an IDE answers again.
    """
    try:
        data = json.loads(settings.tools_cache_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        log.warning("Tools cache %s is unreadable (%s); ignoring it", settings.tools_cache_path, exc)
        return {}
    if not isinstance(data, dict) or not isinstance(data.get("tools"), list):
        log.warning("Tools cache %s does not hold a tool list; ignoring it", settings.tools_cache_path)
        return {}

    tools: dict[str, types.Tool] = {}
    for item in data["tools"]:
        try:
            tool = types.Tool.model_validate(item)
        except Exception:  # pydantic's ValidationError; pydantic is mcp's dependency
            log.warning("Ignoring a tool in the tools cache %s that does not read as one", settings.tools_cache_path)
            continue
        if tool.name not in tools:
            tools[tool.name] = tool
    return tools


def _load_tools_cache() -> dict[str, types.Tool]:
    """The tool list :func:`_store_tools_cache` kept, or ``{}`` when there is none to use."""
    tools = _read_tools_cache()
    for name, tool in tools.items():
        # Same as for a list an IDE gives: a tool's timeout argument only counts for
        # the router's read timeout once its schema has been classified.
        _remember_tool_timeout_semantics(name, tool.input_schema)
    if tools:
        log.info("No IDE answered; using %d tool(s) kept in %s", len(tools), settings.tools_cache_path)
    return tools



