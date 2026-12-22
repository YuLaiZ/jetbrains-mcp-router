"""Entry point: logging setup and main()."""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from pathlib import Path

import httpx
from mcp.server import NotificationOptions
from mcp.server.models import InitializationOptions
from mcp.server.stdio import stdio_server

from . import server as server_module
from . import transport
from .cache import _load_cache
from .server import server
from .settings import _load_settings, settings
from .transport import _timeout

log = logging.getLogger("jetbrains-mcp-router")


def _initialization_options() -> InitializationOptions:
    # tools_changed: the router announces a changed tool list itself, see
    # _announce_tools_if_changed(), so the client must be told it may get such notices.
    return server.create_initialization_options(
        notification_options=NotificationOptions(tools_changed=True)
    )


async def _close() -> None:
    # The order matters: announcements the router started in the background still
    # send through the IDE HTTP client, so they are cancelled and waited out
    # before the client closes. Closing the client first would leave every such
    # task to fail inside its own error handling, silently dropping the notice.
    await server_module._cancel_background()
    await transport._http.aclose()


async def _run() -> None:
    _load_cache()
    # Do not inherit proxy environment variables (e.g. ALL_PROXY=socks5://...):
    # IDE traffic targets the local IDE endpoint, and a SOCKS proxy env var would
    # otherwise fail at startup when optional socksio is not installed.
    transport._http = httpx.AsyncClient(timeout=_timeout(), trust_env=False)
    try:
        async with stdio_server() as (read_stream, write_stream):
            await server.run(read_stream, write_stream, _initialization_options())
    finally:
        await _close()


def _make_log_handlers() -> list[logging.Handler]:
    # The two log settings are read here, not just at startup, so that they take effect
    # whether they come from the config file (settings.debug, settings.log_file) or the environment.
    debug = os.environ.get("JBMCP_DEBUG") or settings.debug
    stderr_handler = logging.StreamHandler(sys.stderr)
    stderr_handler.setLevel(logging.DEBUG if debug else logging.WARNING)
    handlers: list[logging.Handler] = [stderr_handler]

    # Like the setting, the variable takes ~; "" stays "no file logging".
    log_file = os.path.expanduser(os.environ.get("JBMCP_LOG_FILE", settings.log_file))
    if log_file:
        Path(log_file).parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(log_file, encoding="utf-8")
        file_handler.setLevel(logging.INFO)
        handlers.append(file_handler)

    return handlers


def main() -> None:
    fmt = "%(asctime)s %(levelname)s %(name)s: %(message)s"
    # The config file may name the log file, so it has to be read before logging starts.
    problems = _load_settings()
    handlers = _make_log_handlers()

    # Root logger accepts everything; per-handler levels do the filtering.
    logging.basicConfig(level=logging.DEBUG, format=fmt, handlers=handlers)
    for problem in problems:
        log.warning("%s", problem)

    asyncio.run(_run())


if __name__ == "__main__":
    main()
