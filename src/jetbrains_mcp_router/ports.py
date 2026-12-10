"""Port auto-discovery: find the MCP ports each installed IDE listens on from its configuration."""

from __future__ import annotations

import os
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

from .settings import _IDE_PORT_STEPS, settings

_MCP_BASE_PORT = 64342  # BASE_MCP_PORT in the IDE's McpServerSettings
_MCP_PORT_STEP = 20  # PORT_STEP there
# "<IDE><version>", for example IntelliJIdea2026.3. A suffix such as "-backup" or a
# product the router has no port for means the directory is not one to go by.
_IDE_CONFIG_DIR = re.compile(r"^(?P<product>[A-Za-z]+)(?P<version>\d{4}\.\d+(?:\.\d+)*)$")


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
    """The ports of one IDE, read afresh; for keeping up with it while it starts."""
    installed = _ide_config_dirs(_jetbrains_config_root()).get(product, [])
    newest = _read_mcp_server_options(installed[-1][1]) if installed else None
    return sorted(_ide_ports(product, installed, newest))


def _discover_ports() -> list[int]:
    """The ports the installed IDEs' MCP servers may listen on, in ascending order.

    An IDE whose MCP server is switched off explicitly contributes nothing. Every other
    installed IDE contributes its default port and the ports recorded in its settings,
    see :func:`_ide_ports`.
    """
    dirs = _ide_config_dirs(_jetbrains_config_root())
    ports: set[int] = set()
    for product, installed in dirs.items():
        if _mcp_server_switched_off(installed):
            continue
        newest = _read_mcp_server_options(installed[-1][1])
        ports |= _ide_ports(product, installed, newest)
    return sorted(ports)


def _candidate_ports() -> list[int]:
    """The ports to probe, in ascending order.

    By default ``portStart`` and the ``portCount - 1`` ports after it. With
    ``autoDiscoverPorts`` switched on, the ports come from the installed IDEs'
    configuration instead, and are read afresh on every call, so that an IDE which has
    moved to another port is found without restarting the router. A port range that was
    configured explicitly is honoured as it is and switches auto-discovery off.
    """
    if settings.auto_discover_ports and not settings.port_range_explicit:
        return _discover_ports()
    return list(range(settings.port_start, settings.port_start + settings.port_count))


def _scanned_ports_description(ports: list[int] | None = None) -> str:
    """Say which ports were probed, for "no IDE found" errors."""
    if ports is None:
        ports = _candidate_ports()
    if ports:
        listed = ", ".join(str(port) for port in ports)
        return f"Scanned {len(ports)} port(s): {listed}."
    return (
        f"No port was scanned: port auto-discovery found no IDE under "
        f"{_jetbrains_config_root()}."
    )




