"""Configuration: the settings dataclass, text parsers, and loading from environment variables and the config file."""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_TIMEOUT_UNSET = object()
_RUNTIME_DIR = Path.home() / ".jetbrains-mcp-router"


def _config_path() -> Path:
    """The config file to read: the one ``JBMCP_CONFIG`` names, else the one in the runtime directory.

    Read whenever the settings are loaded rather than once at import, so that the
    variable counts however it is set by then. Like every path setting it takes ``~``.
    """
    return Path(os.path.expanduser(os.environ.get("JBMCP_CONFIG") or _RUNTIME_DIR / "config.json"))


@dataclass
class Settings:
    """The router's settings, holding the built-in defaults until they are resolved."""

    port_start: int = 64342
    port_count: int = 10
    # Whether the port range was configured rather than defaulted; see _apply_settings().
    port_range_explicit: bool = False
    host: str = "127.0.0.1"
    cache_path: Path = _RUNTIME_DIR / "cache.json"
    default_project: str = ""
    connect_timeout_seconds: float = 1.5
    read_timeout_seconds: float | None = 60.0
    write_timeout_seconds: float = 10.0
    pool_timeout_seconds: float = 5.0
    timeout_grace_seconds: float = 5.0
    probe_timeout_seconds: float | None = 10.0
    probe_budget_seconds: float | None = 60.0
    # An empty log file means "no file logging"; the default sits next to the cache file.
    log_file: str = str(_RUNTIME_DIR / "router.log")
    debug: bool = False
    auto_discover_ports: bool = True
    jetbrains_config_dir: str = ""
    deny_tools: frozenset[str] = field(default_factory=frozenset)
    auto_open: bool = False
    open_commands: dict[str, tuple[str, ...]] = field(default_factory=dict)
    ide_for_project: dict[str, str] = field(default_factory=dict)
    open_timeout_seconds: float = 150.0
    open_settle_seconds: float | None = 5.0
    tools_cache_path: Path = _RUNTIME_DIR / "tools.json"


settings = Settings()


_OFF_KEYWORDS = {"0", "none", "null", "off", "disabled"}  # environment spellings of "off"


def _to_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer, got {value!r}")
    return value


def _to_positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer, got {value!r}")
    if value < 1:
        raise ValueError(f"{name} must be at least 1, got {value!r}")
    return value


def _to_positive_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number, got {value!r}")
    if value <= 0:
        raise ValueError(f"{name} must be greater than 0, got {value!r}")
    return float(value)


def _to_optional_float(value: Any, name: str) -> float | None:
    """Validate a number that can also be off: ``null`` in the file, ``none`` in the env."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number or null, got {value!r}")
    if value <= 0:
        return None
    return float(value)


def _to_timeout_grace(value: Any, name: str) -> float:
    return _to_optional_float(value, name) or 0.0


def _to_str(value: Any, name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string, got {value!r}")
    return value


def _expand_user(text: str) -> str:
    """A path with ``~`` expanded. An empty path stays empty: where a path can be
    given it usually means "off", as an empty ``logFile`` means no file logging."""
    return os.path.expanduser(text) if text else text


def _to_path(value: Any, name: str) -> Path:
    return Path(_expand_user(_to_str(value, name)))


def _to_user_path(value: Any, name: str) -> str:
    """A string setting that names a path, with ``~`` expanded; ``""`` stays ``""``."""
    return _expand_user(_to_str(value, name))


def _to_bool(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be true or false, got {value!r}")
    return value


def _to_tool_names(value: Any, name: str) -> frozenset[str]:
    """Validate a list of tool names, the form ``denyTools`` takes in the config file."""
    if not isinstance(value, list) or not all(
        isinstance(item, str) and item for item in value
    ):
        raise ValueError(f"{name} must be a list of non-empty tool names, got {value!r}")
    return frozenset(value)


def _to_open_commands(value: Any, name: str) -> dict[str, tuple[str, ...]]:
    """Validate ``openCommands``: the IDE to start → the arguments that start it."""
    if not isinstance(value, dict):
        raise ValueError(
            f"{name} must be an object mapping an IDE to a list of arguments, got {value!r}"
        )
    commands: dict[str, tuple[str, ...]] = {}
    for product, argv in value.items():
        if product not in _IDE_PORT_STEPS:
            raise ValueError(f"{name} names an unknown IDE {product!r}")
        if not isinstance(argv, list) or not argv or not all(
            isinstance(arg, str) for arg in argv
        ):
            raise ValueError(
                f"{name}[{product!r}] must be a non-empty list of argument strings, "
                f"got {argv!r}"
            )
        # An argument that is a path may be given with ~, like the project it opens.
        commands[product] = tuple(_expand_user(arg) for arg in argv)
    return commands


def _to_ide_for_project(value: Any, name: str) -> dict[str, str]:
    """Validate ``ideForProject``: the project → the IDE that should open it."""
    if not isinstance(value, dict):
        raise ValueError(
            f"{name} must be an object mapping a project path to an IDE, got {value!r}"
        )
    projects: dict[str, str] = {}
    for project, product in value.items():
        if not isinstance(project, str) or not project or product not in _IDE_PORT_STEPS:
            raise ValueError(
                f"{name}[{project!r}] must name a known IDE such as GoLand, got {product!r}"
            )
        projects[_expand_user(project)] = product
    return projects


def _int_from_text(raw: str, name: str) -> int:
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from exc


def _float_from_text(raw: str, name: str) -> float:
    try:
        return float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a number, got {raw!r}") from exc


def _optional_float_from_text(raw: str, name: str) -> float | None:
    if raw.lower() in _OFF_KEYWORDS:
        return None
    try:
        return float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a number or 'none', got {raw!r}") from exc


def _tool_names_from_text(raw: str, name: str) -> list[str]:
    """Read a comma-separated list of tool names from an environment variable."""
    return [item.strip() for item in raw.split(",") if item.strip()]


_TRUE_KEYWORDS = {"1", "true", "yes", "on"}
_FALSE_KEYWORDS = {"0", "false", "no", "off"}


def _bool_from_text(raw: str, name: str) -> bool:
    keyword = raw.strip().lower()
    if keyword in _TRUE_KEYWORDS:
        return True
    if keyword in _FALSE_KEYWORDS:
        return False
    raise ValueError(f"{name} must be true or false, got {raw!r}")


# How to read each validator's value from an environment variable. A validator that is
# not listed takes the text as it is.
_TEXT_PARSERS: dict[Callable[[Any, str], Any], Callable[[str, str], Any]] = {
    _to_int: _int_from_text,
    _to_positive_int: _int_from_text,
    _to_positive_float: _float_from_text,
    _to_optional_float: _optional_float_from_text,
    _to_timeout_grace: _optional_float_from_text,
    _to_bool: _bool_from_text,
    _to_tool_names: _tool_names_from_text,
}


def _setting(
    env: str | None,
    key: str,
    default: Any,
    convert: Callable[[Any, str], Any],
    file_settings: dict[str, Any],
    problems: list[str],
    *,
    empty_means_unset: bool = True,
    truthy_env: bool = False,
) -> Any:
    """Resolve one setting: environment variable, else config file, else ``default``.

    An invalid environment variable raises, as it always has. An invalid config file
    value is reported through ``problems`` and falls back to ``default``. An empty
    environment variable counts as unset unless ``empty_means_unset`` is off.

    ``truthy_env`` is for ``JBMCP_DEBUG`` alone: upstream has always turned it on by any
    non-empty value, ``0`` and ``false`` included, and that is kept. A switch added
    later must not use it, so that ``0`` and ``false`` can turn the switch off. A
    setting that is too structured for an environment variable takes ``env=None`` and
    comes from the file.
    """
    raw = os.environ.get(env) if env else None
    if raw is not None and (raw != "" or not empty_means_unset):
        if truthy_env:
            return True
        parse_text = _TEXT_PARSERS.get(convert)
        return convert(raw if parse_text is None else parse_text(raw, env), env)

    if key in file_settings:
        source = f"Config key {key!r}"
        try:
            return convert(file_settings[key], source)
        except ValueError as exc:
            problems.append(f"{exc}; using the default ({default!r})")
    # The default goes through the same converter, so a setting has one type whichever
    # of the three places it came from.
    return convert(default, f"default for {key}")


def _apply_settings(file_settings: dict[str, Any], problems: list[str]) -> set[str]:
    """Resolve every setting and store it in the fields of the settings object.

    Returns the config keys that were looked up, so that unknown ones can be reported.
    """

    looked_up: set[str] = set()
    rejected: set[str] = set()  # config keys whose file value was not usable

    def take(env, key, default, convert=_to_str, **flags):
        looked_up.add(key)
        before = len(problems)
        value = _setting(env, key, default, convert, file_settings, problems, **flags)
        if len(problems) > before:
            rejected.add(key)
        return value

    # Ports and host: here an empty environment variable is a value, as it always was.
    settings.port_start = take(
        "JBMCP_PORT_START", "portStart", 64342, _to_int, empty_means_unset=False
    )
    settings.port_count = take(
        "JBMCP_PORT_COUNT", "portCount", 10, _to_positive_int, empty_means_unset=False
    )
    # Whether the port range was configured rather than defaulted; an explicit range
    # means the user wants exactly those ports, so auto-discovery steps aside. A value
    # the file got wrong does not count: it was rejected, and the default is in force.
    settings.port_range_explicit = bool(
        os.environ.get("JBMCP_PORT_START")
        or os.environ.get("JBMCP_PORT_COUNT")
        or {"portStart", "portCount"} & (file_settings.keys() - rejected)
    )
    settings.host = take("JBMCP_HOST", "host", "127.0.0.1", empty_means_unset=False)
    settings.cache_path = take(
        "JBMCP_CACHE",
        "cachePath",
        str(_RUNTIME_DIR / "cache.json"),
        _to_path,
        empty_means_unset=False,
    )
    settings.default_project = take(
        "JBMCP_DEFAULT_PROJECT", "defaultProject", "", _to_user_path
    )

    # Timeouts in seconds; the optional ones may also be off (none in the env, null in
    # the file).
    settings.connect_timeout_seconds = take(
        "JBMCP_CONNECT_TIMEOUT", "connectTimeout", 1.5, _to_positive_float
    )
    settings.read_timeout_seconds = take(
        "JBMCP_READ_TIMEOUT", "readTimeout", 60.0, _to_optional_float
    )
    settings.write_timeout_seconds = take(
        "JBMCP_WRITE_TIMEOUT", "writeTimeout", 10.0, _to_positive_float
    )
    settings.pool_timeout_seconds = take(
        "JBMCP_POOL_TIMEOUT", "poolTimeout", 5.0, _to_positive_float
    )
    settings.timeout_grace_seconds = take(
        "JBMCP_TIMEOUT_GRACE", "timeoutGrace", 5.0, _to_timeout_grace
    )
    settings.probe_timeout_seconds = take(
        "JBMCP_PROBE_TIMEOUT", "probeTimeout", 10.0, _to_optional_float
    )
    settings.probe_budget_seconds = take(
        "JBMCP_PROBE_BUDGET", "probeBudget", 60.0, _to_optional_float
    )

    # Logging. An empty log file means "no file logging", so empty is a real value. The
    # default sits next to the cache file, which is why this comes after settings.cache_path.
    settings.log_file = take(
        "JBMCP_LOG_FILE",
        "logFile",
        str(settings.cache_path.parent / "router.log"),
        _to_user_path,
        empty_means_unset=False,
    )
    settings.debug = take("JBMCP_DEBUG", "debug", False, _to_bool, truthy_env=True)

    # Port auto-discovery, see _candidate_urls(). On by default: the running IDEs'
    # discovery files and the installed IDEs' configuration give the ports, and a
    # port range given explicitly is kept as it is. Unlike JBMCP_DEBUG it is a real
    # switch: 0, false, no and off turn it off, also where the file has it on.
    settings.auto_discover_ports = take(
        "JBMCP_AUTO_DISCOVER_PORTS", "autoDiscoverPorts", True, _to_bool
    )
    settings.jetbrains_config_dir = take(
        "JBMCP_JETBRAINS_CONFIG_DIR", "jetbrainsConfigDir", "", _to_user_path
    )

    # Tools kept from the client; nothing is kept back unless this is set.
    settings.deny_tools = take("JBMCP_DENY_TOOLS", "denyTools", [], _to_tool_names)

    # Opening a project that no IDE has open, see _open_if_possible(). Off by default,
    # and it stays off in effect until openCommands says how to start an IDE. Like
    # autoDiscoverPorts, and unlike JBMCP_DEBUG, 0, false, no and off turn it off.
    settings.auto_open = take("JBMCP_AUTO_OPEN", "autoOpen", False, _to_bool)
    settings.open_commands = take(None, "openCommands", {}, _to_open_commands)
    settings.ide_for_project = take(None, "ideForProject", {}, _to_ide_for_project)
    settings.open_timeout_seconds = take(
        "JBMCP_OPEN_TIMEOUT", "openTimeout", 150.0, _to_positive_float
    )
    settings.open_settle_seconds = take(
        "JBMCP_OPEN_SETTLE_SECONDS", "openSettleSeconds", 5.0, _to_optional_float
    )
    # The last tool list an IDE gave, for when no IDE is running at all.
    settings.tools_cache_path = take(
        "JBMCP_TOOLS_CACHE", "toolsCachePath", str(_RUNTIME_DIR / "tools.json"), _to_path
    )
    return looked_up


def _read_config_file(path: Path, problems: list[str]) -> dict[str, Any]:
    """Return the JSON object in the config file, or ``{}`` when there is no usable one."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError) as exc:
        problems.append(f"Config file {path} could not be read ({exc}); ignoring it")
        return {}

    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        problems.append(f"Config file {path} is not valid JSON ({exc}); ignoring it")
        return {}
    if not isinstance(data, dict):
        kind = type(data).__name__
        problems.append(
            f"Config file {path} must contain a JSON object, not {kind}; ignoring it"
        )
        return {}
    return data


def _load_settings(config_path: Path | None = None) -> list[str]:
    """Apply the config file underneath the environment variables.

    The file only fills in what the environment leaves unset, so having no file is the
    environment-only behaviour. Returns the problems found in the file, for the caller
    to report once logging is ready.
    """
    problems: list[str] = []
    file_settings = _read_config_file(
        _config_path() if config_path is None else config_path, problems
    )
    looked_up = _apply_settings(file_settings, problems)
    for key in sorted(set(file_settings) - looked_up):
        problems.append(f"Config key {key!r} is not recognised and was ignored")
    return problems


# Start of the configuration directory name of each IDE, and the multiple of the port
# step its built-in MCP server uses by default. Mirrors getPortOffset() there.
_IDE_PORT_STEPS = {
    "IntelliJIdea": 0,
    "CLion": 1,
    "DataGrip": 3,
    "GoLand": 4,
    "PhpStorm": 5,
    "PyCharm": 6,
    "Rider": 7,
    "RubyMine": 8,
    "RustRover": 9,
    "WebStorm": 10,
}
_apply_settings({}, [])

