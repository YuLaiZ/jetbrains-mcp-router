"""Recent projects: read the projects each IDE has open or had open from its configuration."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from .ports import _ide_config_dirs, _jetbrains_config_root
from .settings import settings


@dataclass(frozen=True)
class _RecentProject:
    """A project an IDE has opened before, as its ``recentProjects.xml`` lists it."""

    path: Path  # the project root, resolved
    product: str  # the IDE
    activated: int  # when the IDE last had the project in front, in ms; 0 if not recorded


def _expand_recent_project_path(key: str) -> Path | None:
    """The path a recent-project entry's ``key`` stands for, or ``None`` for an internal one.

    ``$USER_HOME$`` is the home directory. An entry that starts with any other macro is
    the IDE's own, such as its ``light-edit`` project, and is no project to open. Any
    other key is taken as it is: a project outside the home directory is recorded as a
    plain absolute path.
    """
    home_macro = "$USER_HOME$"
    if key.startswith(home_macro):
        # Either separator, so that a Windows key with backslashes stays one path.
        return Path.home() / key[len(home_macro):].lstrip("/\\")
    if key.startswith("$"):
        return None
    return Path(key)


def _activation_timestamp(meta: ET.Element) -> int:
    recorded = meta.find("./option[@name='activationTimestamp']")
    value = recorded.get("value", "") if recorded is not None else ""
    return int(value) if value.isdigit() else 0


def _recent_projects_in(config_dir: Path, product: str) -> Iterator[_RecentProject]:
    """The projects one IDE configuration version lists in its ``recentProjects.xml``.

    Hidden entries and projects that are no longer on disk are left out: an IDE cannot
    be asked to open either.
    """
    try:
        root = ET.parse(config_dir / "options" / "recentProjects.xml").getroot()
    except (OSError, ET.ParseError):
        return
    for entry in root.findall(
        "./component[@name='RecentProjectsManager']/option[@name='additionalInfo']"
        "/map/entry"
    ):
        meta = entry.find("./value/RecentProjectMetaInfo")
        if meta is None or meta.get("hidden") == "true":
            continue
        path = _expand_recent_project_path(entry.get("key", ""))
        if path is None:
            continue
        try:
            resolved = path.resolve()
            if not resolved.is_dir():
                continue
        except OSError:
            continue
        yield _RecentProject(resolved, product, _activation_timestamp(meta))


def _recent_projects() -> list[_RecentProject]:
    """Every project the installed IDEs have opened before, once per IDE and project.

    All configuration versions of all IDEs contribute, so a project that only an older
    version opened still counts. A project that several versions of one IDE list is
    kept once, with its newest activation timestamp.
    """
    known: dict[tuple[str, Path], _RecentProject] = {}
    for product, installed in _ide_config_dirs(_jetbrains_config_root()).items():
        for _, config_dir in installed:
            for recent in _recent_projects_in(config_dir, product):
                previous = known.get((product, recent.path))
                if previous is None or recent.activated > previous.activated:
                    known[(product, recent.path)] = recent
    return list(known.values())


def _recent_projects_for(project: Path) -> list[_RecentProject]:
    """The IDEs that opened the project ``project`` lies in, and the project's root.

    A path inside a project counts as that project. Of the recorded roots that contain
    the path, the deepest one is the project, and the IDEs that opened that root are
    returned, their entries all carrying it as ``path``. A path that lies in no
    recorded project gives an empty list.
    """
    deepest: Path | None = None
    matches: list[_RecentProject] = []
    for recent in _recent_projects():
        if not project.is_relative_to(recent.path):
            continue
        if deepest is None or len(recent.path.parts) > len(deepest.parts):
            deepest, matches = recent.path, [recent]
        elif recent.path == deepest:
            matches.append(recent)
    return matches


def _stream_url(port: int) -> str:
    return f"http://{settings.host}:{port}/stream"




