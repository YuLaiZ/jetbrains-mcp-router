"""Port auto-discovery: find the MCP ports each installed IDE listens on from its configuration."""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import urllib.parse
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .settings import _IDE_PORT_STEPS, settings

log = logging.getLogger("jetbrains-mcp-router")

_MCP_BASE_PORT = 64342  # BASE_MCP_PORT in the IDE's McpServerSettings
_MCP_PORT_STEP = 20  # PORT_STEP there
# "<IDE><version>", for example IntelliJIdea2026.3. A suffix such as "-backup" or a
# product the router has no port for means the directory is not one to go by.
_IDE_CONFIG_DIR = re.compile(r"^(?P<product>[A-Za-z]+)(?P<version>\d{4}\.\d+(?:\.\d+)*)$")
# Where every running IDE writes "<pid>-ide-instance.json", next to its configuration.
_DISCOVERY_DIR = "discovery"
_DISCOVERY_FILE_SUFFIX = "-ide-instance.json"
# The hosts that name this machine. A running IDE's file describes an IDE on this
# machine, so it is a source only when this is where the router asks for IDEs.
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _default_jetbrains_config_dir() -> Path:
    """The directory the IDEs keep their per-version configuration in on this platform."""
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(appdata) / "JetBrains"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "JetBrains"
    xdg = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(xdg) / "JetBrains"


def _ide_config_dirs(root: Path) -> dict[str, list[tuple[tuple[int, ...], Path]]]:
    """Group the IDE configuration directories under ``root``: IDE → [(version, path)].

    Only directories named after a known IDE followed by a version are returned, which
    leaves out unrelated entries such as Toolbox or Fleet, and suffixed old copies.
    Each IDE's list is sorted by version, newest last.
    """
    found: dict[str, list[tuple[tuple[int, ...], Path]]] = {}
    try:
        entries = sorted(root.iterdir())
    except OSError:
        return found
    for entry in entries:
        match = _IDE_CONFIG_DIR.match(entry.name)
        if not entry.is_dir() or match is None or match["product"] not in _IDE_PORT_STEPS:
            continue
        version = tuple(int(part) for part in match["version"].split("."))
        found.setdefault(match["product"], []).append((version, entry))
    for installed in found.values():
        installed.sort()
    return found


def _read_mcp_server_options(config_dir: Path) -> dict[str, str] | None:
    """The options of the ``McpServerSettings`` component in an IDE's ``mcpServer.xml``.

    ``None`` when there is no file or no such component: a file that only holds other
    components, such as the legacy plugin's settings, says nothing about this server.
    """
    try:
        root = ET.parse(config_dir / "options" / "mcpServer.xml").getroot()
    except (OSError, ET.ParseError):
        return None
    for component in root.iter("component"):
        if component.get("name") == "McpServerSettings":
            return {opt.get("name"): opt.get("value") for opt in component.iter("option")}
    return None


def _port_number(raw: str | None) -> int | None:
    if raw is not None and raw.isdigit() and 0 < int(raw) < 65536:
        return int(raw)
    return None


def _jetbrains_config_root() -> Path:
    """The directory the IDEs keep their configuration in: the configured, else the default."""
    return Path(settings.jetbrains_config_dir or _default_jetbrains_config_dir())


def _stream_url(port: int) -> str:
    """The MCP stream URL of the IDE on ``port`` at the configured host.

    An IPv6 host goes in brackets, as a URL needs it: ``http://[::1]:64342/stream``.
    """
    host = settings.host
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"http://{host}:{port}/stream"


def _url_port(url: str) -> int:
    """The port an IDE URL names, a number out of range included; 0 where it names none.

    Read from the netloc rather than through ``urlsplit().port``, which refuses a
    port above 65535: a range the user configured is still theirs to probe.
    """
    try:
        port_text = urllib.parse.urlsplit(url).netloc.rpartition(":")[2]
    except ValueError:
        return 0
    return int(port_text) if port_text.isdigit() else 0


def _host_is_loopback(host: str) -> bool:
    """Whether ``host`` names this machine."""
    return host.strip().lower().strip("[]") in _LOOPBACK_HOSTS


def _discovery_allowed() -> bool:
    """Whether the running IDEs' discovery files may add to the candidates.

    Only in the default auto-discovery mode. A port range given explicitly is kept as
    it is, and the files describe IDEs on this machine, whose ports say nothing about
    a remote ``host``.
    """
    return (
        settings.auto_discover_ports
        and not settings.port_range_explicit
        and _host_is_loopback(settings.host)
    )


def _pid_alive(pid: Any) -> bool:
    """Whether a process runs under ``pid``.

    POSIX: signal 0 asks a process nothing, it only has to exist. One the router may
    not signal is running all the same (PermissionError); one that is gone raises
    ProcessLookupError. Windows: OpenProcess and GetExitCodeProcess; a process the
    router may not open is running all the same (access denied), a pid nothing runs
    under is not (invalid parameter).
    """
    if type(pid) is not int or pid <= 0:
        return False
    if sys.platform == "win32":
        return _pid_alive_windows(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, OverflowError):
        # OverflowError: a pid no C int holds, more than kill takes for an argument.
        return False
    return True


def _pid_alive_windows(pid: int) -> bool:
    if pid > 0xFFFFFFFF:
        # More than a DWORD holds: Windows would cut it down to the pid of some other
        # process, which is not the one asked about.
        return False
    import ctypes
    from ctypes import wintypes

    process_query_limited_information = 0x1000
    still_active = 259
    error_access_denied = 5
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
    if not handle:
        return ctypes.get_last_error() == error_access_denied
    try:
        code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == still_active
    finally:
        kernel32.CloseHandle(handle)


def _mcp_server_url(raw: Any) -> str | None:
    """The MCP server URL a discovery file records, when the router may send to it.

    Only an ``http`` URL on this machine, with a port in range: the router sends
    project paths and tool arguments there, which must not go to whatever host a
    file names by accident. The URL is returned as written, so that the host and the
    loopback family it names are the ones asked.
    """
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    try:
        parts = urllib.parse.urlsplit(text)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme != "http" or parts.username is not None or parts.password is not None:
        return None
    if not _host_is_loopback(parts.hostname or "") or port is None or not 0 < port < 65536:
        return None
    return text


@dataclass(frozen=True)
class _IdeInstance:
    """A running IDE, as its file in ``discovery/`` describes it.

    ``url`` is the URL of its MCP server, as written there: it names the host and the
    loopback family the IDE listens on, which a port put next to the configured
    ``host`` need not. ``product`` is the IDE as the port table knows it, such as
    ``GoLand``, or ``None`` where the file does not say. ``open_projects`` are the
    projects the IDE had open when it wrote the file.
    """

    url: str
    product: str | None
    open_projects: tuple[str, ...]


def _product_of(data: dict[str, Any]) -> str | None:
    """The IDE a discovery file describes, by the name of its configuration directory.

    ``paths.config`` is that directory, named like ``GoLand2026.3``; its prefix is the
    product as the port table knows it. The product name the file also carries reads
    "IntelliJ IDEA" where the table says ``IntelliJIdea``, so it is not what to go by.
    """
    paths = data.get("paths")
    config = paths.get("config") if isinstance(paths, dict) else None
    if not isinstance(config, str):
        return None
    match = _IDE_CONFIG_DIR.match(Path(config).name)
    if match is None or match["product"] not in _IDE_PORT_STEPS:
        return None
    return match["product"]


def _read_discovery_instances() -> list[_IdeInstance]:
    """The running IDEs that offer an MCP server, from ``<config root>/discovery``, read afresh.

    Each file describes one IDE: its pid, its configuration directory, the projects
    it has open and, when its MCP server is on, the URL of that server. Nothing is
    kept between calls, so an IDE that starts or quits is found without the router
    restarting. A file is left out whole when it cannot be read, when no process runs
    under its pid (an IDE that quit leaves its file behind), when it names no MCP
    server URL the router may use (see :func:`_mcp_server_url`), or when it is
    damaged in any other way; the rest are not held up by it.
    """
    directory = _jetbrains_config_root() / _DISCOVERY_DIR
    try:
        files = sorted(directory.glob(f"*{_DISCOVERY_FILE_SUFFIX}"))
    except OSError:
        return []
    found: list[_IdeInstance] = []
    for file in files:
        try:
            data = json.loads(file.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            log.debug("Ignoring discovery file %s: %s", file, exc)
            continue
        if not isinstance(data, dict):
            log.debug("Ignoring discovery file %s: not a JSON object", file)
            continue
        pid = data.get("pid")
        if type(pid) is not int or not _pid_alive(pid):
            log.debug("Ignoring discovery file %s: no running IDE behind pid %r", file, pid)
            continue
        properties = data.get("properties")
        properties = properties if isinstance(properties, dict) else {}
        url = _mcp_server_url(properties.get("mcpServerUrl"))
        if url is None:
            log.debug("Ignoring discovery file %s: no usable mcpServerUrl", file)
            continue
        open_paths = properties.get("openProjectPaths")
        found.append(
            _IdeInstance(
                url=url,
                product=_product_of(data),
                open_projects=(
                    tuple(path for path in open_paths if isinstance(path, str))
                    if isinstance(open_paths, list)
                    else ()
                ),
            )
        )
    return found


def _mcp_server_switched_off(installed: list[tuple[tuple[int, ...], Path]]) -> bool:
    """Whether an IDE's MCP server is switched off explicitly in its newest version.

    Only ``enableMcpServer="false"`` counts. A missing file or component says nothing
    (some IDEs keep the server on without writing it down), and the older versions do
    not get a say, so the newest version's switch-off is not undone by them.
    """
    if not installed:
        return False
    newest = _read_mcp_server_options(installed[-1][1])
    return newest is not None and newest.get("enableMcpServer") == "false"


def _ide_ports(
    product: str,
    installed: list[tuple[tuple[int, ...], Path]],
    newest: dict[str, str] | None,
) -> set[int]:
    """The ports the built-in MCP server of IDE ``product`` may listen on.

    Its default port, and every port recorded in the settings of any of its versions:
    an IDE that finds its default port taken moves to another one and writes the new
    port there. ``newest`` are the options of the newest version, which the caller has
    read already to find out whether the server is switched off.
    """
    ports = {_MCP_BASE_PORT + _MCP_PORT_STEP * _IDE_PORT_STEPS[product]}
    for index, (_, config_dir) in enumerate(installed):
        options = newest if index == len(installed) - 1 else _read_mcp_server_options(config_dir)
        port = _port_number(options.get("mcpServerPort") if options else None)
        if port is not None:
            ports.add(port)
    return ports


def _ports_of_ide(product: str) -> list[int]:
    """The ports of one IDE from its configuration, read afresh."""
    installed = _ide_config_dirs(_jetbrains_config_root()).get(product, [])
    newest = _read_mcp_server_options(installed[-1][1]) if installed else None
    return sorted(_ide_ports(product, installed, newest))


def _urls_of_ide(product: str) -> list[str]:
    """The URLs of one IDE's MCP server, read afresh; for keeping up with it while it starts.

    The ports its configuration gives (see :func:`_ports_of_ide`) as URLs, and in
    auto-discovery mode the URL of its running instance from ``discovery/`` too: an
    IDE that has just started writes that file with the port it actually took.
    """
    installed = _ide_config_dirs(_jetbrains_config_root()).get(product, [])
    newest = _read_mcp_server_options(installed[-1][1]) if installed else None
    urls: dict[str, None] = {}
    for instance in _read_discovery_instances() if _discovery_allowed() else []:
        if instance.product == product:
            urls[instance.url] = None
    taken = {_url_port(url) for url in urls}
    for port in _ide_ports(product, installed, newest):
        if port not in taken:
            urls[_stream_url(port)] = None
    return sorted(urls, key=_url_port)


def _discover_ports() -> list[int]:
    """The ports the installed IDEs' MCP servers may listen on, in ascending order.

    What the IDEs' configuration says, which is one of the two sources the candidates
    come from (see :func:`_candidate_urls`); the running IDEs' files are the other.
    An IDE whose MCP server is switched off explicitly contributes nothing. Every
    other installed IDE contributes its default port and the ports recorded in its
    settings, see :func:`_ide_ports`.
    """
    dirs = _ide_config_dirs(_jetbrains_config_root())
    ports: set[int] = set()
    for product, installed in dirs.items():
        if _mcp_server_switched_off(installed):
            continue
        newest = _read_mcp_server_options(installed[-1][1])
        ports |= _ide_ports(product, installed, newest)
    return sorted(ports)


def _default_port_range() -> list[int]:
    return list(range(settings.port_start, settings.port_start + settings.port_count))


def _candidate_urls() -> list[str]:
    """The IDE URLs to probe, in ascending port order.

    With ``autoDiscoverPorts`` off, or a port range configured explicitly, the range
    is probed as it is: ``portStart`` and the ``portCount - 1`` ports after it, and
    nothing else. With auto-discovery on, the running IDEs come first: the URL of
    each one's MCP server as its file in ``discovery/`` records it, read afresh on
    every call, so that an IDE which has moved to another port is found without
    restarting the router. The installed IDEs' configuration adds the ports their
    servers may listen on (see :func:`_discover_ports`), a port a running IDE already
    named being left to its URL. A remote ``host`` gets the default range as it is:
    the files and the configuration describe IDEs on this machine, and say nothing
    about it. Where there is nothing to go by, no running IDE with a server and no IDE
    configuration that could be read, the default range is used after all, so that the
    router finds an IDE on a default port. An IDE whose configuration switches its MCP
    server off gets no port, and is not nothing to go by: the range is not scanned in
    its place.
    """
    if not _discovery_allowed():
        return [_stream_url(port) for port in _default_port_range()]
    instances = _read_discovery_instances()
    urls: dict[str, None] = {instance.url: None for instance in instances}
    taken = {_url_port(instance.url) for instance in instances}
    dirs = _ide_config_dirs(_jetbrains_config_root())
    for product, installed in dirs.items():
        if _mcp_server_switched_off(installed):
            continue
        newest = _read_mcp_server_options(installed[-1][1])
        for port in _ide_ports(product, installed, newest):
            if port not in taken:
                urls[_stream_url(port)] = None
                taken.add(port)
    if not instances and not dirs:
        return [_stream_url(port) for port in _default_port_range()]
    return sorted(urls, key=_url_port)


def _candidate_ports() -> list[int]:
    """The ports to probe, ascending: those of :func:`_candidate_urls`, each once."""
    return sorted({_url_port(url) for url in _candidate_urls()})


def _scanned_ports_description(urls: list[str] | None = None) -> str:
    """Say which endpoints were probed, or why none was, for "no IDE found" errors."""
    if urls is None:
        urls = _candidate_urls()
    if urls:
        listed = ", ".join(urls)
        return f"Scanned {len(urls)} endpoint(s): {listed}."
    return (
        f"No endpoint was scanned: every IDE under {_jetbrains_config_root()} has its "
        "MCP server switched off, and no running IDE offers one. Enable the server "
        "in an IDE, or open the project in another one."
    )
