"""Probe outcomes: the result enum, HTTP error types, and probe failure classification."""

from __future__ import annotations

import logging
import sys
from enum import Enum, auto

import httpx

from .settings import settings

log = logging.getLogger("jetbrains-mcp-router")

_PROBE_RETRY_SECONDS = 1.0  # pause between retries of an inconclusive probe
_TRANSIENT_HTTP_STATUSES = frozenset({408, 429})  # besides 5xx


class ProbeResult(Enum):
    """Outcome of asking the IDE at one endpoint whether it has a project open."""

    MATCHED = auto()  # the IDE accepted projectPath
    NOT_MATCHED = auto()  # nothing listening there, or the IDE does not have it open
    INDETERMINATE = auto()  # the endpoint accepted the connection, then stalled or failed


class IdeHTTPError(Exception):
    """An IDE endpoint answered with an HTTP error status."""

    def __init__(self, url: str, method: str, status_code: int) -> None:
        super().__init__(f"IDE at {url} returned HTTP {status_code} for {method}")
        self.url = url
        self.method = method
        self.status_code = status_code


class NotAnMcpServerError(Exception):
    """An endpoint answered, but not as an MCP server the router can use.

    Either its body was no JSON-RPC response at all, or its answer to ``initialize``
    named no server or offered no tools. Something else is listening on that port, or
    an IDE answered before (or after) its MCP server could; see
    :func:`_classify_probe_failure` for what a probe makes of the difference.
    """

    def __init__(self, url: str, detail: str) -> None:
        super().__init__(f"The endpoint at {url} did not answer as an MCP server: {detail}")
        self.url = url
        self.detail = detail


class IdeBusyError(RuntimeError):
    """No IDE would confirm or deny a project before the probe budget ran out."""


def _log_http_failure(action: str, status_code: int) -> None:
    """Log an HTTP error status returned by an IDE endpoint.

    401 comes from an IDE's restricted endpoint, which needs an auth token. It is
    expected whenever a candidate port happens to be one, so it is not a warning.
    """
    if status_code == 401:
        log.debug("%s: HTTP 401 (restricted endpoint, skipped)", action)
    else:
        log.warning("%s failed: HTTP %d", action, status_code)


def _classify_probe_failure(
    exc: Exception,
    *,
    inconclusive_before: bool = False,
    ide_known_there: bool = False,
) -> ProbeResult:
    """Map a failed probe to a :class:`ProbeResult`.

    An endpoint that accepted the connection and then stalled or failed leaves the
    question open: a busy IDE looks exactly like that. So does one that accepts the
    connection and cuts it without answering, which a port with nothing on it cannot
    do. Nothing listening, a rejected connection, an HTTP client error or any other
    definite answer means the port does not route the project.

    A connection that is not even made normally means that nothing is listening. An
    overloaded IDE can get there as well: one that first stalls can go on to refuse
    connections or to stop accepting them in time, and that is the same IDE and no
    evidence that the project is closed. So the question is left open while the port
    is known to have an IDE behind it: when an earlier attempt of the same probe was
    inconclusive (``inconclusive_before``), and when the connection timed out instead
    of being refused on a port this router holds a session with (``ide_known_there``).
    The latter only holds where a port with nothing on it refuses the connection at
    once; on Windows such a port times out, so there a timeout says nothing. A port
    known to have an IDE behind it is also the one where an answer that is no MCP
    server's (:class:`NotAnMcpServerError`) leaves the question open: the IDE's MCP
    server may merely be starting or shutting down. The same holds after an earlier
    inconclusive attempt of the same probe (``inconclusive_before``), even if a 404
    cleared the session in between. From a port nothing is known about, that answer
    is some other service's, and the port does not route the project.
    """
    if isinstance(exc, NotAnMcpServerError):
        return (
            ProbeResult.INDETERMINATE
            if ide_known_there or inconclusive_before
            else ProbeResult.NOT_MATCHED
        )
    if isinstance(exc, IdeHTTPError):
        transient = exc.status_code >= 500 or exc.status_code in _TRANSIENT_HTTP_STATUSES
        return ProbeResult.INDETERMINATE if transient else ProbeResult.NOT_MATCHED
    if isinstance(exc, TimeoutError) and not isinstance(
        exc.__cause__, httpx.ConnectTimeout
    ):
        return ProbeResult.INDETERMINATE
    if isinstance(exc.__cause__, httpx.RemoteProtocolError):
        # The connection was made; the IDE cut it without answering.
        return ProbeResult.INDETERMINATE
    if inconclusive_before:
        return ProbeResult.INDETERMINATE
    if (
        ide_known_there
        and isinstance(exc.__cause__, httpx.ConnectTimeout)
        and sys.platform != "win32"
    ):
        return ProbeResult.INDETERMINATE
    return ProbeResult.NOT_MATCHED


def _probe_budget_label() -> str:
    if settings.probe_budget_seconds is None:
        return "the probe budget"
    return f"{settings.probe_budget_seconds:g}s"




