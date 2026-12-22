"""Tests for scripts/smoke_test.py: the handshake checks, the commands it runs, and the retries.

The script is loaded by path because scripts/ is not a package. The tests of run_once()
start a small fake server under the current interpreter instead of uvx, so they need
neither a wheel nor network access.
"""

from __future__ import annotations

import importlib.util
import re
import sys
import time
from pathlib import Path

import pytest

SMOKE_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "smoke_test.py"
PYPROJECT = SMOKE_SCRIPT.parent.parent / "pyproject.toml"

NAME = "jetbrains-mcp-router"
VERSION = "0.5.1"
REQUEST = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}

# A stand-in for the router: it answers the one request it reads with a reply that passes
# check_response(), and reports the environment it was started with under result["env"].
FAKE_SERVER = r"""import json, os, sys
request = json.loads(sys.stdin.readline())
result = {
    "serverInfo": {"name": "fake-router", "version": "1.2.3"},
    "capabilities": {"tools": {"listChanged": True}},
    "env": {k: v for k, v in os.environ.items() if k.startswith("JBMCP_")},
    "cwd": os.getcwd(),
}
sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}) + "\n")
sys.stdout.flush()
"""

# What uvx prints when the index does not list the requested version yet.
INDEX_LAGGING_STDERR = (
    "error: No solution found when resolving tool dependencies\n"
    "  cause: Because there is no version of jetbrains-mcp-router==0.5.1 and you require "
    "jetbrains-mcp-router==0.5.1, we can conclude that your requirements are unsatisfiable.\n"
)


@pytest.fixture(scope="module")
def smoke():
    spec = importlib.util.spec_from_file_location("smoke_test", SMOKE_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _valid_reply(request, *, name=NAME, version=VERSION, tools=True):
    """A reply that passes check_response(); ``tools`` is the tools capability, False for none."""
    if tools is True:
        capabilities = {"tools": {"listChanged": True}}
    elif tools is False:
        capabilities = {}
    else:
        capabilities = {"tools": tools}
    return {
        "jsonrpc": "2.0",
        "id": request["id"],
        "result": {
            "protocolVersion": "2025-06-18",
            "capabilities": capabilities,
            "serverInfo": {"name": name, "version": version},
        },
    }


def _fake_server(tmp_path, body):
    """A command running ``body`` as a script under the current interpreter."""
    script = tmp_path / "fake_server.py"
    script.write_text(body, encoding="utf-8")
    return [sys.executable, str(script)]


def _pyproject(tmp_path, monkeypatch, smoke, *, name=NAME, version=VERSION):
    """A pyproject.toml naming a project at ``version``, which the script reads from now on."""
    path = tmp_path / "pyproject.toml"
    path.write_text(f'[project]\nname = "{name}"\nversion = "{version}"\n', encoding="utf-8")
    monkeypatch.setattr(smoke, "PYPROJECT", path)
    return path


def test_read_project_reads_name_and_version(smoke):
    name, version = smoke.read_project(PYPROJECT)
    assert name == NAME
    # A release candidate such as 0.6.0rc1 is a version the repository may carry.
    assert re.fullmatch(r"\d+\.\d+\.\d+(?:(?:a|b|rc)\d+)?", version), version


def test_read_project_rejects_a_pyproject_without_a_version(smoke, tmp_path):
    path = tmp_path / "pyproject.toml"
    path.write_text('[project]\nname = "x"\n', encoding="utf-8")
    with pytest.raises(smoke.SmokeError, match="project.version"):
        smoke.read_project(path)


def test_check_response_accepts_the_handshake(smoke):
    reply = _valid_reply(REQUEST)
    result = smoke.check_response(REQUEST, reply, project_name=NAME, project_version=VERSION)
    assert result is reply["result"]


@pytest.mark.parametrize(
    ("reply", "message"),
    [
        (_valid_reply(REQUEST) | {"id": 2}, "does not match the request id"),
        (_valid_reply(REQUEST) | {"error": {"code": -32603, "message": "boom"}}, "returned an error"),
        (_valid_reply(REQUEST) | {"result": None}, "no result object"),
        ({"id": 1, "result": {"capabilities": {"tools": {}}}}, "no serverInfo"),
        (_valid_reply(REQUEST, name="other-router"), "serverInfo.name is 'other-router'"),
        (_valid_reply(REQUEST, version="0.0.0"), "serverInfo.version is '0.0.0'"),
        (_valid_reply(REQUEST, tools=False), "no tools entry"),
        (_valid_reply(REQUEST, tools=[]), "no tools entry"),
        (_valid_reply(REQUEST, tools="sure"), "no tools entry"),
        (
            {
                "id": 1,
                "result": {
                    "serverInfo": {"name": NAME, "version": VERSION},
                    "capabilities": None,
                },
            },
            "no tools entry",
        ),
    ],
)
def test_check_response_rejects_a_broken_handshake(smoke, reply, message):
    with pytest.raises(smoke.SmokeError, match=message):
        smoke.check_response(REQUEST, reply, project_name=NAME, project_version=VERSION)


def test_wheel_command_runs_the_wheel_through_uvx(smoke):
    wheel = Path("/w/router-1.0-py3-none-any.whl")
    command = smoke.wheel_command(wheel, NAME, python="/py/bin/python")
    assert command == ["uvx", "--python", "/py/bin/python", "--from", str(wheel), NAME]


def test_published_command_pins_the_version_and_reads_pypi_afresh(smoke):
    command = smoke.published_command(NAME, VERSION, python="/py/bin/python")
    assert command == [
        "uvx",
        "--python",
        "/py/bin/python",
        "--refresh-package",
        NAME,
        "--default-index",
        "https://pypi.org/simple",
        "jetbrains-mcp-router==0.5.1",
    ]


def test_index_lagging_matches_only_the_missing_version_message(smoke):
    assert smoke.index_lagging(INDEX_LAGGING_STDERR, NAME, VERSION)
    assert not smoke.index_lagging(INDEX_LAGGING_STDERR, NAME, "0.5.2")
    assert not smoke.index_lagging("ImportError: cannot import name 'x'", NAME, VERSION)


def test_find_wheel_takes_the_one_wheel_in_dist(smoke, tmp_path, monkeypatch):
    dist = tmp_path / "dist"
    dist.mkdir()
    wheel = dist / "router-1.0-py3-none-any.whl"
    wheel.write_bytes(b"")
    monkeypatch.setattr(smoke, "DIST_DIR", dist)
    assert smoke.find_wheel() == wheel
    assert smoke.find_wheel(wheel) == wheel


def test_find_wheel_refuses_no_wheel_or_a_choice(smoke, tmp_path, monkeypatch):
    dist = tmp_path / "dist"
    monkeypatch.setattr(smoke, "DIST_DIR", dist)
    with pytest.raises(smoke.SmokeError, match="no wheel in"):
        smoke.find_wheel()
    with pytest.raises(smoke.SmokeError, match="no wheel at"):
        smoke.find_wheel(dist / "missing.whl")
    dist.mkdir()
    for name in ("a-1.0-py3-none-any.whl", "b-1.0-py3-none-any.whl"):
        (dist / name).write_bytes(b"")
    with pytest.raises(smoke.SmokeError, match="more than one wheel.*--wheel"):
        smoke.find_wheel()


def test_isolated_environment_leaves_the_host_settings_behind(smoke, tmp_path, monkeypatch):
    monkeypatch.setenv("JBMCP_DEBUG", "1")
    monkeypatch.setenv("JBMCP_HOST", "10.0.0.5")
    monkeypatch.setenv("UNRELATED_SETTING", "kept")
    env = smoke.isolated_environment(tmp_path)
    assert "JBMCP_DEBUG" not in env and "JBMCP_HOST" not in env, sorted(env)
    assert env["UNRELATED_SETTING"] == "kept"
    assert env["JBMCP_CONFIG"] == str(tmp_path / "config.json")
    assert not (tmp_path / "config.json").exists(), "no config file is written for it"


def test_run_once_sends_the_request_and_reads_the_reply_in_isolation(
    smoke, tmp_path, monkeypatch
):
    # Settings the host has for its own runs: none of them is to reach the test server.
    monkeypatch.setenv("JBMCP_DEBUG", "1")
    monkeypatch.setenv("JBMCP_PORT_COUNT", "3")
    response = smoke.run_once(
        _fake_server(tmp_path, FAKE_SERVER), REQUEST, scratch=tmp_path, timeout=60
    )
    result = smoke.check_response(
        REQUEST, response, project_name="fake-router", project_version="1.2.3"
    )
    env = result["env"]
    assert set(env) == {
        "JBMCP_CONFIG",
        "JBMCP_CACHE",
        "JBMCP_TOOLS_CACHE",
        "JBMCP_LOG_FILE",
        "JBMCP_AUTO_DISCOVER_PORTS",
    }, sorted(env)
    assert env["JBMCP_CONFIG"] == str(tmp_path / "config.json")
    assert env["JBMCP_CACHE"] == str(tmp_path / "cache.json")
    assert env["JBMCP_TOOLS_CACHE"] == str(tmp_path / "tools.json")
    assert env["JBMCP_LOG_FILE"] == ""
    assert env["JBMCP_AUTO_DISCOVER_PORTS"] == "0"
    assert Path(result["cwd"]).resolve() == tmp_path.resolve()
    # The handshake is answered before any of those files is opened.
    assert not (tmp_path / "config.json").exists()
    assert not (tmp_path / "cache.json").exists()
    assert not (tmp_path / "tools.json").exists()


def test_run_once_reports_a_server_that_fails_to_start(smoke, tmp_path):
    body = "import sys\nprint('the router could not start', file=sys.stderr)\nsys.exit(3)\n"
    with pytest.raises(smoke.SmokeError, match="exited with code 3") as info:
        smoke.run_once(_fake_server(tmp_path, body), REQUEST, scratch=tmp_path, timeout=60)
    assert "the router could not start" in info.value.stderr


def test_run_once_reports_stdout_that_is_not_a_reply(smoke, tmp_path):
    body = "import sys\nsys.stdin.readline()\nprint('hello there')\n"
    with pytest.raises(smoke.SmokeError, match="no JSON-RPC reply.*hello there"):
        smoke.run_once(_fake_server(tmp_path, body), REQUEST, scratch=tmp_path, timeout=60)


def test_run_once_kills_a_server_that_does_not_exit(smoke, tmp_path):
    command = _fake_server(tmp_path, FAKE_SERVER + "import time\ntime.sleep(60)\n")
    started = time.monotonic()
    with pytest.raises(smoke.SmokeError, match="did not exit within 2s"):
        smoke.run_once(command, REQUEST, scratch=tmp_path, timeout=2)
    assert time.monotonic() - started < 30


def test_run_published_retries_while_the_index_lags(smoke, tmp_path, monkeypatch):
    reply = _valid_reply(REQUEST)
    lagging = smoke.SmokeError("exited with code 2", INDEX_LAGGING_STDERR)
    outcomes = iter([lagging, lagging, reply])
    commands = []
    sleeps = []

    def fake_run_once(command, request, *, scratch, timeout):
        commands.append(command)
        outcome = next(outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(smoke, "run_once", fake_run_once)
    command = smoke.published_command(NAME, VERSION, python="/py/bin/python")
    response = smoke.run_published(
        command,
        REQUEST,
        project_name=NAME,
        project_version=VERSION,
        scratch=tmp_path,
        timeout=1,
        delays=(0, 10, 20, 30),
        sleep=sleeps.append,
    )
    assert response == reply
    assert commands == [command] * 3
    assert sleeps == [10, 20]


def test_run_published_gives_up_after_the_last_delay(smoke, tmp_path, monkeypatch):
    attempts = []

    def always_lagging(command, request, *, scratch, timeout):
        attempts.append(command)
        raise smoke.SmokeError("exited with code 2", INDEX_LAGGING_STDERR)

    monkeypatch.setattr(smoke, "run_once", always_lagging)
    sleeps = []
    with pytest.raises(smoke.SmokeError, match="exited with code 2"):
        smoke.run_published(
            ["uvx", NAME],
            REQUEST,
            project_name=NAME,
            project_version=VERSION,
            scratch=tmp_path,
            timeout=1,
            delays=(0, 5),
            sleep=sleeps.append,
        )
    assert len(attempts) == 2
    assert sleeps == [5]


def test_run_published_does_not_retry_another_failure(smoke, tmp_path, monkeypatch):
    attempts = []

    def crashes_after_install(command, request, *, scratch, timeout):
        attempts.append(command)
        raise smoke.SmokeError("exited with code 1", "ImportError: cannot import name 'x'")

    monkeypatch.setattr(smoke, "run_once", crashes_after_install)
    with pytest.raises(smoke.SmokeError, match="exited with code 1"):
        smoke.run_published(
            ["uvx", NAME],
            REQUEST,
            project_name=NAME,
            project_version=VERSION,
            scratch=tmp_path,
            timeout=1,
            delays=(0, 5),
            sleep=lambda seconds: pytest.fail("must not wait: the index is not the problem"),
        )
    assert len(attempts) == 1


def test_main_passes_when_the_wheel_answers(smoke, tmp_path, monkeypatch, capsys):
    _pyproject(tmp_path, monkeypatch, smoke)  # the version is this file's, not the repository's
    dist = tmp_path / "dist"
    dist.mkdir()
    wheel = dist / "router-1.0-py3-none-any.whl"
    wheel.write_bytes(b"")
    monkeypatch.setattr(smoke, "DIST_DIR", dist)
    commands = []

    def fake_run_once(command, request, *, scratch, timeout):
        commands.append(command)
        return _valid_reply(request)

    monkeypatch.setattr(smoke, "run_once", fake_run_once)
    assert smoke.main([]) == 0
    assert commands == [["uvx", "--python", sys.executable, "--from", str(wheel), NAME]]
    assert f"OK: {NAME} {VERSION} answered initialize" in capsys.readouterr().out


def test_main_fails_when_the_wheel_reports_another_version(smoke, tmp_path, monkeypatch, capsys):
    _pyproject(tmp_path, monkeypatch, smoke)
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "router-1.0-py3-none-any.whl").write_bytes(b"")
    monkeypatch.setattr(smoke, "DIST_DIR", dist)
    monkeypatch.setattr(
        smoke, "run_once", lambda *a, **k: _valid_reply(REQUEST, version="0.0.0")
    )
    assert smoke.main([]) == 1
    assert "serverInfo.version is '0.0.0'" in capsys.readouterr().err


def test_main_passes_when_the_published_release_answers(smoke, tmp_path, monkeypatch, capsys):
    _pyproject(tmp_path, monkeypatch, smoke)
    commands = []

    def fake_run_once(command, request, *, scratch, timeout):
        commands.append(command)
        return _valid_reply(request)

    monkeypatch.setattr(smoke, "run_once", fake_run_once)
    assert smoke.main(["--published"]) == 0
    assert commands == [smoke.published_command(NAME, VERSION)]
    assert f"OK: {NAME} {VERSION} answered initialize" in capsys.readouterr().out


def test_main_fails_cleanly_without_a_wheel(smoke, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(smoke, "DIST_DIR", tmp_path / "dist")
    assert smoke.main([]) == 1
    assert "FAILED: no wheel in" in capsys.readouterr().err
