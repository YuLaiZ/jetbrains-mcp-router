"""Smoke test for the packaged router: start it through uvx and check its MCP handshake.

Two modes:

* default: run the wheel in ``dist/`` through ``uvx --from <wheel>``;
* ``--published``: run the release named in ``pyproject.toml`` as installed from PyPI by
  ``uvx``, retrying with a backoff while the index is still catching up with the upload.

Either way the router is started with its files pointed at a scratch directory, one
``initialize`` request is written to its stdin, and the reply is checked: its id, the
``serverInfo`` name and version from ``pyproject.toml``, and the ``tools`` capability.
Standard library only, so it runs with ``uv run --no-project``.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import Callable, Sequence
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PYPROJECT = REPO_ROOT / "pyproject.toml"
DIST_DIR = REPO_ROOT / "dist"
PYPI_SIMPLE_INDEX = "https://pypi.org/simple"

# Seconds to wait before each attempt in --published mode. The first attempt is
# immediate; a fresh upload can take a minute or more to show up on the index.
PUBLISH_RETRY_DELAYS: tuple[int, ...] = (0, 10, 20, 30, 60)

# What the smoke test asks for; the router answers with the protocol version it supports.
PROTOCOL_VERSION = "2025-06-18"
REQUEST_ID = 1
DEFAULT_TIMEOUT_SECONDS = 180.0


class SmokeError(RuntimeError):
    """A failed smoke test; ``stderr`` holds what the started process wrote there."""

    def __init__(self, message: str, stderr: str = "") -> None:
        super().__init__(message)
        self.stderr = stderr


def read_project(path: Path) -> tuple[str, str]:
    """The project name and version from a ``pyproject.toml``."""
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise SmokeError(f"could not read {path}: {exc}") from exc
    project = data.get("project")
    name = project.get("name") if isinstance(project, dict) else None
    version = project.get("version") if isinstance(project, dict) else None
    if not isinstance(name, str) or not name or not isinstance(version, str) or not version:
        raise SmokeError(f"project.name or project.version is missing in {path}")
    return name, version


def find_wheel(explicit: Path | None = None) -> Path:
    """The wheel to test: ``explicit``, else the one wheel in ``dist/``.

    Several wheels are refused rather than guessed at: the point of the test is to
    check what was just built, and a stale wheel from an earlier build would pass it
    just as well as the new one if their versions match.
    """
    if explicit is not None:
        wheel = explicit.resolve()
        if not wheel.is_file():
            raise SmokeError(f"no wheel at {wheel}")
        return wheel
    wheels = sorted(DIST_DIR.glob("*.whl"))
    if not wheels:
        raise SmokeError(f"no wheel in {DIST_DIR}; run `uv build` first")
    if len(wheels) > 1:
        listed = ", ".join(str(wheel) for wheel in wheels)
        raise SmokeError(f"more than one wheel in {DIST_DIR} ({listed}); pass --wheel PATH")
    return wheels[0]


def wheel_command(wheel: Path, project_name: str, python: str = sys.executable) -> list[str]:
    """``uvx`` running the router from the wheel, in an environment built on ``python``."""
    return ["uvx", "--python", python, "--from", str(wheel), project_name]


def published_command(
    project_name: str, project_version: str, python: str = sys.executable
) -> list[str]:
    """``uvx`` running the given release as PyPI has it, with the index read afresh."""
    return [
        "uvx",
        "--python",
        python,
        "--refresh-package",
        project_name,
        "--default-index",
        PYPI_SIMPLE_INDEX,
        f"{project_name}=={project_version}",
    ]


def initialize_request() -> dict:
    """The one JSON-RPC request the smoke test sends."""
    return {
        "jsonrpc": "2.0",
        "id": REQUEST_ID,
        "method": "initialize",
        "params": {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "jetbrains-mcp-router-smoke-test", "version": "0"},
        },
    }


def check_response(
    request: dict, response: dict, *, project_name: str, project_version: str
) -> dict:
    """Check the ``initialize`` reply against the request and ``pyproject.toml``; return ``result``."""
    if response.get("id") != request["id"]:
        raise SmokeError(
            f"reply id {response.get('id')!r} does not match the request id {request['id']!r}"
        )
    if "error" in response:
        raise SmokeError(f"initialize returned an error: {response['error']}")
    result = response.get("result")
    if not isinstance(result, dict):
        raise SmokeError(f"the initialize reply has no result object: {response!r}")
    server_info = result.get("serverInfo")
    if not isinstance(server_info, dict):
        raise SmokeError(f"the initialize reply has no serverInfo: {result!r}")
    if server_info.get("name") != project_name:
        raise SmokeError(
            f"serverInfo.name is {server_info.get('name')!r}, expected {project_name!r}"
        )
    if server_info.get("version") != project_version:
        raise SmokeError(
            f"serverInfo.version is {server_info.get('version')!r}, expected {project_version!r}"
        )
    capabilities = result.get("capabilities")
    if not isinstance(capabilities, dict) or not isinstance(capabilities.get("tools"), dict):
        raise SmokeError(f"the capabilities have no tools entry: {capabilities!r}")
    return result


def isolated_environment(scratch: Path) -> dict[str, str]:
    """The current environment with the router's runtime files moved into ``scratch``.

    Every ``JBMCP_`` variable of the host goes first, so that a debug switch or a port
    range set for the user's own runs does not leak into the test. The config file is
    pointed at a path that does not exist, which is the environment-only behaviour.
    The cache, the tools cache and the log file default to the user's runtime directory,
    which a smoke test must neither read nor write. Port auto-discovery reads the IDE
    configuration of the machine; off, so that the test does not depend on what is
    installed there. None of it matters to the handshake, which is answered before any
    of these files is opened.
    """
    env = {key: value for key, value in os.environ.items() if not key.startswith("JBMCP_")}
    env["JBMCP_CONFIG"] = str(scratch / "config.json")  # no file there: the defaults
    env["JBMCP_CACHE"] = str(scratch / "cache.json")
    env["JBMCP_TOOLS_CACHE"] = str(scratch / "tools.json")
    env["JBMCP_LOG_FILE"] = ""  # empty: no log file
    env["JBMCP_AUTO_DISCOVER_PORTS"] = "0"
    return env


def _kill_whole(process: subprocess.Popen[bytes]) -> None:
    """Kill ``process`` together with whatever it started, and reap it; never raises.

    uvx is a parent to the router, so killing the parent alone can leave the child
    holding the pipes. Under POSIX the process leads a session of its own (see
    run_once), and the whole group goes; on Windows taskkill takes the tree.
    """
    try:
        if os.name == "posix":
            os.killpg(process.pid, signal.SIGKILL)
        else:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                capture_output=True,
                timeout=10,
                check=False,
            )
    except (OSError, subprocess.SubprocessError):
        pass  # gone already, or no way to take the tree: the process itself is next
    if process.poll() is None:
        try:
            process.kill()
        except OSError:
            pass
    try:
        process.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        pass  # it is a timeout in any case, and that is what gets reported


def index_lagging(stderr: str, project_name: str, project_version: str) -> bool:
    """Whether ``uvx`` failed because the index does not list this release yet.

    The message uv prints for a version it cannot find, for either the ``name==version``
    or the ``name@version`` spelling of the request.
    """
    return f"no version of {project_name}=={project_version}" in stderr


def _stderr_tail(path: Path, limit: int = 2000) -> str:
    """The end of the stderr file, for the report."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return text[-limit:].strip()


def _reply_in(stdout: bytes, request_id: int, stderr: str) -> dict:
    """The JSON-RPC message with ``request_id`` in what the process wrote to stdout."""
    text = stdout.decode("utf-8", errors="replace")
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(message, dict) and message.get("id") == request_id:
            return message
    raise SmokeError(
        f"no JSON-RPC reply with id {request_id} on stdout, which held: {text[:500]!r}", stderr
    )


def run_once(command: Sequence[str], request: dict, *, scratch: Path, timeout: float) -> dict:
    """Run ``command`` in ``scratch``, send it ``request``, and return its reply.

    stderr goes to a file in ``scratch``, so a process that talks a lot before answering
    cannot block on a full pipe. The reply is read after the process has ended: the
    request ends with a newline, the stdin is closed, and a stdio server exits once it
    sees that. A process still running after ``timeout`` seconds is killed, together
    with its children, and reported.
    """
    print(f"smoke test: running {shlex.join(command)}", flush=True)
    stderr_path = scratch / "stderr.log"
    with open(stderr_path, "wb") as stderr_file:
        process = subprocess.Popen(
            command,
            cwd=scratch,
            env=isolated_environment(scratch),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=stderr_file,
            start_new_session=os.name == "posix",  # a process group of its own, to kill whole
        )
        timed_out = False
        try:
            stdout, _ = process.communicate(
                (json.dumps(request) + "\n").encode("utf-8"), timeout=timeout
            )
        except subprocess.TimeoutExpired:
            _kill_whole(process)
            timed_out = True
    stderr = _stderr_tail(stderr_path)
    if timed_out:
        raise SmokeError(
            f"the server did not exit within {timeout:g}s after its stdin was closed; killed",
            stderr,
        )
    if process.returncode != 0:
        raise SmokeError(
            f"the server exited with code {process.returncode} before it could be judged", stderr
        )
    return _reply_in(stdout, request["id"], stderr)


def run_published(
    command: Sequence[str],
    request: dict,
    *,
    project_name: str,
    project_version: str,
    scratch: Path,
    timeout: float,
    delays: Sequence[int] = PUBLISH_RETRY_DELAYS,
    sleep: Callable[[float], object] = time.sleep,
) -> dict:
    """Like ``run_once`` for a fresh release, retried while PyPI's index lags behind the upload.

    Only that failure is retried: once the release can be installed, a handshake that
    fails is a real failure, and waiting does not change it.
    """
    for attempt, delay in enumerate(delays, start=1):
        if delay:
            print(
                f"smoke test: the index does not list {project_name}=={project_version} yet; "
                f"retrying in {delay}s (attempt {attempt} of {len(delays)})",
                flush=True,
            )
            sleep(delay)
        try:
            return run_once(command, request, scratch=scratch, timeout=timeout)
        except SmokeError as exc:
            last = attempt == len(delays)
            if last or not index_lagging(exc.stderr, project_name, project_version):
                raise
    raise AssertionError("unreachable: the loop returns or raises")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Start the packaged router through uvx and check its MCP handshake."
    )
    parser.add_argument(
        "--published",
        action="store_true",
        help="test the release on PyPI instead of the wheel in dist/",
    )
    parser.add_argument(
        "--wheel", type=Path, help="the wheel to test (default: the one wheel in dist/)"
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_SECONDS,
        help="seconds to wait for the server to answer and exit (default: %(default)s)",
    )
    args = parser.parse_args(argv)

    try:
        project_name, project_version = read_project(PYPROJECT)
        # A directory Windows still holds a handle on must not hide the SmokeError that
        # was raised inside it: the cleanup is the platform's to fail at.
        with tempfile.TemporaryDirectory(
            prefix="jetbrains-mcp-router-smoke-", ignore_cleanup_errors=True
        ) as scratch_name:
            scratch = Path(scratch_name)
            request = initialize_request()
            if args.published:
                response = run_published(
                    published_command(project_name, project_version),
                    request,
                    project_name=project_name,
                    project_version=project_version,
                    scratch=scratch,
                    timeout=args.timeout,
                )
            else:
                command = wheel_command(find_wheel(args.wheel), project_name)
                response = run_once(command, request, scratch=scratch, timeout=args.timeout)
            result = check_response(
                request,
                response,
                project_name=project_name,
                project_version=project_version,
            )
    except SmokeError as exc:
        print(f"smoke test: FAILED: {exc}", file=sys.stderr)
        if exc.stderr:
            print(f"--- stderr ---\n{exc.stderr}", file=sys.stderr)
        return 1

    server = result["serverInfo"]
    print(
        "smoke test: OK: "
        f"{server['name']} {server['version']} answered initialize "
        f"(protocol {result.get('protocolVersion')}, tools capability present)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
