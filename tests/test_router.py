"""Unit tests for jetbrains-mcp-servers-router router.py internal logic."""

import asyncio
import json
import logging
import os
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from xml.sax.saxutils import quoteattr

import httpx
import pytest
from mcp import types
from mcp.client.session import ClientSession
from mcp.shared.memory import create_client_server_memory_streams

# Tests that run on the default settings write whatever files those name. Point the
# files at a scratch directory, removed when the run ends: a fake route or tool list
# left in the real runtime directory would be served to a real router session. These
# only fill in variables that are unset, so setting them yourself still chooses the
# files. The router reads the variables as it is imported, which is why this is first.
# Port auto-discovery is on by default and reads the IDE configuration of the machine
# the tests run on; the tests that go by a port range expect it off, and those that
# go by discovery set it on for a directory of their own (settings_with_discovery).
_scratch = tempfile.TemporaryDirectory(prefix="jetbrains-mcp-router-tests-")
os.environ.setdefault("JBMCP_CACHE", str(Path(_scratch.name) / "cache.json"))
os.environ.setdefault("JBMCP_TOOLS_CACHE", str(Path(_scratch.name) / "tools.json"))
os.environ.setdefault("JBMCP_LOG_FILE", str(Path(_scratch.name) / "router.log"))
os.environ.setdefault("JBMCP_AUTO_DISCOVER_PORTS", "0")
import jetbrains_mcp_router
from jetbrains_mcp_router import (
    autoopen,
    cache,
    cli,
    discover,
    ports,
    probe,
    recent_projects,
    server,
    transport,
)
from jetbrains_mcp_router.settings import settings


def _fake_path(name: str) -> str:
    """Return a platform-appropriate fake project path for test fixtures."""
    if sys.platform == "win32":
        return rf"C:\path\to\{name}"
    return f"/path/to/{name}"

P = "\u2705"
F = "\u274c"

MATCH_OK = {"isError": False, "structuredContent": {"roots": [{"pathRelativeToProject": ""}]}}

def make_json_resp(result, status=200, session_id="", url="http://test"):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "result": result}).encode()
    hdrs = {"content-type": "application/json"}
    if session_id:
        hdrs["mcp-session-id"] = session_id
    r = httpx.Response(status, content=body, headers=hdrs)
    r.request = httpx.Request("POST", url)
    return r

def make_404(url="http://test"):
    body = json.dumps({"error": {"code": -32000, "message": "Session expired"}}).encode()
    r = httpx.Response(404, content=body, headers={"content-type": "application/json"})
    r.request = httpx.Request("POST", url)
    return r

def make_notif_resp(url="http://test"):
    r = httpx.Response(202, content=b"")
    r.request = httpx.Request("POST", url)
    return r


def make_tool_resp(text="ok", url="http://test"):
    return make_json_resp({"content": [{"type": "text", "text": text}]}, url=url)


def reset():
    cache._route_cache.clear()
    transport._session_ids.clear()
    transport._protocol_versions.clear()
    transport._timeout_is_ms.clear()
    transport._req_id = 0
    server._listed_tools = frozenset()
    server._listed_output_schemas = {}
    server._output_schema_conflicts.clear()
    server._stand_in_listed = False
    autoopen._opening.clear()
    autoopen._inflight_routes.clear()
    autoopen._last_open_id.clear()
    server._announcing.clear()
    server._announced_open_id.clear()
    server._pending_open_id.clear()

def make_mock(seq):
    """seq: list of httpx.Response or Exception instances, returned/raised in order."""
    box = [0]
    async def _side(*a, **kw):
        i = box[0]
        box[0] += 1
        item = seq[i]
        if isinstance(item, BaseException):
            raise item
        return item
    m = AsyncMock()
    m.post.side_effect = _side
    return m, box

def req(port=9999):
    return httpx.Request("POST", f"http://127.0.0.1:{port}/stream")


def assert_read_timeout(timeout, expected):
    actual = timeout.as_dict()["read"]
    assert actual == expected, f"expected read timeout {expected}, got {actual}"

# What an IDE answers to initialize: itself, the tools it offers, and the protocol
# version it settled on. The router checks for the first two before it settles anything.
def init_result(protocol_version="2024-11-05"):
    return {
        "protocolVersion": protocol_version,
        "capabilities": {"tools": {}},
        "serverInfo": {"name": "JetBrains IDE", "version": "1.0"},
    }


def make_init_resp(session_id="s1", protocol_version="2024-11-05", url="http://test"):
    return make_json_resp(init_result(protocol_version), session_id=session_id, url=url)


# Init sequence helper: [initialize-resp, notif-resp]
def init_seq(session_id="s1", protocol_version="2024-11-05"):
    return [make_init_resp(session_id, protocol_version), make_notif_resp()]


# ── T1: _extract_sse ─────────────────────────────────────────────────────────
def test_t1_extract_sse():
    print("T1: _extract_sse")
    sse = 'data: {"jsonrpc":"2.0","id":1,"result":{"ok":true}}\n\ndata: [DONE]\n\n'
    res = transport._extract_sse(sse)
    assert len(res) == 1 and res[0]["result"]["ok"] is True
    print(f"  {P} parses data lines, skips [DONE]")
    assert transport._extract_sse("event: ping\n\n") == []
    print(f"  {P} ignores event-only blocks")
    multi = 'data: {"id":1,"result":{"a":1}}\n\ndata: {"id":2,"result":{"b":2}}\n\n'
    res2 = transport._extract_sse(multi)
    assert len(res2) == 2
    print(f"  {P} parses multiple data blocks\n")


# ── T2: _norm normalizes paths ───────────────────────────────────────────────
def test_t2_norm():
    print("T2: _norm normalizes paths")
    proj = _fake_path("my_project")
    a = cache._norm(proj)
    assert a == cache._norm(proj), "same input must produce same output"
    print(f"  {P} consistent: same path normalizes identically")
    if sys.platform == "win32":
        assert cache._norm(proj.upper()) == a, "Windows: casefold should match"
        print(f"  {P} Windows: mixed-case path compares equal (casefold)")
    else:
        print(f"  {P} non-Windows: no casefold applied")
    print()


# ── T3: cache save / load ─────────────────────────────────────────────────────
def test_t3_cache():
    print("T3: cache save/load")
    with tempfile.TemporaryDirectory() as tmp:
        old = settings.cache_path
        settings.cache_path = Path(tmp) / "cache.json"
        try:
            reset()
            key = cache._norm(_fake_path("test_proj"))
            cache._route_cache[key] = "http://127.0.0.1:64342/stream"
            cache._save_cache()
            cache._route_cache.clear()
            cache._load_cache()
            assert cache._route_cache.get(key) == "http://127.0.0.1:64342/stream"
            print(f"  {P} saved and reloaded correctly\n")
        finally:
            settings.cache_path = old
            reset()


# Cache-test helpers. Each coding-agent session runs its own router process, so the
# cache file is shared; these exercise that without needing several sessions.
def read_cache(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


@contextmanager
def cache_file_at(path, routes=None):
    """Point the router's cache file at ``path``, holding ``routes`` if given."""
    old = settings.cache_path
    settings.cache_path = Path(path)
    reset()
    if routes is not None:
        settings.cache_path.parent.mkdir(parents=True, exist_ok=True)
        settings.cache_path.write_text(json.dumps(routes), encoding="utf-8")
    try:
        yield settings.cache_path
    finally:
        settings.cache_path = old
        reset()


# Runs in a child process: a second router that stores routes of its own.
_CHILD_SCRIPT = """
import pathlib, sys
from jetbrains_mcp_router import cache
cache.settings.cache_path = pathlib.Path({cache!r})
print("ready", flush=True)
for i in range({count}):
    cache._store_route(
        "/child-{child}/project-%d" % i, "http://127.0.0.1:{child}/stream"
    )
print("done", flush=True)
"""


def start_child(cache, child, count=1):
    """Start another router process that will store ``count`` routes in ``cache``."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("JBMCP_")}
    script = _CHILD_SCRIPT.format(
        dir=str(Path(__file__).parent), cache=str(cache), child=child, count=count
    )
    return subprocess.Popen(
        [sys.executable, "-c", script],
        cwd=Path(__file__).parent,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


# ── T46: a route change is merged into the cache file, not written over it ────
def test_t46_route_change_is_merged_into_the_file():
    print("T46: a route change is merged into the cache file, not written over it")
    norm = cache._norm
    with tempfile.TemporaryDirectory() as tmp:
        theirs = {norm(_fake_path("theirs_a")): "http://127.0.0.1:1/stream",
                  norm(_fake_path("theirs_b")): "http://127.0.0.1:2/stream"}
        with cache_file_at(Path(tmp) / "cache.json", theirs):
            # This process only knows about the route it is storing now.
            mine = "http://127.0.0.1:3/stream"
            cache._store_route(norm(_fake_path("mine")), mine)
            stored = read_cache(settings.cache_path)
            assert stored == theirs | {norm(_fake_path("mine")): mine}, stored
            print(f"  {P} the two routes another process stored are still there")

            cache._store_route(norm(_fake_path("theirs_a")), None)
            stored = read_cache(settings.cache_path)
            assert set(stored) == {norm(_fake_path("theirs_b")), norm(_fake_path("mine"))}, stored
            print(f"  {P} forgetting one route removes that route alone\n")


# ── T47: a route another process removed is not brought back ─────────────────
def test_t47_removed_route_is_not_resurrected():
    print("T47: a route another process removed is not brought back")
    norm = cache._norm
    stale, kept = norm(_fake_path("closed_project")), norm(_fake_path("open_project"))
    routes = {stale: "http://127.0.0.1:1/stream", kept: "http://127.0.0.1:2/stream"}
    with tempfile.TemporaryDirectory() as tmp:
        with cache_file_at(Path(tmp) / "cache.json", routes):
            # This process loaded the cache while the project was still open ...
            cache._load_cache()
            assert stale in cache._route_cache
            # ... then another process, which found the project closed, forgot the route.
            settings.cache_path.write_text(json.dumps({kept: routes[kept]}), encoding="utf-8")

            # Storing a new route must not write this process's outdated copy back.
            cache._store_route(norm(_fake_path("new_project")), "http://127.0.0.1:3/stream")
            stored = read_cache(settings.cache_path)
            assert stale not in stored, f"the removed route came back: {stored}"
            assert set(stored) == {kept, norm(_fake_path("new_project"))}, stored
            print(f"  {P} stale route stays removed after another route is stored")

            # For contrast: writing the whole in-memory copy does bring it back.
            cache._save_cache()
            assert stale in read_cache(settings.cache_path), "the contrast needs this"
            print(f"  {P} contrast: _save_cache() with the outdated in-memory copy does bring it back\n")


# ── T48: concurrent router processes do not lose each other's routes ──────────
def test_t48_processes_keep_each_others_routes():
    print("T48: concurrent router processes do not lose each other's routes")
    children, per_child = 8, 25
    with tempfile.TemporaryDirectory() as tmp:
        cache = Path(tmp) / "cache.json"
        running = [start_child(cache, child, per_child) for child in range(children)]
        try:
            for child in running:
                _, err = child.communicate(timeout=180)
                assert child.returncode == 0, err[-500:]
        finally:
            for child in running:
                if child.poll() is None:  # do not leave stragglers behind on failure
                    child.kill()

        stored = read_cache(cache)
        expected = {
            f"/child-{child}/project-{i}" for child in range(children) for i in range(per_child)
        }
        missing = expected - set(stored)
        assert not missing, f"{len(missing)} of {len(expected)} routes lost, e.g. {sorted(missing)[:3]}"
        leftovers = sorted(p.name for p in Path(tmp).iterdir())
        assert leftovers == ["cache.json", "cache.json.lock"], leftovers
        print(f"  {P} {children} processes x {per_child} routes: all {len(expected)} present")
        print(f"  {P} the file is intact JSON and no temporary file is left behind\n")


# ── T49: the cache file is replaced in one step, keeping its permissions ──────
def test_t49_cache_file_is_replaced_in_one_step():
    print("T49: the cache file is replaced in one step, keeping its permissions")
    with tempfile.TemporaryDirectory() as tmp:
        first = {"/p/old": "http://127.0.0.1:1/stream"}
        with cache_file_at(Path(tmp) / "cache.json", first) as cache:
            cache.chmod(0o644)
            seen = {}
            real_replace = os.replace

            def spying_replace(src, dst):
                seen["old_still_there"] = read_cache(cache)
                seen["new_is_complete"] = read_cache(src)
                seen["beside_cache"] = Path(src).parent == cache.parent
                return real_replace(src, dst)

            with patch.object(jetbrains_mcp_router.cache.os, "replace", side_effect=spying_replace):
                jetbrains_mcp_router.cache._store_route("/p/new", "http://127.0.0.1:2/stream")
            assert seen["old_still_there"] == first, seen
            assert seen["new_is_complete"] == first | {"/p/new": "http://127.0.0.1:2/stream"}, seen
            assert seen["beside_cache"], "the temporary file must sit next to the cache, to replace it"
            if os.name != "nt":  # POSIX permissions
                assert cache.stat().st_mode & 0o777 == 0o644, oct(cache.stat().st_mode)
            print(f"  {P} the old file stays readable until the complete new one takes its place")
            print(f"  {P} the file keeps the permissions it had\n")


# ── T50: a damaged cache file is started afresh ───────────────────────────────
def test_t50_damaged_cache_file_is_started_afresh():
    print("T50: a damaged cache file is started afresh")
    with tempfile.TemporaryDirectory() as tmp:
        for damaged in ("{not json", "[1, 2, 3]"):
            with cache_file_at(Path(tmp) / "cache.json"):
                settings.cache_path.write_text(damaged, encoding="utf-8")
                cache._load_cache()
                assert cache._route_cache == {}, cache._route_cache
                cache._store_route("/p/one", "http://127.0.0.1:1/stream")
                assert read_cache(settings.cache_path) == {"/p/one": "http://127.0.0.1:1/stream"}
                print(f"  {P} {damaged!r}: read as empty, then replaced with valid JSON")
        print()


# ── T51: a cache write failure is logged, not raised ──────────────────────────
def test_t51_cache_write_failure_is_logged_not_raised():
    print("T51: a cache write failure is logged, not raised")
    with tempfile.TemporaryDirectory() as tmp:
        blocker = Path(tmp) / "not-a-directory"
        blocker.write_text("", encoding="utf-8")
        with cache_file_at(blocker / "cache.json"), patch.object(cache.log, "error") as error:
            cache._store_route("/p/one", "http://127.0.0.1:1/stream")  # its directory cannot exist
            cache._save_cache()
            # The in-memory route survives, so routing still works without the file.
            assert cache._route_cache == {"/p/one": "http://127.0.0.1:1/stream"}
        assert [str(call.args[0]) for call in error.call_args_list] == ["Cache save failed: %s"] * 2
        print(f"  {P} routing goes on with the route in memory; the failure is logged\n")


# ── T52: the cache lock makes another process wait ────────────────────────────
async def test_t52_lock_makes_another_process_wait():
    print("T52: the cache lock makes another process wait")
    with tempfile.TemporaryDirectory() as tmp:
        with cache_file_at(Path(tmp) / "cache.json"):
            child = start_child(settings.cache_path, child=7)
            try:
                # Hold the lock ourselves while the other router asks for it.
                with cache._exclusive_lock(cache._lock_path()):
                    assert child.stdout.readline().strip() == "ready", "child did not start"
                    time.sleep(0.5)
                    assert child.poll() is None, "the child wrote without waiting for the lock"
                    assert not settings.cache_path.exists(), "the cache was written under the lock"
                out, err = child.communicate(timeout=120)
            finally:
                if child.poll() is None:
                    child.kill()
            assert child.returncode == 0, err[-500:]
            assert out.split()[-1] == "done", out
            assert read_cache(settings.cache_path) == {"/child-7/project-0": "http://127.0.0.1:7/stream"}
            print(f"  {P} the other router waited, then stored its route once the lock was released")

    # The wait for the lock happens away from the event loop, so the router keeps
    # serving its other work while another process holds the lock.
    held = threading.Event()

    def hold_the_lock():
        with cache._exclusive_lock(cache._lock_path()):
            held.set()
            time.sleep(0.5)

    url = "http://127.0.0.1:9948/stream"
    old_start = settings.port_start
    old_count = settings.port_count
    settings.port_start = 9948
    settings.port_count = 1
    transport._session_ids[url] = "s1"

    async def match(target_url, **kw):
        if kw["json"]["method"] == "initialize":
            return make_init_resp(url=target_url)
        return make_json_resp({"isError": False}, url=target_url)

    mock = AsyncMock()
    mock.post.side_effect = match
    transport._http = mock
    gaps = []  # time between two turns of a task that only sleeps

    async def heartbeat():
        last = time.monotonic()
        while True:
            await asyncio.sleep(0.01)
            now = time.monotonic()
            gaps.append(now - last)
            last = now

    with tempfile.TemporaryDirectory() as tmp:
        with cache_file_at(Path(tmp) / "cache.json"):
            holder = threading.Thread(target=hold_the_lock)
            holder.start()
            beat = asyncio.ensure_future(heartbeat())
            try:
                await asyncio.to_thread(held.wait, 10)
                started = time.monotonic()
                assert await autoopen._route(_fake_path("project_a")) == url
                waited = time.monotonic() - started
                stored = read_cache(settings.cache_path)
            finally:
                beat.cancel()
                holder.join(timeout=10)
                settings.port_start = old_start
                settings.port_count = old_count
    assert waited > 0.3, f"storing the route should have waited for the lock, took {waited:.2f}s"
    assert stored == {cache._norm(_fake_path("project_a")): url}, stored
    assert len(gaps) > 20, f"the heartbeat barely ran: {len(gaps)} beats in {waited:.2f}s"
    assert max(gaps) < waited / 2, (
        f"the event loop stood still for {max(gaps):.2f}s while the lock was held"
    )
    print(f"  {P} the event loop kept running ({len(gaps)} beats) while the lock was held\n")


# ── T13: log file parent directory is created ────────────────────────────────
def test_t13_log_file_parent_created():
    print("T13: log file parent directory is created")
    with tempfile.TemporaryDirectory() as tmp:
        log_file = Path(tmp) / "nested" / "logs" / "router.log"
        old = os.environ.get("JBMCP_LOG_FILE")
        os.environ["JBMCP_LOG_FILE"] = str(log_file)
        handlers = []
        try:
            handlers = cli._make_log_handlers()
            assert log_file.exists(), "FileHandler should create the log file"
            assert log_file.parent.is_dir(), "log parent directory should be created"
            print(f"  {P} created missing log directory before FileHandler\n")
        finally:
            for handler in handlers:
                handler.close()
            if old is None:
                os.environ.pop("JBMCP_LOG_FILE", None)
            else:
                os.environ["JBMCP_LOG_FILE"] = old


# Config-test helpers.
_NO_CONFIG = Path(__file__).with_name("__no_config_file__.json")  # never exists
NO_ENV = {  # unset every JBMCP_* variable, so defaults really are defaults
    "JBMCP_PORT_START": None,
    "JBMCP_PORT_COUNT": None,
    "JBMCP_HOST": None,
    "JBMCP_CACHE": None,
    "JBMCP_DEFAULT_PROJECT": None,
    "JBMCP_CONNECT_TIMEOUT": None,
    "JBMCP_READ_TIMEOUT": None,
    "JBMCP_WRITE_TIMEOUT": None,
    "JBMCP_POOL_TIMEOUT": None,
    "JBMCP_TIMEOUT_GRACE": None,
    "JBMCP_PROBE_TIMEOUT": None,
    "JBMCP_PROBE_BUDGET": None,
    "JBMCP_DEBUG": None,
    "JBMCP_LOG_FILE": None,
    "JBMCP_AUTO_DISCOVER_PORTS": None,
    "JBMCP_JETBRAINS_CONFIG_DIR": None,
    "JBMCP_DENY_TOOLS": None,
    "JBMCP_AUTO_OPEN": None,
    "JBMCP_OPEN_TIMEOUT": None,
    "JBMCP_OPEN_SETTLE_SECONDS": None,
    "JBMCP_TOOLS_CACHE": None,
}


@contextmanager
def env_overrides(**values):
    """Temporarily set environment variables; a value of None unsets the variable."""
    saved = {name: os.environ.get(name) for name in values}
    for name, value in values.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value
    try:
        yield
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


@contextmanager
def settings_from(config_path, **env):
    """Load settings from ``config_path`` under temporary environment variables.

    Yields the reported problems. On exit the settings are reloaded without any config
    file, which restores the environment-only state the other tests expect.
    """
    try:
        with env_overrides(**env):
            yield jetbrains_mcp_router.settings._load_settings(config_path)
    finally:
        jetbrains_mcp_router.settings._load_settings(_NO_CONFIG)


def write_config(path, data):
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


# ── T32: no config file is the environment-only behaviour ────────────────────
def test_t32_no_config_file_is_environment_only():
    print("T32: no config file -> environment-only defaults")
    defaults = {
        "port_start": 64342,
        "port_count": 10,
        "host": "127.0.0.1",
        "cache_path": Path.home() / ".jetbrains-mcp-router" / "cache.json",
        "default_project": "",
        "connect_timeout_seconds": 1.5,
        "read_timeout_seconds": 60.0,
        "write_timeout_seconds": 10.0,
        "pool_timeout_seconds": 5.0,
        "timeout_grace_seconds": 5.0,
        "probe_timeout_seconds": 10.0,
        "probe_budget_seconds": 60.0,
        "debug": False,
        "auto_discover_ports": True,
        "jetbrains_config_dir": "",
        "port_range_explicit": False,
        "deny_tools": frozenset(),
        "auto_open": False,
        "open_commands": {},
        "ide_for_project": {},
        "open_timeout_seconds": 150.0,
        "open_settle_seconds": 5.0,
        "tools_cache_path": Path.home() / ".jetbrains-mcp-router" / "tools.json",
    }
    with settings_from(_NO_CONFIG, **NO_ENV) as problems:
        assert problems == [], problems
        for attr, expected in defaults.items():
            actual = getattr(settings, attr)
            assert actual == expected and type(actual) is type(expected), (
                f"{attr}: expected {expected!r}, got {actual!r}"
            )
        assert settings.log_file == str(Path.home() / ".jetbrains-mcp-router" / "router.log")
        print(f"  {P} {len(defaults)} settings and the log file at their built-in defaults")

    env = {"JBMCP_PORT_START": "70000", "JBMCP_READ_TIMEOUT": "none"}
    with settings_from(_NO_CONFIG, **(NO_ENV | env)):
        assert settings.port_start == 70000, "environment variables must still apply"
        assert settings.read_timeout_seconds is None
        print(f"  {P} environment variables still apply\n")


# ── T33: config file applies, environment variables take priority ────────────
def test_t33_config_file_and_env_priority():
    print("T33: config file applies; environment variables take priority over it")
    with tempfile.TemporaryDirectory() as tmp:
        log_file = Path(tmp) / "logs" / "r.log"
        settings = {
            "portStart": 64000,
            "portCount": 2,
            "host": "localhost",
            "cachePath": str(Path(tmp) / "routes.json"),
            "defaultProject": _fake_path("from_config"),
            "connectTimeout": 2.5,
            "readTimeout": None,  # null = no read timeout, like "none" in the environment
            "writeTimeout": 3,
            "poolTimeout": 4.5,
            "timeoutGrace": 0,  # off: never add grace seconds
            "probeTimeout": 25,
            "probeBudget": 5,
            "logFile": str(log_file),
            "debug": True,
            "autoDiscoverPorts": True,
            "jetbrainsConfigDir": _fake_path("jetbrains-config"),
            "denyTools": ["execute_tool", "run_configuration"],
            "autoOpen": True,
            "openCommands": {"GoLand": ["open", "/path/to/GoLand.app", "--args"]},
            "ideForProject": {_fake_path("svc"): "GoLand"},
            "openTimeout": 30,
            "openSettleSeconds": 0,  # off: do not wait once the IDE has the project
            "toolsCachePath": str(Path(tmp) / "tools.json"),
        }
        config = write_config(Path(tmp) / "config.json", settings)
        with settings_from(config, **NO_ENV) as problems:
            assert problems == [], problems
            assert jetbrains_mcp_router.settings.settings.port_start == 64000, jetbrains_mcp_router.settings.settings.port_start
            assert jetbrains_mcp_router.settings.settings.port_count == 2, jetbrains_mcp_router.settings.settings.port_count
            assert jetbrains_mcp_router.settings.settings.port_range_explicit is True, "portStart/portCount are configured"
            assert jetbrains_mcp_router.settings.settings.host == "localhost", jetbrains_mcp_router.settings.settings.host
            assert jetbrains_mcp_router.settings.settings.cache_path == Path(tmp) / "routes.json", jetbrains_mcp_router.settings.settings.cache_path
            assert jetbrains_mcp_router.settings.settings.default_project == _fake_path("from_config")
            assert jetbrains_mcp_router.settings.settings.connect_timeout_seconds == 2.5
            assert jetbrains_mcp_router.settings.settings.read_timeout_seconds is None
            assert jetbrains_mcp_router.settings.settings.write_timeout_seconds == 3.0
            assert jetbrains_mcp_router.settings.settings.pool_timeout_seconds == 4.5
            assert jetbrains_mcp_router.settings.settings.timeout_grace_seconds == 0.0
            assert jetbrains_mcp_router.settings.settings.probe_timeout_seconds == 25.0, jetbrains_mcp_router.settings.settings.probe_timeout_seconds
            assert jetbrains_mcp_router.settings.settings.probe_budget_seconds == 5.0, jetbrains_mcp_router.settings.settings.probe_budget_seconds
            assert jetbrains_mcp_router.settings.settings.log_file == str(log_file)
            assert jetbrains_mcp_router.settings.settings.debug is True
            assert jetbrains_mcp_router.settings.settings.auto_discover_ports is True
            assert jetbrains_mcp_router.settings.settings.jetbrains_config_dir == _fake_path("jetbrains-config")
            assert jetbrains_mcp_router.settings.settings.deny_tools == frozenset({"execute_tool", "run_configuration"})
            assert jetbrains_mcp_router.settings.settings.auto_open is True
            assert jetbrains_mcp_router.settings.settings.open_commands == {"GoLand": ("open", "/path/to/GoLand.app", "--args")}
            assert jetbrains_mcp_router.settings.settings.ide_for_project == {_fake_path("svc"): "GoLand"}
            assert jetbrains_mcp_router.settings.settings.open_timeout_seconds == 30.0
            assert jetbrains_mcp_router.settings.settings.open_settle_seconds is None
            assert jetbrains_mcp_router.settings.settings.tools_cache_path == Path(tmp) / "tools.json"
            print(f"  {P} all {len(settings)} config keys applied")

        env = {"JBMCP_PORT_START": "70000", "JBMCP_READ_TIMEOUT": "30"}
        with settings_from(config, **(NO_ENV | env)):
            assert jetbrains_mcp_router.settings.settings.port_start == 70000, "environment must override the file"
            assert jetbrains_mcp_router.settings.settings.read_timeout_seconds == 30.0, "environment must override the file"
            assert jetbrains_mcp_router.settings.settings.port_count == 2, "untouched keys still come from the file"
            assert jetbrains_mcp_router.settings.settings.host == "localhost"
            print(f"  {P} JBMCP_PORT_START / JBMCP_READ_TIMEOUT win over the file")
            print(f"  {P} keys the environment leaves alone still come from the file\n")


# ── T34: config file problems are reported, not fatal ────────────────────────
def test_t34_config_file_problems_are_reported_not_fatal():
    print("T34: config file problems are reported, not fatal")
    with tempfile.TemporaryDirectory() as tmp:
        config = write_config(Path(tmp) / "config.json", {
            "portStart": "64342",  # a string, not an integer
            "portCount": 2.5,  # not an integer
            "readTimeout": "60",  # a string, not a number
            "writeTimeout": "none",  # "none" is the environment spelling; the file wants null
            "host": 127,  # not a string
            "debug": "yes",  # not a boolean
            "connectTimeout": 0,  # must be greater than 0
            "ports": 10,  # unknown key (typo of portStart)
            "poolTimeout": 4,  # valid, next to the invalid ones
        })
        with settings_from(config, **NO_ENV) as problems:
            text = "\n".join(problems)
            assert settings.port_start == 64342, "an invalid value falls back to the default"
            assert settings.port_count == 10, settings.port_count
            assert settings.read_timeout_seconds == 60.0, settings.read_timeout_seconds
            assert settings.write_timeout_seconds == 10.0, settings.write_timeout_seconds
            assert settings.host == "127.0.0.1" and settings.debug is False
            assert settings.connect_timeout_seconds == 1.5
            assert settings.pool_timeout_seconds == 4.0, "valid keys still apply"
            for key in ("portStart", "portCount", "readTimeout", "writeTimeout", "host",
                        "debug", "connectTimeout", "ports"):
                assert f"'{key}'" in text, f"no problem reported for {key}:\n{text}"
            assert "not recognised" in text, text
            print(f"  {P} {len(problems)} problems reported; invalid keys used their defaults")

        write_config(config, {"portCount": 0})  # nothing would ever be probed
        with settings_from(config, **NO_ENV) as problems:
            assert len(problems) == 1 and "at least 1" in problems[0], problems
            assert settings.port_count == 10, settings.port_count
            print(f"  {P} portCount below 1 is a problem, not an empty port range")

        config.write_text("{not json", encoding="utf-8")
        with settings_from(config, **NO_ENV) as problems:
            assert len(problems) == 1 and "not valid JSON" in problems[0], problems
            assert settings.port_start == 64342 and settings.pool_timeout_seconds == 5.0
            print(f"  {P} malformed JSON: file ignored, one problem reported")

        write_config(config, [1, 2, 3])
        with settings_from(config, **NO_ENV) as problems:
            assert len(problems) == 1 and "JSON object" in problems[0], problems
            print(f"  {P} JSON that is not an object: file ignored, one problem reported")

    missing = Path(tempfile.gettempdir()) / "__no_such_dir__" / "config.json"
    with settings_from(missing, **NO_ENV) as problems:
        assert problems == [], problems
        print(f"  {P} a missing file is not a problem\n")


# ── T35: log settings can come from the config file ──────────────────────────
def test_t35_log_settings_from_config_file():
    print("T35: log file and debug level can come from the config file")
    with tempfile.TemporaryDirectory() as tmp:
        log_file = Path(tmp) / "from-config" / "router.log"
        config = write_config(Path(tmp) / "config.json", {
            "logFile": str(log_file),
            "debug": True,
        })
        with settings_from(config, **NO_ENV):
            handlers = cli._make_log_handlers()
            try:
                assert log_file.exists(), "FileHandler should honour logFile from the file"
                assert handlers[0].level == logging.DEBUG, "debug: true lowers stderr to DEBUG"
                print(f"  {P} logFile from the file creates the log; debug lowers stderr to DEBUG")
            finally:
                for handler in handlers:
                    handler.close()

        # The default log file follows the cache file's directory.
        cache = Path(tmp) / "elsewhere" / "routes.json"
        write_config(config, {"cachePath": str(cache)})
        with settings_from(config, **NO_ENV):
            assert settings.log_file == str(cache.parent / "router.log"), settings.log_file
            print(f"  {P} default log file sits next to a relocated cache file")

        # The environment still has the last word, in both directions.
        env = NO_ENV | {"JBMCP_LOG_FILE": str(Path(tmp) / "from-env.log"), "JBMCP_DEBUG": "0"}
        with settings_from(config, **env):
            handlers = cli._make_log_handlers()
            try:
                assert [type(h).__name__ for h in handlers] == ["StreamHandler", "FileHandler"]
                assert handlers[1].baseFilename == str(Path(tmp) / "from-env.log")
                assert handlers[0].level == logging.DEBUG, "JBMCP_DEBUG=0 is still 'on'"
                print(f"  {P} JBMCP_LOG_FILE overrides the file's logFile; JBMCP_DEBUG=0 still enables debug")
            finally:
                for handler in handlers:
                    handler.close()

        write_config(config, {"logFile": "", "debug": False})
        with settings_from(config, **NO_ENV):
            handlers = cli._make_log_handlers()
            try:
                assert len(handlers) == 1, "logFile '' disables file logging"
                assert handlers[0].level == logging.WARNING
                print(f"  {P} logFile '' disables file logging; stderr stays at WARNING\n")
            finally:
                for handler in handlers:
                    handler.close()


# ── T36: an invalid environment variable still stops startup ─────────────────
def test_t36_bad_environment_variable_still_raises():
    print("T36: an invalid environment variable still stops startup")
    config = _NO_CONFIG
    for name, value in (
        ("JBMCP_PORT_START", "abc"),
        ("JBMCP_PORT_START", ""),
        ("JBMCP_PORT_COUNT", "2.5"),
        ("JBMCP_PORT_COUNT", "0"),
        ("JBMCP_PORT_COUNT", "-1"),
        ("JBMCP_READ_TIMEOUT", "xyz"),
        ("JBMCP_AUTO_DISCOVER_PORTS", "maybe"),
        ("JBMCP_CONNECT_TIMEOUT", "0"),
    ):
        env = dict(NO_ENV)
        env[name] = value
        try:
            with settings_from(config, **env):
                raise AssertionError(f"{name}={value!r} should have raised ValueError")
        except ValueError as e:
            assert name in str(e), f"{name}={value!r}: {e}"
            print(f"  {P} {name}={value!r} -> ValueError naming the variable")
    print()


# ── T37: JBMCP_CONFIG selects the config file ────────────────────────────────
def test_t37_config_path_from_env():
    print("T37: JBMCP_CONFIG selects the config file path, read each time the settings are")

    def config_path_in(env):
        clean = {k: v for k, v in os.environ.items() if not k.startswith("JBMCP_")}
        clean.update(env)
        out = subprocess.run(
            [sys.executable, "-c", "import jetbrains_mcp_router.settings as m; print(m._config_path())"],
            cwd=Path(__file__).parent,
            env=clean,
            capture_output=True,
            text=True,
        )
        assert out.returncode == 0, out.stderr[-500:]
        return Path(out.stdout.strip())

    assert config_path_in({"JBMCP_CONFIG": "/tmp/wherever/router.json"}) == Path(
        "/tmp/wherever/router.json"
    )
    assert config_path_in({"JBMCP_CONFIG": "~/wherever/router.json"}) == (
        Path.home() / "wherever" / "router.json"
    ), "like every path setting, the config file path takes ~"
    assert config_path_in({}) == Path.home() / ".jetbrains-mcp-router" / "config.json"
    print(f"  {P} JBMCP_CONFIG honoured, with ~ expanded; default is ~/.jetbrains-mcp-router/config.json")

    # The variable is read when the settings are loaded, not once at import: a changed
    # value names the file the next load reads.
    with tempfile.TemporaryDirectory() as tmp:
        for name, port_start in (("a.json", 64001), ("b.json", 64002)):
            write_config(Path(tmp) / name, {"portStart": port_start})
        try:
            for name, port_start in (("a.json", 64001), ("b.json", 64002)):
                with env_overrides(JBMCP_CONFIG=str(Path(tmp) / name)):
                    problems = jetbrains_mcp_router.settings._load_settings()
                assert problems == [], problems
                assert settings.port_start == port_start, (name, settings.port_start)
        finally:
            jetbrains_mcp_router.settings._load_settings(_NO_CONFIG)
    print(f"  {P} a changed JBMCP_CONFIG is honoured by the next _load_settings(), no reimport\n")


# ── T38: main() reads the config before logging starts, then reports problems ─
def test_t38_main_reports_config_problems():
    print("T38: main() reads the config before logging starts, then reports problems")
    with tempfile.TemporaryDirectory() as tmp:
        log_file = Path(tmp) / "router.log"
        config = write_config(Path(tmp) / "config.json", {
            "logFile": str(log_file),
            "portStart": "oops",
        })
        seen = {}

        def fake_basic_config(**kwargs):
            # By the time logging is set up, the file must already have been read.
            seen["log_file"] = settings.log_file
            seen["handlers"] = [type(h).__name__ for h in kwargs["handlers"]]
            for handler in kwargs["handlers"]:
                handler.close()

        with (
            settings_from(config, **NO_ENV),
            env_overrides(JBMCP_CONFIG=str(config)),  # main() reads the file the variable names
            patch.object(cli.asyncio, "run", side_effect=lambda coro: coro.close()),
            patch.object(cli.logging, "basicConfig", side_effect=fake_basic_config),
            patch.object(cli.log, "warning") as warn,
        ):
            cli.main()

        assert seen["log_file"] == str(log_file), seen
        assert seen["handlers"] == ["StreamHandler", "FileHandler"], seen
        # main() logs each problem as log.warning("%s", problem): the text is the 2nd argument.
        reported = [call.args[1] for call in warn.call_args_list if call.args[0] == "%s"]
        assert len(reported) == 1 and "'portStart'" in reported[0], reported
        print(f"  {P} logging started with the file's logFile; its problem was logged")
        print(f"  {P} reported once, after logging was ready\n")


# Port auto-discovery helpers: a fake JetBrains configuration directory.
def ide_config(root, name, **options):
    """Create <root>/<name>/options/mcpServer.xml whose McpServerSettings holds ``options``."""
    options_dir = Path(root) / name / "options"
    options_dir.mkdir(parents=True, exist_ok=True)  # recent_config() may have made it
    lines = "".join(
        f'    <option name="{key}" value="{value}" />\n' for key, value in options.items()
    )
    (options_dir / "mcpServer.xml").write_text(
        "<application>\n"
        '  <component name="McpServerSettings">\n' + lines
        + "  </component>\n</application>\n",
        encoding="utf-8",
    )
    return options_dir.parent


def settings_with_discovery(root, **env):
    """Settings from a file that switches auto-discovery on for the fake ``root``."""
    config = write_config(
        Path(root) / "config.json",
        {
            "autoDiscoverPorts": True,
            "jetbrainsConfigDir": str(root),
            "toolsCachePath": str(Path(root) / "tools.json"),  # never written: no tool list to fall back on
        },
    )
    return settings_from(config, **(NO_ENV | env))


# ── T39: ports are discovered from the installed IDEs' configuration ─────────
def test_t39_discover_ports_from_ide_configs():
    print("T39: ports are discovered from the installed IDEs' configuration")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        ide_config(root, "IntelliJIdea2026.3", enableMcpServer="true")
        ide_config(root, "GoLand2026.3", enableMcpServer="true")
        ide_config(root, "WebStorm2026.3", enableMcpServer="true")
        ide_config(root, "DataGrip2026.3", consent="GRANTED")  # nothing switched off
        (root / "CLion2026.3").mkdir()  # an IDE directory without a settings file
        ide_config(root, "PhpStorm2026.3")
        # Entries that must not count, whatever they contain.
        for name in ("Toolbox", "Fleet", "Datagrip", "Idea"):
            (root / name).mkdir()
        ide_config(root, "IntelliJIdea2021.2-backup", enableMcpServer="false")
        ide_config(root, "Aqua2026.3", enableMcpServer="true")  # no port known for it
        (root / "GoLand2026.3.txt").write_text("not a directory", encoding="utf-8")

        expected = [64342, 64362, 64402, 64422, 64442, 64542]
        with settings_with_discovery(root) as problems:
            assert problems == [], problems
            assert ports._discover_ports() == expected, ports._discover_ports()
            assert ports._candidate_ports() == expected, ports._candidate_ports()
        print(f"  {P} IDEA, CLion, DataGrip, GoLand, PhpStorm and WebStorm ports, ascending")
        print(f"  {P} Toolbox, Fleet, suffixed copies, unknown IDEs and files are left out\n")


# ── T40: the newest version alone decides whether an IDE is switched off ─────
def test_t40_newest_version_decides_switched_off():
    print("T40: the newest version alone decides whether an IDE is switched off")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        ide_config(root, "GoLand2025.1", enableMcpServer="true")
        ide_config(root, "GoLand2026.3", enableMcpServer="false")  # off in the newest
        ide_config(root, "CLion2025.1", enableMcpServer="false")  # off only in an old one
        ide_config(root, "CLion2026.3", consent="GRANTED")
        # A file that only holds the legacy plugin's component says nothing about this server.
        legacy = root / "WebStorm2026.3" / "options"
        legacy.mkdir(parents=True)
        (legacy / "mcpServer.xml").write_text(
            "<application>\n"
            '  <component name="MyPluginSettings">\n'
            '    <option name="enableMcpServer" value="false" />\n'
            "  </component>\n"
            "</application>\n",
            encoding="utf-8",
        )
        with settings_with_discovery(root):
            ports = jetbrains_mcp_router.ports._discover_ports()
        assert ports == [64362, 64542], ports
        print(f"  {P} GoLand dropped: switched off in 2026.3, even though 2025.1 has it on")
        print(f"  {P} CLion kept: switched off only in the old 2025.1")
        print(f"  {P} WebStorm kept: enableMcpServer under another component is not its setting\n")


# ── T41: ports recorded in any version's settings are included ───────────────
def test_t41_recorded_ports_are_included():
    print("T41: ports recorded in any version's settings are included")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        ide_config(root, "WebStorm2025.1", enableMcpServer="true")
        ide_config(root, "WebStorm2026.3", enableMcpServer="true", mcpServerPort="64543")
        ide_config(root, "IntelliJIdea2025.1", enableMcpServer="false", mcpServerPort="64399")
        ide_config(root, "IntelliJIdea2026.3", enableMcpServer="true")
        ide_config(root, "CLion2026.3", mcpServerPort="not-a-port")
        ide_config(root, "Rider2026.3", mcpServerPort="70000")
        ide_config(root, "RubyMine2026.3", mcpServerPort="0")
        with settings_with_discovery(root):
            ports = jetbrains_mcp_router.ports._discover_ports()
        assert ports == [64342, 64362, 64399, 64482, 64502, 64542, 64543], ports
        print(f"  {P} WebStorm 64543 (moved off its default) and IDEA's old 64399 are in")
        print(f"  {P} 'not-a-port', 70000 and 0 are ignored; every default port is still there\n")


# ── T42: configuration versions are compared as numbers ──────────────────────
def test_t42_versions_compare_numerically():
    print("T42: configuration versions are compared as numbers")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        ide_config(root, "PyCharm1999.1", enableMcpServer="true")
        ide_config(root, "PyCharm2026.9", enableMcpServer="true")
        ide_config(root, "PyCharm2026.10", enableMcpServer="false")  # text sort: before 2026.9
        ide_config(root, "Rider2018.3.2", enableMcpServer="true")
        ide_config(root, "Rider2018.30", enableMcpServer="true")
        versions = {v: p.name for v, p in ports._ide_config_dirs(root)["PyCharm"]}
        assert list(versions) == [(1999, 1), (2026, 9), (2026, 10)], versions
        rider = [v for v, _ in ports._ide_config_dirs(root)["Rider"]]
        assert rider == [(2018, 3, 2), (2018, 30)], rider
        with settings_with_discovery(root):
            assert 64462 not in ports._discover_ports(), "2026.10 is the newest version"
        print(f"  {P} 2026.10 is newer than 2026.9, so PyCharm counts as switched off")
        print(f"  {P} three-part versions compare by their numbers\n")


# ── T43: auto-discovery is on by default, yields to an explicit range, and can be switched off ──
def test_t43_candidate_ports_switch_and_priority():
    print("T43: auto-discovery is on by default, yields to an explicit port range, and can be switched off")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        ide_config(root, "GoLand2026.3", enableMcpServer="true")
        config = write_config(root / "config.json", {"jetbrainsConfigDir": str(root)})

        # On by default: the file names the directory and says nothing about the switch.
        with settings_from(config, **NO_ENV) as problems:
            assert problems == [], problems
            assert ports._candidate_ports() == [64422]
            print(f"  {P} on by default: the discovered ports replace the range")

        # An explicit range wins, whether it comes from the config file ...
        write_config(
            config,
            {"jetbrainsConfigDir": str(root), "portCount": 3},
        )
        with settings_from(config, **NO_ENV):
            assert ports._candidate_ports() == [64342, 64343, 64344]
            print(f"  {P} on, with portCount in the file: the explicit range is kept")

        # The environment can name the directory too, and switch it off.
        switched_off = NO_ENV | {
            "JBMCP_AUTO_DISCOVER_PORTS": "0",
            "JBMCP_JETBRAINS_CONFIG_DIR": str(root),
        }
        with settings_from(_NO_CONFIG, **switched_off):
            assert ports._candidate_ports() == list(range(64342, 64352))
            print(f"  {P} JBMCP_AUTO_DISCOVER_PORTS=0: the port range is scanned, as before")

        # The other spellings work too, whatever the file says.
        write_config(
            config,
            {"autoDiscoverPorts": True, "jetbrainsConfigDir": str(root)},
        )
        for off in ("0", "false", "NO", " Off "):
            with settings_from(config, **(NO_ENV | {"JBMCP_AUTO_DISCOVER_PORTS": off})):
                assert ports._candidate_ports() == list(range(64342, 64352)), off
        print(f"  {P} 0, false, no and off turn it off, even where the file has it on")

        for on in ("true", "YES", "on"):
            switched_on = NO_ENV | {
                "JBMCP_AUTO_DISCOVER_PORTS": on,
                "JBMCP_JETBRAINS_CONFIG_DIR": str(root),
            }
            with settings_from(_NO_CONFIG, **switched_on):
                assert ports._candidate_ports() == [64422], on
        print(f"  {P} true, yes and on turn it on, like 1")

        # A port range the file gets wrong is not an explicit range: the value was
        # rejected and the default is in force, so auto-discovery stays on.
        write_config(
            config,
            {
                "autoDiscoverPorts": True,
                "jetbrainsConfigDir": str(root),
                "portStart": "bad",
            },
        )
        with settings_from(config, **NO_ENV) as problems:
            assert ports._candidate_ports() == [64422], ports._candidate_ports()
            assert any("'portStart'" in problem for problem in problems), problems
        print(f"  {P} a rejected portStart is reported and does not count as an explicit range")

        # An explicit range always wins, from the file or from the environment.
        write_config(
            config,
            {"autoDiscoverPorts": True, "jetbrainsConfigDir": str(root)},
        )
        with settings_from(config, **(NO_ENV | {"JBMCP_PORT_START": "70000"})):
            assert ports._candidate_ports() == list(range(70000, 70010))
            print(f"  {P} on, with JBMCP_PORT_START set: the explicit range is kept\n")


# ── T44: what auto-discovery found to scan, or why nothing, is reported clearly ──
async def test_t44_discovery_found_nothing_is_reported():
    print("T44: what auto-discovery found to scan, or why nothing, is reported clearly")

    async def refused(target_url, **kw):
        raise httpx.ConnectError("refused", request=httpx.Request("POST", target_url))

    with tempfile.TemporaryDirectory() as tmp:
        mock = AsyncMock()
        mock.post.side_effect = refused
        transport._http = mock
        try:
            # IDEs are installed, and every one has its MCP server switched off: nothing
            # is probed, and the port range is not scanned in their place.
            off = Path(tmp) / "off"
            ide_config(off, "GoLand2026.3", enableMcpServer="false")
            with settings_with_discovery(off):
                assert ports._candidate_ports() == []
                try:
                    await autoopen._route(_fake_path("project_a"))
                    raise AssertionError("should have raised RuntimeError")
                except RuntimeError as e:
                    routing_error = str(e)
                try:
                    await server.handle_list_tools()
                    raise AssertionError("should have raised RuntimeError")
                except RuntimeError as e:
                    listing_error = str(e)
            assert "No JetBrains IDE found" in routing_error, routing_error
            for message in (routing_error, listing_error):
                assert "No endpoint was scanned" in message and str(off) in message, message
                assert "switched off" in message, message
            assert not mock.post.called, "with no endpoint to probe, nothing is sent"
            print(f"  {P} every IDE switched off: nothing probed; routing and tool listing both say why")

            # Nothing to go by at all, no IDE configuration and no running IDE: the
            # default port range is scanned after all, and the error says so.
            empty = Path(tmp) / "empty"
            (empty / "Toolbox").mkdir(parents=True)
            with settings_with_discovery(empty):
                assert ports._candidate_ports() == list(range(64342, 64352))
                try:
                    await autoopen._route(_fake_path("project_a"))
                    raise AssertionError("should have raised RuntimeError")
                except RuntimeError as e:
                    routing_error = str(e)
                try:
                    await server.handle_list_tools()
                    raise AssertionError("should have raised RuntimeError")
                except RuntimeError as e:
                    listing_error = str(e)
            asked = sorted({call.args[0] for call in mock.post.call_args_list})
            assert asked == [f"http://127.0.0.1:{p}/stream" for p in range(64342, 64352)], asked
            for message in (routing_error, listing_error):
                assert "Scanned 10 endpoint(s)" in message and ":64342/stream" in message, message
                assert "No endpoint was scanned" not in message, message
            print(f"  {P} no IDE configuration to go by: the default range is scanned, and listed in the error\n")
        finally:
            reset()


# ── T45: the default configuration directory follows the platform ────────────
def test_t45_default_config_dir_per_platform():
    print("T45: the default configuration directory follows the platform")
    home = Path("/home/tester")
    cases = [
        ("darwin", {}, home / "Library" / "Application Support" / "JetBrains"),
        ("linux", {}, home / ".config" / "JetBrains"),
        ("linux", {"XDG_CONFIG_HOME": "/xdg"}, Path("/xdg/JetBrains")),
        (
            "win32",
            {"APPDATA": r"C:\Users\tester\AppData\Roaming"},
            Path(r"C:\Users\tester\AppData\Roaming") / "JetBrains",
        ),
        ("win32", {}, home / "AppData" / "Roaming" / "JetBrains"),
    ]
    for platform, env, expected in cases:
        overrides = dict.fromkeys(("XDG_CONFIG_HOME", "APPDATA"))
        overrides.update(env)
        with (
            patch.object(ports.sys, "platform", platform),
            patch.object(ports.Path, "home", return_value=home),
            env_overrides(**overrides),
        ):
            actual = ports._default_jetbrains_config_dir()
        assert actual == expected, f"{platform} {env}: expected {expected}, got {actual}"
        print(f"  {P} {platform} {env or '(defaults)'} -> {expected}")
    print()


# ── T4: _post RemoteProtocolError → retry once, succeed ──────────────────────
async def test_t4_stale_retry():
    print("T4: _post RemoteProtocolError -> retry once")
    reset()
    url = "http://127.0.0.1:9994/stream"
    seq = [
        *init_seq("s1"),                                              # first _initialize
        httpx.RemoteProtocolError("stale", request=req(9994)),        # actual call -> stale
        *init_seq("s2"),                                              # re-_initialize
        make_json_resp({"tools": []}),                                # retry succeeds
    ]
    mock, box = make_mock(seq)
    transport._http = mock

    result = await transport._post(url, "tools/list", {})
    assert result == {"tools": []}, f"unexpected: {result}"
    assert transport._session_ids.get(url) == "s2", "session should be s2"
    assert box[0] == 6, f"expected 6 HTTP calls, got {box[0]}"
    print(f"  {P} stale: reinit + retry -> success, session updated to s2")
    print(f"  {P} exactly 6 HTTP calls (init*2 + notif*2 + stale + retry)\n")


# ── T5: _post 404 → session reinit + retry ───────────────────────────────────
async def test_t5_404_retry():
    print("T5: _post 404 -> session reinit + retry")
    reset()
    url = "http://127.0.0.1:9993/stream"
    seq = [
        *init_seq("old"),
        make_404(),                                  # 404 on first actual call
        *init_seq("new"),
        make_json_resp({"tools": [{"name": "x"}]}),  # retry succeeds
    ]
    mock, box = make_mock(seq)
    transport._http = mock

    result = await transport._post(url, "tools/list", {})
    assert result.get("tools") == [{"name": "x"}]
    assert transport._session_ids.get(url) == "new"
    print(f"  {P} 404: reinit + retry -> success")
    print(f"  {P} session updated to 'new'\n")


# ── T6: _post no infinite retry on persistent RemoteProtocolError ─────────────
async def test_t6_no_infinite_retry():
    print("T6: _post no infinite retry on persistent RemoteProtocolError")
    reset()
    url = "http://127.0.0.1:9992/stream"
    seq = [
        *init_seq("s1"),
        httpx.RemoteProtocolError("stale", request=req(9992)),  # stale -> retry
        *init_seq("s2"),
        httpx.RemoteProtocolError("still stale", request=req(9992)),  # stale again (_retry=False)
    ]
    mock, _ = make_mock(seq)
    transport._http = mock

    try:
        await transport._post(url, "tools/list", {})
        pytest.fail("should have raised")
    except ConnectionError as e:
        assert "protocol error" in str(e).lower(), str(e)
        print(f"  {P} second RemoteProtocolError -> ConnectionError (no infinite loop)\n")


# ── T7: dead port (ConnectError) is skipped when a project is asked for ────────
async def test_t7_dead_port():
    print("T7: dead port -> _project_matches_at says NOT_MATCHED")
    reset()
    url = "http://127.0.0.1:9991/stream"
    # The handshake gets a ConnectError: the port is not added to _session_ids, and
    # nothing more is sent to it (allows re-init on the next call).
    seq = [
        httpx.ConnectError("refused", request=req(9991)),   # _initialize fails: the call ends
    ]
    mock, box = make_mock(seq)
    transport._http = mock

    state = await discover._project_matches_at(url, _fake_path("project_a"))
    assert state is probe.ProbeResult.NOT_MATCHED, state
    assert box[0] == 1, f"a refused handshake must not be followed by a request, got {box[0]}"
    assert url not in transport._session_ids, "dead port should NOT be in _session_ids (allows re-init later)"
    print(f"  {P} ConnectError -> NOT_MATCHED, no exception raised")
    print(f"  {P} the handshake alone was sent")
    print(f"  {P} dead port NOT added to _session_ids (re-init allowed on next call)\n")


# ── T11: previously-dead port starts up -> re-init succeeds on next call ──────
async def test_t11_late_start_ide():
    print("T11: IDE starts after router -> re-init on next _project_matches_at call")
    reset()
    url = "http://127.0.0.1:9980/stream"
    project = _fake_path("project_a")

    # First call: _initialize fails (IDE not yet running), so nothing more is sent
    call_count = [0]
    ide_result = {"structuredContent": {"projects": [{"path": project}]}}

    async def smart_post(target_url, **kw):
        call_count[0] += 1
        n = call_count[0]
        r = httpx.Request("POST", target_url)
        if n == 1:
            # Call 1: the handshake fails (IDE dead at startup), and nothing else is sent
            raise httpx.ConnectError("not yet", request=r)
        elif n == 2:
            # Call 2: _initialize (IDE now alive)
            return make_init_resp(session_id="late-s", url=target_url)
        elif n == 3:
            # Call 3: notifications/initialized
            return make_notif_resp(url=target_url)
        else:
            # Call 4: get_repositories
            return make_json_resp(ide_result, url=target_url)

    mock = AsyncMock()
    mock.post.side_effect = smart_post
    transport._http = mock

    # First call: IDE dead -> the project is not matched, and nothing is raised
    state = await discover._project_matches_at(url, project)
    assert state is probe.ProbeResult.NOT_MATCHED, state
    assert url not in transport._session_ids, "should not be in _session_ids after failed init"
    print(f"  {P} first call (IDE dead): NOT_MATCHED")

    # Second call: IDE now alive -> init succeeds, the project is matched
    state = await discover._project_matches_at(url, project)
    assert state is probe.ProbeResult.MATCHED, state
    assert transport._session_ids.get(url) == "late-s"
    print(f"  {P} second call (IDE alive): re-init succeeded, project matched")
    print(f"  {P} session ID 'late-s' correctly stored\n")


# ── T8: structuredContent.projects is read from an isError answer ──────────────
async def test_t8_structured_content():
    print("T8: structuredContent.projects is read from an isError answer")
    reset()
    url = "http://127.0.0.1:9990/stream"
    ide_result = {
        "isError": True,
        "content": [{"type": "text", "text": "Unable to determine..."}],
        "structuredContent": {"projects": [
            {"path": _fake_path("project_a")},
            {"path": _fake_path("project_b")},
        ]},
    }
    paths = discover._project_paths_from_result(ide_result)
    assert paths is not None and cache._norm(_fake_path("project_a")) in paths, paths
    assert cache._norm(_fake_path("project_b")) in paths, paths
    print(f"  {P} extracted {len(paths)} paths, both present")

    # And that list is what a probe goes by: the IDE failed, but it lists project_a,
    # so whether it has it open stays open; project_c is not in the list.
    seq = [*init_seq(), make_json_resp(ide_result), make_json_resp(ide_result)]
    mock, _ = make_mock(seq)
    transport._http = mock

    state = await discover._project_matches_at(url, _fake_path("project_a"))
    assert state is probe.ProbeResult.INDETERMINATE, state
    state = await discover._project_matches_at(url, _fake_path("project_c"))
    assert state is probe.ProbeResult.NOT_MATCHED, state
    print(f"  {P} the IDE lists project_a and failed all the same: INDETERMINATE")
    print(f"  {P} project_c is not in its list: NOT_MATCHED\n")


# ── T19: an embedded Currently open projects list is read from an isError answer ──
async def test_t19_embedded_open_projects_text():
    print("T19: an embedded Currently open projects list is read from an isError answer")
    reset()
    url = "http://127.0.0.1:9979/stream"
    project_a = _fake_path("project_a")
    project_b = _fake_path("project_b")
    open_projects = json.dumps(
        {"projects": [{"path": project_a}, {"path": project_b}]}
    )
    ide_result = {
        "isError": True,
        "content": [
            {
                "type": "text",
                "text": (
                    "Unable to determine the target project for the current MCP tool call.\n"
                    f"Currently open projects: {open_projects}"
                ),
            }
        ],
    }
    paths = discover._project_paths_from_result(ide_result)
    assert paths is not None and cache._norm(project_a) in paths, paths
    assert cache._norm(project_b) in paths, paths
    print(f"  {P} extracted {len(paths)} embedded paths, both present")

    seq = [*init_seq(), make_json_resp(ide_result), make_json_resp(ide_result)]
    mock, _ = make_mock(seq)
    transport._http = mock

    state = await discover._project_matches_at(url, project_a)
    assert state is probe.ProbeResult.INDETERMINATE, state
    state = await discover._project_matches_at(url, _fake_path("project_c"))
    assert state is probe.ProbeResult.NOT_MATCHED, state
    print(f"  {P} the embedded list is what the probe goes by, the same way\n")


# ── T9: _route cache-hit validation success (no re-discovery) ─────────────────
async def test_t9_cache_hit():
    print("T9: _route cache hit -> validation passes -> no re-discovery")
    reset()
    url = "http://127.0.0.1:9989/stream"
    project = _fake_path("project_a")
    norm = cache._norm(project)

    cache._route_cache[norm] = url
    transport._session_ids[url] = "s1"  # already initialized

    ide_result = {
        "isError": False,
        "structuredContent": {"roots": [{"pathRelativeToProject": ""}]},
    }
    seq = [make_json_resp(ide_result)]  # only 1 call: get_repositories for validation
    mock, box = make_mock(seq)
    transport._http = mock

    result_url = await autoopen._route(project)
    assert result_url == url
    sent_params = mock.post.call_args_list[0].kwargs["json"]["params"]
    assert sent_params["arguments"]["projectPath"] == norm
    assert box[0] == 1, f"expected 1 HTTP call (validation only), got {box[0]}"
    print(f"  {P} validated cached URL by passing projectPath to get_repositories\n")


# ── T10: _route cache stale -> re-discovers correct IDE ──────────────────────
async def test_t10_cache_stale():
    print("T10: _route stale cache (wrong port) -> re-discovers correct IDE")
    reset()
    stale_url  = "http://127.0.0.1:9988/stream"  # wrong IDE (doesn't have the project)
    correct_url = "http://127.0.0.1:9987/stream" # correct IDE
    project = _fake_path("project_a")
    norm = cache._norm(project)

    cache._route_cache[norm] = stale_url
    transport._session_ids[stale_url] = "stale-s"

    # Cache validation: stale_url rejects the requested projectPath.
    open_projects = json.dumps({"projects": [{"path": _fake_path("other_project")}]})
    stale_result = {
        "isError": True,
        "content": [
            {
                "type": "text",
                "text": (
                    f"`projectPath`=`{project}` doesn't correspond to any open project.\n"
                    f"Currently open projects: {open_projects}"
                ),
            }
        ],
    }

    # _discover_ide probes settings.port_count ports; we override them to use only 2 ports for speed
    old_start = settings.port_start
    old_count = settings.port_count
    settings.port_start = 9987
    settings.port_count = 2

    # Port 9987: correct IDE accepts the projectPath; port 9988 rejects it.
    call_counts = {"9987": 0, "9988": 0}
    async def smart_post(target_url, **kw):
        port = target_url.split(":")[2].split("/")[0]
        call_counts[port] = call_counts.get(port, 0) + 1
        if port == "9987":
            # _initialize + notif + get_repositories
            if call_counts["9987"] == 1:
                return make_init_resp(session_id="new-s")
            elif call_counts["9987"] == 2:
                return make_notif_resp()
            else:
                return make_json_resp(
                    {
                        "isError": False,
                        "structuredContent": {"roots": [{"pathRelativeToProject": ""}]},
                    }
                )
        elif port == "9988":
            # Validation and discovery calls both reject the target projectPath.
            return make_json_resp(stale_result)

    mock_client = AsyncMock()
    mock_client.post.side_effect = smart_post
    transport._http = mock_client

    try:
        result_url = await autoopen._route(project)
        assert result_url == correct_url, f"expected {correct_url}, got {result_url}"
        assert norm not in cache._route_cache or cache._route_cache[norm] == correct_url
        print(f"  {P} stale cache detected, re-discovered correct IDE at {correct_url}\n")
    finally:
        settings.port_start = old_start
        settings.port_count = old_count
        reset()


# ── T12: _route raises RuntimeError when no IDE owns the project ──────────────
async def test_t12_route_no_ide_found():
    print("T12: _route raises RuntimeError when no IDE found")
    reset()
    project = _fake_path("orphan_project")

    old_start = settings.port_start
    old_count = settings.port_count
    settings.port_start = 9970
    settings.port_count = 2

    async def all_dead(target_url, **kw):
        raise httpx.ConnectError("refused", request=httpx.Request("POST", target_url))

    mock = AsyncMock()
    mock.post.side_effect = all_dead
    transport._http = mock

    try:
        try:
            await autoopen._route(project)
            pytest.fail("should have raised RuntimeError")
        except RuntimeError as e:
            assert "No JetBrains IDE found" in str(e), str(e)
            print(f"  {P} RuntimeError raised: 'No JetBrains IDE found'\n")
    finally:
        settings.port_start = old_start
        settings.port_count = old_count
        reset()


# Probe-test helper: shrink the probe timing so budget-related tests finish quickly.
@contextmanager
def probe_timing(budget, timeout, retry=0.01):
    saved = (
        settings.probe_budget_seconds,
        settings.probe_timeout_seconds,
        probe._PROBE_RETRY_SECONDS,
    )
    settings.probe_budget_seconds = budget
    settings.probe_timeout_seconds = timeout
    probe._PROBE_RETRY_SECONDS = retry
    try:
        yield
    finally:
        (
            settings.probe_budget_seconds,
            settings.probe_timeout_seconds,
            probe._PROBE_RETRY_SECONDS,
        ) = saved


@contextmanager
def warnings_logged():
    """Collect what the router logs at WARNING or above, as (level, message).

    A message logged at a level chosen at run time goes through log.log(), not through
    log.warning(), so watching the latter alone misses it: watching only that once let
    a message that was meant to be quiet pass for one.
    """
    logged = []

    def note(level, *message):
        if isinstance(level, int) and level >= logging.WARNING:
            logged.append((level, message[0] % message[1:] if len(message) > 1 else message[0]))

    with (
        patch.object(discover.log, "log", side_effect=note),
        patch.object(discover.log, "warning", side_effect=lambda *message: note(logging.WARNING, *message)),
    ):
        yield logged


# ── T25: _project_matches_at returns a three-state result ─────────────────────
async def test_t25_probe_states():
    print("T25: _project_matches_at returns a three-state result")
    reset()
    url = "http://127.0.0.1:9956/stream"
    norm = cache._norm(_fake_path("project_a"))
    State = probe.ProbeResult
    refused = httpx.ConnectError("refused", request=req(9956))
    stalled = httpx.ReadTimeout("stalled", request=req(9956))
    not_found = make_json_resp({}, status=404, url=url)
    cases = [  # (label, canned replies in order, expected state)
        ("connection refused", [refused], State.NOT_MATCHED),
        # An isError answer counts as a rejection only by what it says of the IDE's
        # open projects (T82); this is the IDE's own word that it has not the project.
        (
            "IDE rejects projectPath",
            [make_json_resp(REJECT_PROJECT, url=url)],
            State.NOT_MATCHED,
        ),
        (
            "restricted endpoint 401",
            [make_json_resp({}, status=401, url=url)],
            State.NOT_MATCHED,
        ),
        # 404 means "session expired": the router re-handshakes once and retries.
        (
            "HTTP 404 after session retry",
            [
                not_found,
                make_init_resp(session_id="s2", url=url),
                make_notif_resp(url=url),
                not_found,
            ],
            State.NOT_MATCHED,
        ),
        ("IDE accepts projectPath", [make_json_resp(MATCH_OK, url=url)], State.MATCHED),
        ("read timeout", [stalled], State.INDETERMINATE),
        ("HTTP 500", [make_json_resp({}, status=500, url=url)], State.INDETERMINATE),
        ("HTTP 503", [make_json_resp({}, status=503, url=url)], State.INDETERMINATE),
        ("HTTP 429", [make_json_resp({}, status=429, url=url)], State.INDETERMINATE),
    ]
    for label, replies, expected in cases:
        transport._session_ids[url] = "s1"  # a session is held: no handshake, one request per probe
        mock, box = make_mock(replies)
        transport._http = mock
        state = await discover._project_matches_at(url, norm)
        assert state is expected, f"{label}: expected {expected}, got {state}"
        assert box[0] == len(replies), f"{label}: expected {len(replies)} request(s), got {box[0]}"
        print(f"  {P} {label} -> {expected.name}")

    # An overloaded IDE goes from stalling to refusing connections or to not
    # accepting them in time. Once an attempt was inconclusive, that is still the
    # same overloaded IDE and not a port that turned out to be empty. The IDE's own
    # definite answer still ends the matter.
    connect_timeout = httpx.ConnectTimeout("no answer", request=req(9956))
    after_a_stall = [  # (label, canned replies in order, expected state)
        ("connection refused after a stall", [refused], State.INDETERMINATE),
        ("connect timeout after a stall", [connect_timeout], State.INDETERMINATE),
        (
            "IDE rejects projectPath after a stall",
            [make_json_resp(REJECT_PROJECT, url=url)],
            State.NOT_MATCHED,
        ),
        (
            "restricted endpoint 401 after a stall",
            [make_json_resp({}, status=401, url=url)],
            State.NOT_MATCHED,
        ),
    ]
    for label, replies, expected in after_a_stall:
        transport._session_ids[url] = "s1"
        mock, box = make_mock(replies)
        transport._http = mock
        state = await discover._project_matches_at(url, norm, inconclusive_before=True)
        assert state is expected, f"{label}: expected {expected}, got {state}"
        assert box[0] == len(replies), f"{label}: expected {len(replies)} request(s), got {box[0]}"
        print(f"  {P} {label} -> {expected.name}")

    # Without an earlier stall, a connection that is not made means an empty port,
    # with one exception: one that times out rather than being refused, on a port
    # the router holds a session with (as with this one, set above). Nothing on a
    # port refuses the connection at once everywhere but on Windows, where such a
    # port times out and so the timeout says nothing. An IDE that has quit leaves
    # a port that refuses, which is what lets a closed IDE be told from a busy one.
    for platform, expected in (
        ("darwin", State.INDETERMINATE),
        ("linux", State.INDETERMINATE),
        ("win32", State.NOT_MATCHED),
    ):
        transport._session_ids[url] = "s1"
        mock, box = make_mock([connect_timeout])
        transport._http = mock
        with patch.object(probe.sys, "platform", platform):
            state = await discover._project_matches_at(url, norm)
        assert state is expected, f"connect timeout on {platform}: expected {expected}, got {state}"
        assert box[0] == 1, f"one request expected, got {box[0]}"
        print(f"  {P} connect timeout on a port with a session ({platform}) -> {expected.name}")
    transport._session_ids[url] = "s1"
    mock, box = make_mock([refused])
    transport._http = mock
    state = await discover._project_matches_at(url, norm)
    assert state is State.NOT_MATCHED, f"a port that refuses is empty, got {state}"
    print(f"  {P} connection refused on a port with a session -> {State.NOT_MATCHED.name}")

    # The IDE accepts the connection and cuts it without answering: something is on
    # the port, and busy. No empty port does that, so this needs no earlier attempt
    # and no platform to go by. _post() retries a cut connection once, handshake
    # included, and a probe that goes on retrying is to warn of it once at the end
    # rather than on every attempt.
    cut = httpx.RemoteProtocolError(
        "Server disconnected without sending a response.", request=req(9956)
    )
    transport._session_ids[url] = "s1"
    mock, box = make_mock([cut, cut, cut])
    transport._http = mock
    with warnings_logged() as loud:
        state = await discover._project_matches_at(url, norm)
    assert state is State.INDETERMINATE, state
    # The request, then the handshake of the retry, which is cut as well: a handshake
    # that fails is not followed by the request it was for.
    assert box[0] == 2, f"one cut connection is one request and one retry, got {box[0]}"
    assert not loud, f"one attempt is no warning of its own: {loud}"
    print(f"  {P} IDE cuts the connection it accepted -> {State.INDETERMINATE.name}, quietly")
    print()


# ── T26: restricted endpoint (401) is logged at DEBUG, not WARNING ────────────
async def test_t26_restricted_endpoint_is_quiet():
    print("T26: restricted endpoint (401) is logged at DEBUG, not WARNING")
    reset()
    url = "http://127.0.0.1:9955/stream"
    norm = cache._norm(_fake_path("project_a"))
    # No cached session: the handshake gets a 401, which ends the attempt.
    mock, box = make_mock([make_json_resp({}, status=401, url=url)])
    transport._http = mock

    with patch.object(discover.log, "warning") as warn:
        state = await discover._project_matches_at(url, norm)
    assert state is probe.ProbeResult.NOT_MATCHED
    assert box[0] == 1, f"expected the handshake alone, got {box[0]} request(s)"
    assert not warn.called, f"unexpected warnings: {warn.call_args_list}"
    print(f"  {P} 401 on the handshake produced no WARNING, and nothing else was sent\n")


# ── T27: cached route survives a short IDE stall (retry within budget) ────────
async def test_t27_cached_route_survives_short_stall():
    print("T27: cached route survives a short IDE stall (retry within budget)")
    reset()
    url = "http://127.0.0.1:9954/stream"
    project = _fake_path("project_a")
    norm = cache._norm(project)
    cache._route_cache[norm] = url
    transport._session_ids[url] = "s1"

    # The stall takes the shape it takes on an overloaded IDE: it stops answering,
    # then refuses connections and stops accepting them in time, then answers.
    attempts = [
        httpx.ReadTimeout("stalled", request=req(9954)),
        httpx.ReadTimeout("stalled", request=req(9954)),
        httpx.ConnectError("refused", request=req(9954)),
        httpx.ConnectTimeout("no answer", request=req(9954)),
    ]
    mock, box = make_mock([*attempts, make_json_resp(MATCH_OK, url=url)])
    transport._http = mock

    # Every failed attempt is followed by exactly one pause; the success is not.
    sleeping = AsyncMock(side_effect=asyncio.sleep)
    with (
        probe_timing(budget=5.0, timeout=0.05),
        patch.object(discover.asyncio, "sleep", sleeping),
        patch.object(discover.log, "warning") as warn,
    ):
        result_url = await autoopen._route(project)
    assert result_url == url, f"expected {url}, got {result_url}"
    assert box[0] == 5, f"expected 4 failed probes + 1 success, got {box[0]}"
    assert sleeping.call_count == 4, f"one pause per failed attempt, got {sleeping.call_count}"
    assert cache._route_cache[norm] == url, "cached route must be kept"
    assert all(c.args[0] == url for c in mock.post.call_args_list), "probed other ports"
    assert not warn.called, f"recovered stall is not worth a warning: {warn.call_args_list}"
    print(f"  {P} 2 timeouts, a refused and an unanswered connection, then success:")
    print(f"  {P} routed to the cached IDE, no other port probed")
    print(f"  {P} one retry pause after each failure, none after the success")
    print(f"  {P} nothing logged at WARNING\n")


# ── T28: cached route survives an IDE that stays busy past the budget ─────────
async def test_t28_cached_route_survives_long_stall():
    print("T28: cached route survives an IDE that stays busy past the budget")
    reset()
    url = "http://127.0.0.1:9953/stream"
    project = _fake_path("project_a")
    norm = cache._norm(project)
    cache._route_cache[norm] = url
    transport._session_ids[url] = "s1"

    async def stalled(target_url, **kw):
        raise httpx.ReadTimeout("stalled", request=req(9953))

    mock = AsyncMock()
    mock.post.side_effect = stalled
    transport._http = mock

    with probe_timing(budget=0.3, timeout=0.05), patch.object(discover.log, "warning") as warn:
        started = time.monotonic()
        try:
            await autoopen._route(project)
            raise AssertionError("should have raised IdeBusyError")
        except probe.IdeBusyError as e:
            elapsed = time.monotonic() - started
            message = str(e)
    assert "cached route was kept" in message.lower(), message
    assert "busy" in message.lower(), message
    assert elapsed < 2.0, f"the budget should cap the wait, took {elapsed:.2f}s"
    assert mock.post.call_count >= 3, f"expected retries, got {mock.post.call_count}"
    assert all(c.args[0] == url for c in mock.post.call_args_list), "probed other ports"
    assert cache._route_cache[norm] == url, "a busy IDE must not evict the cached route"
    assert warn.call_count == 1, f"one summary warning expected: {warn.call_args_list}"
    print(f"  {P} IdeBusyError after {mock.post.call_count} stalled probes ({elapsed:.2f}s)")
    print(f"  {P} only the cached port was probed, cache entry kept")
    print(f"  {P} a single WARNING summarises the retries, none per attempt")

    # An attempt that uses up the rest of the budget is the last one: nothing is
    # left to wait for, so no pause follows it.
    real_sleep = asyncio.sleep
    sleeping = AsyncMock(side_effect=real_sleep)

    async def stalled_past_the_deadline(target_url, **kw):
        await real_sleep(0.08)  # longer than the whole budget below
        raise httpx.ReadTimeout("stalled", request=req(9953))

    mock = AsyncMock()
    mock.post.side_effect = stalled_past_the_deadline
    transport._http = mock

    with (
        probe_timing(budget=0.06, timeout=0.06, retry=1.0),
        patch.object(discover.asyncio, "sleep", sleeping),
        patch.object(discover.log, "warning") as warn,
    ):
        started = time.monotonic()
        try:
            await autoopen._route(project)
            raise AssertionError("should have raised IdeBusyError")
        except probe.IdeBusyError:
            elapsed = time.monotonic() - started
    assert mock.post.call_count == 1, f"expected a single attempt, got {mock.post.call_count}"
    assert not sleeping.called, f"paused after the budget ran out: {sleeping.call_args_list}"
    assert elapsed < 0.5, f"took {elapsed:.2f}s, the attempt alone takes about 0.08s"
    assert warn.call_count == 1, f"one summary warning expected: {warn.call_args_list}"
    print(f"  {P} an attempt that outlasts the budget is not followed by a retry pause")

    # An overloaded IDE stops answering and then refuses connections altogether, or
    # cuts them as soon as they are made, or cuts them from the first attempt on.
    # None of that is a port turning out to be empty: the cached route stays and no
    # other port is probed, which is what keeps a discovery, and whatever follows
    # from one, from starting.
    def overloading(stalls, then):
        """A post for ``_http``: ``stalls`` timeouts, then ``then`` ("cut"/"refused")."""
        left = [stalls]

        async def post(target_url, **kw):
            request = req(9953)
            if left[0] > 0:
                left[0] -= 1
                raise httpx.ReadTimeout("stalled", request=request)
            if then == "cut":
                raise httpx.RemoteProtocolError("cut", request=request)
            raise httpx.ConnectError("refused", request=request)

        return post

    for stalls, then, what in (
        (2, "refused", "stalls, then refused connections"),
        (2, "cut", "stalls, then cut connections"),
        (0, "cut", "cut connections from the first attempt on"),
    ):
        cache._route_cache[norm] = url
        mock = AsyncMock()
        mock.post.side_effect = overloading(stalls, then)
        transport._http = mock

        with probe_timing(budget=0.3, timeout=0.05), warnings_logged() as loud:
            try:
                await autoopen._route(project)
                raise AssertionError("should have raised IdeBusyError")
            except probe.IdeBusyError as e:
                message = str(e)
        assert "cached route was kept" in message.lower(), (what, message)
        # Retries went on past the first refused or cut connection.
        assert mock.post.call_count >= 4, (what, mock.post.call_count)
        assert all(c.args[0] == url for c in mock.post.call_args_list), (what, "probed other ports")
        assert cache._route_cache[norm] == url, (what, "an overloaded IDE must not evict the cached route")
        # One warning to sum it up, whichever way the IDE failed.
        assert len(loud) == 1 and "kept timing out or failing" in loud[0][1], (what, loud)
        print(f"  {P} {what}: still busy, the cached route kept, no other port probed")
    print(f"  {P} one warning sums it up, whichever way the IDE failed\n")


# ── T29: discovery stops at the first match instead of waiting out the budget ─
async def test_t29_discovery_stops_at_first_match():
    print("T29: discovery stops at the first match instead of waiting out the budget")
    reset()
    project = _fake_path("project_a")
    old_start = settings.port_start
    old_count = settings.port_count
    settings.port_start = 9951  # 9951 keeps stalling, 9952 has the project
    settings.port_count = 2
    match_url = "http://127.0.0.1:9952/stream"
    transport._session_ids[match_url] = "s1"

    async def smart_post(target_url, **kw):
        if target_url.endswith(":9951/stream"):
            raise httpx.ReadTimeout("stalled", request=req(9951))
        return make_json_resp(MATCH_OK, url=target_url)

    mock = AsyncMock()
    mock.post.side_effect = smart_post
    transport._http = mock

    with tempfile.TemporaryDirectory() as tmp:
        old_cache_path = settings.cache_path
        settings.cache_path = Path(tmp) / "cache.json"
        try:
            with probe_timing(budget=5.0, timeout=0.05):
                started = time.monotonic()
                result_url = await autoopen._route(project)
                elapsed = time.monotonic() - started
            assert result_url == match_url, f"expected {match_url}, got {result_url}"
            assert elapsed < 2.0, f"first match should end discovery early, took {elapsed:.2f}s"
            print(f"  {P} routed to the matching IDE after {elapsed * 1000:.0f}ms (budget 5s)\n")
        finally:
            settings.cache_path = old_cache_path
            settings.port_start = old_start
            settings.port_count = old_count
            reset()


# ── T30: discovery with only inconclusive probes raises IdeBusyError ──────────
async def test_t30_discovery_inconclusive_raises_busy():
    print("T30: discovery with only inconclusive probes raises IdeBusyError")
    reset()
    project = _fake_path("project_a")
    norm = cache._norm(project)
    old_start = settings.port_start
    old_count = settings.port_count
    settings.port_start = 9949  # 9949 is closed, 9950 keeps stalling
    settings.port_count = 2

    async def smart_post(target_url, **kw):
        if target_url.endswith(":9950/stream"):
            raise httpx.ReadTimeout("stalled", request=req(9950))
        raise httpx.ConnectError("refused", request=req(9949))

    mock = AsyncMock()
    mock.post.side_effect = smart_post
    transport._http = mock

    try:
        with probe_timing(budget=0.3, timeout=0.05):
            try:
                await autoopen._route(project)
                raise AssertionError("should have raised IdeBusyError")
            except probe.IdeBusyError as e:
                message = str(e)
        assert "No JetBrains IDE found" not in message, message
        assert ":9950/stream" in message, message
        assert ":9949/stream" not in message, "refused port is conclusive, not stalled"
        assert norm not in cache._route_cache
        print(f"  {P} IdeBusyError, not 'No IDE found'; only the stalled endpoint is named")

        # The same when the overloaded IDE goes on to refuse connections, or to cut
        # them, from the first attempt on included. Every port concluding that the
        # project is closed is what lets a caller act on it, so that must not be
        # concluded from an IDE that merely stopped answering.
        def overloading(stalls, then):
            """A post for ``_http``: 9950 stalls ``stalls`` times, then "cut"/"refused"."""
            left = [stalls]

            async def post(target_url, **kw):
                request = httpx.Request("POST", target_url)
                if target_url.endswith(":9950/stream"):
                    if left[0] > 0:
                        left[0] -= 1
                        raise httpx.ReadTimeout("stalled", request=request)
                    if then == "cut":
                        raise httpx.RemoteProtocolError("cut", request=request)
                raise httpx.ConnectError("refused", request=request)

            return post

        for stalls, then, what in (
            (2, "refused", "stalls, then refused connections"),
            (2, "cut", "stalls, then cut connections"),
            (0, "cut", "cut connections from the first attempt on"),
        ):
            mock = AsyncMock()
            mock.post.side_effect = overloading(stalls, then)
            transport._http = mock

            with probe_timing(budget=0.3, timeout=0.05):
                try:
                    await autoopen._route(project)
                    raise AssertionError("should have raised IdeBusyError")
                except probe.IdeBusyError as e:
                    message = str(e)
            assert "No JetBrains IDE found" not in message, (what, message)
            assert ":9950/stream" in message, (what, message)
            assert norm not in cache._route_cache, what
            print(f"  {P} {what}: IdeBusyError, not 'No IDE found'")
        print()
    finally:
        settings.port_start = old_start
        settings.port_count = old_count
        reset()


# ── T31: probes use their own timeout, handshake included ────────────────────
async def test_t31_probe_uses_probe_timeout():
    print("T31: probes use their own timeout, handshake included")
    reset()
    url = "http://127.0.0.1:9948/stream"
    norm = cache._norm(_fake_path("project_a"))
    # No cached session: initialize + initialized + get_repositories
    mock, box = make_mock([
        make_init_resp(session_id="s9", url=url),
        make_notif_resp(url=url),
        make_json_resp(MATCH_OK, url=url),
    ])
    transport._http = mock

    with probe_timing(budget=5.0, timeout=3.0):
        state = await discover._probe_project(url, norm)
    assert state is probe.ProbeResult.MATCHED
    assert box[0] == 3, f"expected handshake (2 requests) + probe, got {box[0]}"
    for call in mock.post.call_args_list:
        assert_read_timeout(call.kwargs["timeout"], 3.0)
    print(f"  {P} all 3 requests used the probe timeout, not the global read timeout")

    # A handshake that times out ends the attempt: the request after it would only
    # time out the same way, after waiting just as long again.
    reset()  # forget the session established above, so that the handshake runs again
    mock, box = make_mock([httpx.ReadTimeout("stalled", request=req(9948))])
    transport._http = mock
    with patch.object(discover.log, "warning") as warn:
        state = await discover._project_matches_at(url, norm)
    assert state is probe.ProbeResult.INDETERMINATE
    assert box[0] == 1, f"a stalled handshake must not be followed by a request, got {box[0]}"
    assert not warn.called, f"the retrying probe reports the spent budget once: {warn.call_args_list}"
    print(f"  {P} a handshake timeout is one request and leaves the probe inconclusive")

    # A connection that never opens on a port the router has not reached is a dead
    # port, not a busy IDE, whatever asks: one request, the usual answer, and no
    # warning. (A port it holds a session with is the other case, see T25.)
    transport._session_ids.clear()
    mock, box = make_mock([
        httpx.ConnectTimeout("no answer", request=req(9948)),
        httpx.ConnectTimeout("no answer", request=req(9948)),
    ])
    transport._http = mock
    with patch.object(discover.log, "warning") as warn:
        state = await discover._project_matches_at(url, norm)
        assert state is probe.ProbeResult.NOT_MATCHED
        assert box[0] == 1, f"a connect timeout must not be followed by a request, got {box[0]}"
        transport._session_ids.clear()
        with patch.object(transport.log, "log") as logged:
            try:
                await transport._post(url, "tools/list", {})  # not a probe: warnings are not held back
                raise AssertionError("should have raised TimeoutError")
            except TimeoutError as exc:
                assert isinstance(exc.__cause__, httpx.ConnectTimeout), exc.__cause__
    assert box[0] == 2, f"one request per call, got {box[0]}"
    assert not warn.called, f"a dead port is not worth a warning: {warn.call_args_list}"
    loud = [call for call in logged.call_args_list if call.args[0] >= logging.WARNING]
    assert not loud, f"a dead port is not worth a warning, logged: {loud}"
    print(f"  {P} a connect timeout is one request, counts as a dead port, and is not a warning")

    # tools/list goes to every candidate port, dead or alive: it waits no longer
    # than a probe.
    old_start = settings.port_start
    old_count = settings.port_count
    settings.port_start = 9948
    settings.port_count = 1
    transport._session_ids[url] = "s1"
    tool = {"name": "get_repositories", "inputSchema": {"type": "object"}}
    mock, box = make_mock([make_json_resp({"tools": [tool]}, url=url)])
    transport._http = mock
    try:
        with probe_timing(budget=5.0, timeout=3.0):
            tools = await server.handle_list_tools()
        assert [t.name for t in tools] == ["get_repositories"]
        assert box[0] == 1, f"expected one tools/list request, got {box[0]}"
        assert_read_timeout(mock.post.call_args.kwargs["timeout"], 3.0)

        # With the probe timeout disabled, tools/list goes by the global read timeout.
        mock, box = make_mock([make_json_resp({"tools": [tool]}, url=url)])
        transport._http = mock
        with probe_timing(budget=5.0, timeout=None):
            await server.handle_list_tools()
        assert_read_timeout(mock.post.call_args.kwargs["timeout"], settings.read_timeout_seconds)
    finally:
        settings.port_start = old_start
        settings.port_count = old_count
        reset()
    print(f"  {P} tools/list waits no longer than a probe, by the global read timeout if that is off\n")


# ── T14: timeout schema classification ───────────────────────────────────────
def test_t14_timeout_schema_classification():
    print("T14: timeout schema classification")
    safe_schema = {
        "type": "object",
        "properties": {"timeout": {"type": "integer", "description": "Timeout in milliseconds"}},
    }
    ambiguous_schema = {
        "type": "object",
        "properties": {"timeout": {"type": "integer", "description": "Retry timeout count"}},
    }
    no_timeout_schema = {"type": "object", "properties": {"projectPath": {"type": "string"}}}

    assert transport._has_millisecond_timeout(safe_schema) is True
    assert transport._has_millisecond_timeout(ambiguous_schema) is False
    assert transport._has_millisecond_timeout(no_timeout_schema) is None
    print(f"  {P} detects millisecond, ambiguous, and absent timeout schemas\n")


# ── T15: tool list records timeout semantics without schema pollution ────────
async def test_t15_tool_list_records_timeout_semantics():
    print("T15: tool list records timeout semantics without schema pollution")
    reset()
    old_start = settings.port_start
    old_count = settings.port_count
    settings.port_start = 9969
    settings.port_count = 1
    tool_schema = {
        "type": "object",
        "properties": {"timeout": {"type": "integer", "description": "Timeout in milliseconds"}},
    }
    plain_schema = {"type": "object", "properties": {"projectPath": {"type": "string"}}}

    async def listed(*tools):
        """The list the router makes of an IDE's ``tools/list`` that holds ``tools``."""
        reset()
        mock, _ = make_mock([*init_seq(), make_json_resp({"tools": list(tools)})])
        transport._http = mock
        return await server.handle_list_tools()

    def as_sent(tool):
        """What a tool becomes on the wire, fields that are unset left out."""
        return tool.model_dump(mode="json", by_alias=True, exclude_none=True)

    try:
        tools = await listed({"name": "execute_run_configuration", "inputSchema": tool_schema})
        assert transport._timeout_is_ms.get("execute_run_configuration") is True, transport._timeout_is_ms
        assert tools[0].input_schema == tool_schema
        assert list(tools[0].input_schema["properties"]) == ["timeout"]
        print(f"  {P} records millisecond timeout and leaves IDE schema unchanged")

        # A definition reaches the client as the IDE gave it, not cut down to three
        # fields: without annotations a client cannot tell which tools it may run in
        # parallel.
        definition = {
            "name": "get_symbol_info",
            "description": "Symbol info at a position",
            "inputSchema": plain_schema,
            "title": "Symbol Info",
            "annotations": {
                "title": "Look up a symbol",
                "readOnlyHint": True,
                "idempotentHint": True,
            },
            "outputSchema": {
                "type": "object",
                "properties": {"symbol": {"type": "string"}},
                "required": ["symbol"],
            },
            "_meta": {"origin": "test"},
        }
        tools = await listed(definition, {**definition, "name": "search_symbol"})
        assert [tool.name for tool in tools] == ["get_symbol_info", "search_symbol"]
        assert as_sent(tools[0]) == definition, as_sent(tools[0])
        print(f"  {P} passes a tool's definition on with annotations and outputSchema")

        # The same through the SDK's handler, which is what answers the client. It
        # asks the router for the list afresh, so the IDE is asked again.
        reset()
        mock, _ = make_mock([*init_seq(), make_json_resp({"tools": [definition]})])
        transport._http = mock
        response = await server._on_list_tools(_ctx(), None)
        assert [as_sent(tool) for tool in response.tools] == [definition]
        print(f"  {P} the list the SDK returns keeps those fields too")

        # What upstream has always done for a tool that comes without a schema.
        tools = await listed({"name": "bare_tool"})
        assert as_sent(tools[0]) == {
            "name": "bare_tool",
            "description": "",
            "inputSchema": {"type": "object", "properties": {}},
        }, as_sent(tools[0])
        print(f"  {P} a tool without an inputSchema still gets an empty one")

        # A field the router cannot read must not cost the whole tool, whichever
        # field it is: the tool goes on with name, description and inputSchema.
        untoward = "Its annotations are not the hints the protocol defines"
        for broken, description in (
            (
                {
                    "name": "odd_tool",
                    "description": untoward,
                    "inputSchema": plain_schema,
                    "annotations": "read-only",
                    "outputSchema": "not a schema",
                },
                untoward,
            ),
            ({"name": "odd_tool", "description": 7, "inputSchema": plain_schema}, ""),
        ):
            with patch.object(transport.log, "warning") as warned:
                tools = await listed(broken)
            assert as_sent(tools[0]) == {
                "name": "odd_tool",
                "description": description,
                "inputSchema": plain_schema,
            }, as_sent(tools[0])
            assert warned.call_count == 1 and "odd_tool" in warned.call_args.args[1], (
                warned.call_args_list
            )
        print(f"  {P} a definition that does not read as a tool is cut down to three fields")
    finally:
        settings.port_start = old_start
        settings.port_count = old_count
        reset()
    print()


# ── T16: existing tool timeout drives router read timeout ───────────────────
async def test_t16_tool_timeout_drives_router_timeout():
    print("T16: existing tool timeout drives router read timeout")
    reset()
    url = "http://127.0.0.1:9968/stream"
    transport._session_ids[url] = "s1"
    transport._timeout_is_ms["execute_run_configuration"] = True
    old_route = autoopen._resolve_route
    calls = []

    async def fake_route(_project_path):
        return url, None

    async def smart_post(target_url, **kw):
        calls.append((target_url, kw))
        return make_tool_resp(url=target_url)

    mock = AsyncMock()
    mock.post.side_effect = smart_post
    transport._http = mock
    autoopen._resolve_route = fake_route

    try:
        await server.handle_call_tool(
            "execute_run_configuration",
            {"projectPath": _fake_path("project_a"), "timeout": 120000},
        )
        sent_args = calls[0][1]["json"]["params"]["arguments"]
        assert sent_args["timeout"] == 120000
        assert_read_timeout(calls[0][1]["timeout"], 125.0)
        print(f"  {P} tool timeout forwarded and router read timeout includes grace\n")
    finally:
        autoopen._resolve_route = old_route
        reset()


# ── T17: ambiguous timeout keeps default router timeout ──────────────────────
async def test_t17_ambiguous_timeout_uses_default():
    print("T17: ambiguous timeout keeps default router timeout")
    reset()
    url = "http://127.0.0.1:9967/stream"
    transport._session_ids[url] = "s1"
    transport._timeout_is_ms["future_tool"] = False
    old_route = autoopen._resolve_route
    calls = []

    async def fake_route(_project_path):
        return url, None

    async def smart_post(target_url, **kw):
        calls.append((target_url, kw))
        return make_tool_resp(url=target_url)

    mock = AsyncMock()
    mock.post.side_effect = smart_post
    transport._http = mock
    autoopen._resolve_route = fake_route

    try:
        await server.handle_call_tool(
            "future_tool",
            {"projectPath": _fake_path("project_a"), "timeout": 120000},
        )
        assert_read_timeout(calls[0][1]["timeout"], settings.read_timeout_seconds)
        print(f"  {P} ambiguous timeout did not override router default\n")
    finally:
        autoopen._resolve_route = old_route
        reset()


# ── T18: zero tool timeout disables router read timeout ──────────────────────
async def test_t18_zero_tool_timeout():
    print("T18: zero tool timeout disables router read timeout")
    reset()
    url = "http://127.0.0.1:9966/stream"
    transport._session_ids[url] = "s1"
    transport._timeout_is_ms["execute_run_configuration"] = True
    old_route = autoopen._resolve_route
    calls = []

    async def fake_route(_project_path):
        return url, None

    async def smart_post(target_url, **kw):
        calls.append((target_url, kw))
        return make_tool_resp(url=target_url)

    mock = AsyncMock()
    mock.post.side_effect = smart_post
    transport._http = mock
    autoopen._resolve_route = fake_route

    try:
        await server.handle_call_tool(
            "execute_run_configuration",
            {"projectPath": _fake_path("project_a"), "timeout": 0},
        )
        sent_args = calls[0][1]["json"]["params"]["arguments"]
        assert sent_args["timeout"] == 0
        assert_read_timeout(calls[0][1]["timeout"], None)
        print(f"  {P} timeout=0 forwarded and router read timeout disabled\n")
    finally:
        autoopen._resolve_route = old_route
        reset()


# Call helper: route one call to a stubbed IDE that replies with ``ide_result``.
async def routed_call(ide_result, args=None):
    url = "http://127.0.0.1:9965/stream"
    transport._session_ids[url] = "s1"
    old_route = autoopen._resolve_route

    async def fake_route(_project_path):
        return url, None

    async def smart_post(target_url, **kw):
        return make_json_resp(ide_result, url=target_url)

    mock = AsyncMock()
    mock.post.side_effect = smart_post
    transport._http = mock
    autoopen._resolve_route = fake_route

    try:
        return await server.handle_call_tool(
            "some_tool", args or {"projectPath": _fake_path("project_a")}
        )
    finally:
        autoopen._resolve_route = old_route


# ── T20: IDE isError=true reaches the client as isError=true ──────────────────
async def test_t20_iserror_passthrough():
    print("T20: IDE isError=true reaches the client as isError=true")
    reset()
    error_text = "Tool `no_such_tool` not found"
    result = await routed_call({"isError": True, "content": [{"type": "text", "text": error_text}]})
    assert isinstance(result, types.CallToolResult), type(result)
    assert result.is_error is True, "IDE error must not be reported as success"
    assert result.content[0].text == error_text
    print(f"  {P} isError=True forwarded together with the IDE's error text")

    result = await routed_call({"content": [{"type": "text", "text": "ok"}]})
    assert result.is_error is False
    assert result.structured_content is None
    print(f"  {P} result without isError / structuredContent stays a plain success\n")


# ── T21: structuredContent passed through unchanged ───────────────────────────
async def test_t21_structured_content_passthrough():
    print("T21: structuredContent passed through unchanged")
    reset()
    structured = {"projects": [{"path": _fake_path("project_a")}]}
    result = await routed_call({
        "content": [{"type": "text", "text": json.dumps(structured)}],
        "structuredContent": structured,
    })
    assert result.structured_content == structured
    assert json.loads(result.content[0].text) == structured
    print(f"  {P} structuredContent returned as-is next to the untouched text block\n")


# ── T22: resource content blocks become EmbeddedResource ─────────────────────
async def test_t22_embedded_resource_block():
    print("T22: resource content blocks become EmbeddedResource")
    reset()
    blob = {"uri": "file:///path/to/report.txt", "mimeType": "text/plain", "text": "hello"}
    result = await routed_call({
        "content": [
            {"type": "text", "text": "see attached"},
            {"type": "resource", "resource": blob},
        ],
    })
    assert result.content == [
        types.TextContent(type="text", text="see attached"),
        types.EmbeddedResource(type="resource", resource=blob),
    ]
    assert isinstance(result.content[1], types.EmbeddedResource)
    print(f"  {P} text + resource blocks both kept as typed content, in order\n")


# ── T23: unrecognised content blocks keep the raw-JSON fallback ──────────────
async def test_t23_unknown_block_falls_back_to_json():
    print("T23: unrecognised content blocks keep the raw-JSON fallback")
    reset()
    # A block of a type the SDK does not know (audio is one it knows, see T93).
    ide_result = {"content": [{"type": "hologram", "data": "AAAA", "mimeType": "model/x-hologram"}]}
    result = await routed_call(ide_result)
    assert len(result.content) == 1 and result.content[0].type == "text"
    assert json.loads(result.content[0].text) == ide_result
    print(f"  {P} unknown block type wrapped as JSON text instead of dropped\n")


# ── T24: SDK-wrapped handler delivers isError and structuredContent ───────────
async def test_t24_sdk_handler_reports_iserror():
    print("T24: SDK-wrapped handler delivers isError and structuredContent")
    reset()
    old_start = settings.port_start
    old_count = settings.port_count
    settings.port_start = 9964
    settings.port_count = 1
    tool_schema = {"type": "object", "properties": {"projectPath": {"type": "string"}}}
    ide_result = {
        "isError": True,
        "content": [{"type": "text", "text": "Tool `missing_tool` not found"}],
    }

    async def smart_post(target_url, **kw):
        rpc = kw["json"]
        if rpc["method"] == "tools/list":
            return make_json_resp(
                {"tools": [{"name": "missing_tool", "inputSchema": tool_schema}]},
                url=target_url,
            )
        if rpc["method"] == "tools/call" and rpc["params"]["name"] == "get_repositories":
            return make_json_resp(
                {"isError": False, "structuredContent": {"roots": []}}, url=target_url
            )
        if rpc["method"] == "initialize":
            return make_init_resp(url=target_url)
        if rpc["method"] == "notifications/initialized":
            return make_notif_resp(url=target_url)
        # the forwarded tool call
        return make_json_resp(ide_result, url=target_url)

    mock = AsyncMock()
    mock.post.side_effect = smart_post
    transport._http = mock

    try:
        response = await server._on_call_tool(
            _ctx(),
            types.CallToolRequestParams(
                name="missing_tool",
                arguments={"projectPath": _fake_path("project_a")},
            ),
        )
        assert response.is_error is True, "client must see the IDE failure"
        assert response.content[0].text == "Tool `missing_tool` not found"
        print(f"  {P} CallToolRequest answered with isError=True and the IDE's text")

        # A failure of the router's own reaches the client the same way: raised by
        # the router, it is still answered with isError set and the message as its
        # text, not as a protocol error. The 1.x SDK did this around the handler;
        # the adapter does it now.
        message = f"No JetBrains IDE found for project: {_fake_path('project_a')}"
        with patch.object(server, "handle_call_tool", AsyncMock(side_effect=RuntimeError(message))):
            response = await server._on_call_tool(
                _ctx(), types.CallToolRequestParams(name="get_repositories", arguments={})
            )
        assert response.is_error is True and response.content[0].text == message, response
        print(f"  {P} raised by the router itself: isError=True with its message, not a protocol error\n")
    finally:
        settings.port_start = old_start
        settings.port_count = old_count
        reset()


# Deny-tools helper. What one IDE offers; the middle and the last are real tool names.
IDE_TOOLS = [
    {"name": "get_file_text_by_path", "inputSchema": {"type": "object"}},
    {"name": "execute_tool", "inputSchema": {"type": "object"}},
    {"name": "get_repositories", "inputSchema": {"type": "object"}},
]


def cache_config(tmp, **settings):
    """A config file with ``settings`` on top of cache paths inside ``tmp``.

    The cache paths go into the config on purpose. NO_ENV unsets the variables that
    would point them at the scratch directory, and a test that routes or lists tools
    would otherwise write the real files. Port auto-discovery is off unless ``settings``
    say otherwise: on, it would read the IDE configuration of this machine, and the
    tests that go by a port range expect it off (open_settings() switches it on for
    a configuration directory of its own).
    """
    return write_config(
        Path(tmp) / "config.json",
        {
            "cachePath": str(Path(tmp) / "cache.json"),
            "toolsCachePath": str(Path(tmp) / "tools.json"),
            "autoDiscoverPorts": False,
            **settings,
        },
    )


def deny_config(tmp, *names):
    """cache_config() denying ``names``."""
    return cache_config(tmp, denyTools=list(names))


@contextmanager
def stub_ide(tools):
    """A single IDE on port 9963 that offers ``tools`` and owns whatever project is asked.

    Yields the mocked HTTP client, which records every request the router sends. Enter
    it after ``settings_from``, which reloads the settings and with them the port range.
    """
    old_start, old_count = settings.port_start, settings.port_count
    settings.port_start, settings.port_count = 9963, 1
    reset()
    transport._session_ids["http://127.0.0.1:9963/stream"] = "s1"  # no handshake needed

    async def smart_post(target_url, **kw):
        rpc = kw["json"]
        if rpc["method"] == "tools/list":
            return make_json_resp({"tools": tools}, url=target_url)
        if rpc["params"].get("name") == "get_repositories":
            return make_json_resp(
                {"isError": False, "structuredContent": {"roots": []}}, url=target_url
            )
        return make_json_resp({"content": [{"type": "text", "text": "ok"}]}, url=target_url)

    mock = AsyncMock()
    mock.post.side_effect = smart_post
    transport._http = mock
    try:
        yield mock
    finally:
        settings.port_start, settings.port_count = old_start, old_count
        reset()


# ── T53: denyTools is read from the config file or the environment ───────────
def test_t53_deny_tools_setting():
    print("T53: denyTools is read from the config file or JBMCP_DENY_TOOLS")
    with tempfile.TemporaryDirectory() as tmp:
        config = Path(tmp) / "config.json"

        with settings_from(_NO_CONFIG, **NO_ENV):
            assert settings.deny_tools == frozenset(), settings.deny_tools
            print(f"  {P} off by default: nothing is kept from the client")

        write_config(config, {"denyTools": ["execute_tool", "run_configuration", "execute_tool"]})
        with settings_from(config, **NO_ENV) as problems:
            assert problems == [], problems
            assert settings.deny_tools == frozenset({"execute_tool", "run_configuration"})
            print(f"  {P} config file: a list of names; duplicates collapse")

        write_config(config, {"denyTools": []})
        with settings_from(config, **NO_ENV) as problems:
            assert problems == [] and settings.deny_tools == frozenset()
            print(f"  {P} an empty list keeps nothing back, like the default")

        write_config(config, {"denyTools": ["run_configuration"]})
        with settings_from(
            config, **(NO_ENV | {"JBMCP_DENY_TOOLS": "execute_tool, get_repositories ,"})
        ):
            assert settings.deny_tools == frozenset({"execute_tool", "get_repositories"})
            print(f"  {P} JBMCP_DENY_TOOLS: comma-separated, and it overrides the file")

        for bad in ("execute_tool", {"name": "execute_tool"}, ["execute_tool", ""], ["x", 7]):
            write_config(config, {"denyTools": bad})
            with settings_from(config, **NO_ENV) as problems:
                assert settings.deny_tools == frozenset(), (bad, settings.deny_tools)
                assert len(problems) == 1 and "'denyTools'" in problems[0], (bad, problems)
                print(f"  {P} denyTools={bad!r}: reported and ignored, nothing kept back")
    print()


# ── T54: denied tools are left out of the tool list ──────────────────────────
async def test_t54_denied_tools_are_left_out_of_the_list():
    print("T54: denied tools are left out of the tool list")
    with tempfile.TemporaryDirectory() as tmp:
        config = deny_config(tmp, "execute_tool")
        with settings_from(config, **NO_ENV), stub_ide(IDE_TOOLS) as mock:
            names = [tool.name for tool in await server.handle_list_tools()]
            assert names == ["get_file_text_by_path", "get_repositories"], names
            probed = {call.args[0] for call in mock.post.call_args_list}
            assert probed == {"http://127.0.0.1:9963/stream"}, probed
            print(f"  {P} execute_tool is gone; the other two are still offered")

        with settings_from(cache_config(tmp), **NO_ENV), stub_ide(IDE_TOOLS):
            names = [tool.name for tool in await server.handle_list_tools()]
            assert names == [tool["name"] for tool in IDE_TOOLS], names
            print(f"  {P} without denyTools, the same IDE's list comes through complete\n")


# ── T55: a call to a denied tool is refused before any routing ───────────────
async def test_t55_denied_tool_call_is_refused_without_routing():
    print("T55: a call to a denied tool is refused before any routing")
    with tempfile.TemporaryDirectory() as tmp:
        config = deny_config(tmp, "execute_tool")
        with settings_from(config, **NO_ENV), stub_ide(IDE_TOOLS) as mock:
            result = await server.handle_call_tool(
                "execute_tool", {"projectPath": _fake_path("project_a"), "command": "make"}
            )
            assert isinstance(result, types.CallToolResult), type(result)
            assert result.is_error is True, "the client must see the refusal as an error"
            assert "execute_tool" in result.content[0].text, result.content[0].text
            assert "denyTools" in result.content[0].text, result.content[0].text
            assert not mock.post.called, "a refused call must not reach an IDE or probe"
            assert not cache._route_cache, "a refused call must not route or cache anything"
            print(f"  {P} isError=True naming the tool and the setting")
            print(f"  {P} no HTTP request sent: nothing probed, nothing routed\n")


# ── T56: routing still works when the probing tool itself is denied ───────────
async def test_t56_probes_survive_denying_the_probe_tool():
    print("T56: routing still works when the probing tool itself is denied")
    with tempfile.TemporaryDirectory() as tmp:
        config = deny_config(tmp, "get_repositories")
        with settings_from(config, **NO_ENV), stub_ide(IDE_TOOLS):
            project = _fake_path("project_a")
            # Discovery asks the IDE through get_repositories; that must keep working.
            url = await autoopen._route(project)
            assert url == "http://127.0.0.1:9963/stream", url
            assert cache._norm(project) in cache._route_cache

            result = await server.handle_call_tool("get_file_text_by_path", {"projectPath": project})
            assert result.is_error is False and result.content[0].text == "ok"

            refused = await server.handle_call_tool("get_repositories", {"projectPath": project})
            assert refused.is_error is True, "the client still cannot call it"
            names = [tool.name for tool in await server.handle_list_tools()]
            assert "get_repositories" not in names, names
            print(f"  {P} the router's own probes are not subject to denyTools")
            print(f"  {P} other tools route as usual; the client cannot call the probe tool\n")


# ── T57: through the SDK, a denied tool is neither listed nor callable ────────
async def test_t57_sdk_handler_refuses_denied_tool():
    print("T57: through the SDK, a denied tool is neither listed nor callable")
    with tempfile.TemporaryDirectory() as tmp:
        config = deny_config(tmp, "execute_tool")
        with settings_from(config, **NO_ENV), stub_ide(IDE_TOOLS) as mock:
            listed = await server._on_list_tools(_ctx(), None)
            assert [tool.name for tool in listed.tools] == [
                "get_file_text_by_path",
                "get_repositories",
            ]

            response = await server._on_call_tool(
                _ctx(),
                types.CallToolRequestParams(
                    name="execute_tool",
                    arguments={"projectPath": _fake_path("project_a")},
                ),
            )
            assert response.is_error is True, "the client must see the refusal as an error"
            assert "execute_tool" in response.content[0].text

            forwarded = [
                call.kwargs["json"]["params"]["name"]
                for call in mock.post.call_args_list
                if call.kwargs["json"]["method"] == "tools/call"
            ]
            assert forwarded == [], f"tools/call requests reached the IDE: {forwarded}"
            print(f"  {P} tools/list leaves it out; tools/call answers isError=True")
            print(f"  {P} no tools/call for the denied tool reaches any IDE\n")


# Auto-open helpers: recent projects in a fake JetBrains configuration directory, and
# an IDE that is off until the router starts it.
OPEN_COMMAND = ["open", "-g", "-na", "/path/to/GoLand.app/Contents/MacOS/goland", "--args"]
REJECT_PROJECT = {  # what an IDE answers that does not have the project open
    "isError": True,
    "content": [{"type": "text", "text": "`projectPath` doesn't correspond to any open project."}],
}


def recent_config(root, name, projects=(), raw=""):
    """Create <root>/<name>/options/recentProjects.xml listing ``projects``.

    ``projects`` are ``(path, activation timestamp)`` pairs, the timestamp in
    milliseconds or None for an entry that records none. ``raw`` goes inside the list
    verbatim, for entries this does not spell out. Returns the IDE's configuration
    directory, as ide_config() does.
    """
    options_dir = Path(root) / name / "options"
    options_dir.mkdir(parents=True, exist_ok=True)
    entries = "".join(
        f"<entry key={quoteattr(str(path))}>\n<value>\n"
        '<RecentProjectMetaInfo frameTitle="x" opened="true">\n'
        + ("" if stamp is None else f'<option name="activationTimestamp" value="{stamp}" />\n')
        + "</RecentProjectMetaInfo>\n</value>\n</entry>\n"
        for path, stamp in projects
    )
    (options_dir / "recentProjects.xml").write_text(
        "<application>\n  <component name=\"RecentProjectsManager\">\n"
        '    <option name="additionalInfo">\n      <map>\n'
        + entries + raw
        + "      </map>\n    </option>\n  </component>\n</application>\n",
        encoding="utf-8",
    )
    return options_dir.parent


def open_settings(root, tmp, **changes):
    """Settings that let the router start IDEs, with every file it writes inside ``tmp``.

    ``root`` is the IDEs' configuration directory and ``tmp`` holds the config file,
    the caches and the project directories. ``changes`` replace the defaults given
    here: GoLand may be started, port discovery is on, and the project counts as
    ready as soon as the IDE has it open.
    """
    settings = {
        "autoOpen": True,
        "openCommands": {"GoLand": OPEN_COMMAND},
        "autoDiscoverPorts": True,
        "jetbrainsConfigDir": str(root),
        "openTimeout": 3,
        "openSettleSeconds": 0,
        **changes,
    }
    return settings_from(cache_config(tmp, **settings), **NO_ENV)


def _timing_module(name):
    """The module that owns the timing constant given by name."""
    return probe if name == "_PROBE_RETRY_SECONDS" else autoopen


@contextmanager
def open_timing(**values):
    """Change the router's timing constants for the duration of the block."""
    saved = {name: getattr(_timing_module(name), name) for name in values}
    for name, value in values.items():
        setattr(_timing_module(name), name, value)
    try:
        yield
    finally:
        for name, value in saved.items():
            setattr(_timing_module(name), name, value)


async def finish_background():
    """Let the tasks the router started in the background run to their end."""
    while server._background:
        await asyncio.gather(*list(server._background))


class StartableIde:
    """An IDE that is off until the router starts it, then owns ``project`` on ``port``.

    ``start`` is what the router gets in place of _launch_ide(): it notes what it was
    started with and switches the IDE on, after ``on_start`` has run. ``on_probe`` runs
    once, on the first request to another port after the start (the handshake of a
    probe included), for an IDE that changes while loading. ``loading`` is what the IDE's first probes after the start come
    to, "timeout" or "reject". With ``opens`` off it never does open the project,
    and with ``"stall"`` it answers no probe at all, as a busy IDE does. ``reply`` is
    its answer to the tool the router forwards.
    """

    def __init__(
        self,
        port,
        project,
        tools=(),
        loading=(),
        opens=True,
        on_start=None,
        on_probe=None,
        reply=None,
    ):
        self.port = port
        self.project = project  # the project root, a resolved path
        self.tools = list(tools)
        self.loading = list(loading)
        self.opens = opens
        self.on_start = on_start
        self.on_probe = on_probe
        self.running = False
        self.launches = []  # (IDE, project root) it was started with
        self.requests = []  # (URL, JSON-RPC request) it was sent
        self.reply = reply if reply is not None else {"content": [{"type": "text", "text": "ok"}]}

    def start(self, product, project_root):
        self.launches.append((product, project_root))
        if self.on_start is not None:
            self.on_start()
        self.running = True

    async def post(self, target_url, **kw):
        rpc = kw["json"]
        self.requests.append((target_url, rpc))
        if not (self.running and target_url == f"http://127.0.0.1:{self.port}/stream"):
            if self.running and self.on_probe is not None:
                self.on_probe()
                self.on_probe = None
            raise httpx.ConnectError("refused", request=httpx.Request("POST", target_url))
        if rpc["method"] == "initialize":
            return make_init_resp(url=target_url)
        if rpc["method"] == "notifications/initialized":
            return make_notif_resp(url=target_url)
        if rpc["method"] == "tools/list":
            return make_json_resp({"tools": self.tools}, url=target_url)
        assert rpc["method"] == "tools/call", rpc
        if rpc["params"]["name"] == "get_repositories":
            if self.opens == "stall":
                raise httpx.ReadTimeout("frozen", request=httpx.Request("POST", target_url))
            if self.loading:
                if self.loading.pop(0) == "timeout":
                    raise httpx.ReadTimeout("still loading", request=httpx.Request("POST", target_url))
                return make_json_resp(REJECT_PROJECT, url=target_url)
            # Like a real IDE, the project and anything inside it are accepted.
            asked = Path(rpc["params"]["arguments"].get("projectPath", self.project))
            if not self.opens or not asked.is_relative_to(self.project):
                return make_json_resp(REJECT_PROJECT, url=target_url)
            return make_json_resp(MATCH_OK, url=target_url)
        return make_json_resp(self.reply, url=target_url)


@contextmanager
def started_ide(ide):
    """Send the router's requests to ``ide``, and give it ``ide.start`` for _launch_ide."""
    reset()
    mock = AsyncMock()
    mock.post.side_effect = ide.post
    transport._http = mock
    with patch.object(autoopen, "_launch_ide", ide.start):
        yield ide
    reset()


def service_project(tmp):
    """A project directory with a package inside it, under ``tmp``.

    The path is resolved, because the router resolves what it is given and what the
    IDEs recorded, and macOS keeps its temporary directories behind a symlink.
    """
    projects = Path(tmp).resolve() / "projects"
    (projects / "svc" / "pkg").mkdir(parents=True)
    return projects / "svc"


# ── T58: autoOpen settings are validated, and the environment still wins ──────
def test_t58_open_settings():
    print("T58: autoOpen settings are validated, and the environment still wins over the file")
    with tempfile.TemporaryDirectory() as tmp:
        config = Path(tmp) / "config.json"
        commands = {"GoLand": [*OPEN_COMMAND, "{project}"], "PyCharm": ["/path/to/pycharm.sh"]}
        projects = {_fake_path("svc"): "PyCharm", str(Path(tmp).resolve()): "GoLand"}
        write_config(config, {
            "autoOpen": True,
            "openCommands": commands,
            "ideForProject": projects,
            "openTimeout": 30,
            "openSettleSeconds": 0,  # off: no wait once the IDE has the project
            "toolsCachePath": str(Path(tmp) / "tools.json"),
        })
        with settings_from(config, **NO_ENV) as problems:
            assert problems == [], problems
            assert settings.auto_open is True
            assert settings.open_commands == {
                "GoLand": (*OPEN_COMMAND, "{project}"),
                "PyCharm": ("/path/to/pycharm.sh",),
            }
            assert settings.ide_for_project == projects
            assert settings.open_timeout_seconds == 30.0
            assert settings.open_settle_seconds is None
            assert settings.tools_cache_path == Path(tmp) / "tools.json"
            print(f"  {P} the file gives the commands, the IDE per project, and the timings")

        env = NO_ENV | {
            "JBMCP_AUTO_OPEN": "on",
            "JBMCP_OPEN_TIMEOUT": "12.5",
            "JBMCP_OPEN_SETTLE_SECONDS": "none",
            "JBMCP_TOOLS_CACHE": str(Path(tmp) / "elsewhere.json"),
        }
        with settings_from(config, **env):
            assert settings.auto_open is True
            assert settings.open_timeout_seconds == 12.5
            assert settings.open_settle_seconds is None
            assert settings.tools_cache_path == Path(tmp) / "elsewhere.json"
            assert settings.open_commands and settings.ide_for_project, "the file still gives these"
            print(f"  {P} JBMCP_AUTO_OPEN, JBMCP_OPEN_TIMEOUT, JBMCP_OPEN_SETTLE_SECONDS and")
            print(f"  {P}   JBMCP_TOOLS_CACHE win over the file")

        # It is a real switch: the false spellings turn it off where the file has it on.
        for off in ("0", "false", "NO", " Off "):
            with settings_from(config, **(NO_ENV | {"JBMCP_AUTO_OPEN": off})):
                assert settings.auto_open is False, off
                assert settings.open_commands, "the rest of the file still applies"
        print(f"  {P} JBMCP_AUTO_OPEN=0, false, no or off turns it off although the file has it on")

        # An invalid value is reported and ignored, and costs only its own setting.
        for bad, expected in (
            ({"openCommands": ["open"]}, "'openCommands' must be an object"),
            ({"openCommands": {"Goland": ["open"]}}, "unknown IDE 'Goland'"),
            ({"openCommands": {"GoLand": "open"}}, "'openCommands'['GoLand']"),
            ({"openCommands": {"GoLand": []}}, "'openCommands'['GoLand']"),
            ({"openCommands": {"GoLand": ["open", 7]}}, "'openCommands'['GoLand']"),
            ({"ideForProject": ["GoLand"]}, "'ideForProject' must be an object"),
            ({"ideForProject": {"": "GoLand"}}, "'ideForProject'['']"),
            ({"ideForProject": {_fake_path("svc"): "Goland"}}, "must name a known IDE"),
            ({"autoOpen": "yes"}, "'autoOpen'"),
            ({"openTimeout": 0}, "'openTimeout'"),
            ({"openSettleSeconds": "3"}, "'openSettleSeconds'"),
            ({"toolsCachePath": None}, "'toolsCachePath'"),
        ):
            write_config(config, bad)
            with settings_from(config, **NO_ENV) as problems:
                assert len(problems) == 1 and expected in problems[0], (bad, problems)
                assert settings.open_commands == {} and settings.ide_for_project == {}, bad
                assert settings.auto_open is False and settings.open_timeout_seconds == 150.0, bad
        print(f"  {P} an unknown IDE, or a malformed command or mapping, is reported, not fatal")

        # An invalid environment variable still stops the router.
        for name, value in (
            ("JBMCP_OPEN_TIMEOUT", "soon"),
            ("JBMCP_OPEN_SETTLE_SECONDS", "later"),
            ("JBMCP_AUTO_OPEN", "maybe"),
        ):
            try:
                with settings_from(_NO_CONFIG, **(NO_ENV | {name: value})):
                    raise AssertionError(f"{name}={value!r} must stop the router")
            except ValueError as exc:
                assert name in str(exc), exc
        print(f"  {P} JBMCP_OPEN_TIMEOUT=soon, JBMCP_OPEN_SETTLE_SECONDS=later and")
        print(f"  {P}   JBMCP_AUTO_OPEN=maybe still raise\n")


# ── T59: recent projects are read from the IDEs' configuration ───────────────
def test_t59_recent_projects_are_read_from_the_ide_configs():
    print("T59: recent projects are read from the IDEs' configuration")
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "home"
        projects = Path(tmp).resolve() / "projects"
        one = home / "work" / "one"
        unstamped = home / "work" / "unstamped"
        two = projects / "two"
        for directory in (one, unstamped, two):
            directory.mkdir(parents=True)
        root = Path(tmp) / "config"
        recent_config(root, "GoLand2026.3", [
            ("$USER_HOME$/work/one", 500),
            (two, 700),  # outside the home directory: recorded as the plain path it is
            (projects / "gone", 900),  # no longer on disk
            ("$USER_HOME$/work/unstamped", None),
        ], raw=(
            # The IDE's own entry, and a project hidden from its welcome screen.
            '<entry key="$APPLICATION_CONFIG_DIR$/light-edit"><value>'
            '<RecentProjectMetaInfo><option name="activationTimestamp" value="950" />'
            "</RecentProjectMetaInfo></value></entry>"
            f"<entry key={quoteattr(str(one))}><value>"
            '<RecentProjectMetaInfo hidden="true">'
            '<option name="activationTimestamp" value="990" />'
            "</RecentProjectMetaInfo></value></entry>"
        ))
        recent_config(root, "GoLand2025.1", [("$USER_HOME$/work/one", 800)])
        recent_config(root, "WebStorm2026.3", [("$USER_HOME$/work/one", 100)])
        ide_config(root, "IntelliJIdea2026.3", enableMcpServer="true")  # no recent projects at all
        (root / "Rider2026.3" / "options").mkdir(parents=True)
        (root / "Rider2026.3" / "options" / "recentProjects.xml").write_text(
            "<application>", encoding="utf-8"
        )  # damaged

        with settings_with_discovery(root), patch.object(recent_projects.Path, "home", return_value=home):
            found = sorted((r.product, r.path, r.activated) for r in recent_projects._recent_projects())
            # The rule for a key, on its own: a key that is no project gives None, not a
            # path that happens to be missing.
            expand = recent_projects._expand_recent_project_path
            assert expand("$USER_HOME$/work/one") == home / "work" / "one"
            assert expand(str(projects)) == projects
            assert expand("$APPLICATION_CONFIG_DIR$/light-edit") is None
            assert expand("$PROJECT_DIR$/modules/core") is None
            # A key can be written with backslashes: they separate, but none of them leads.
            windows_key = r"$USER_HOME$\work\one"
            expected = (home / "work" / "one") if sys.platform == "win32" else home / "work\\one"
            assert expand(windows_key) == expected, expand(windows_key)
        assert found == sorted([
            ("GoLand", one.resolve(), 800),  # the newer stamp of its two versions
            ("GoLand", two.resolve(), 700),
            ("GoLand", unstamped.resolve(), 0),
            ("WebStorm", one.resolve(), 100),
        ]), found
        print(f"  {P} $USER_HOME$ is expanded; other macros, hidden entries and vanished")
        print(f"  {P}   projects are left out; a damaged file costs only its own entries")
        print(f"  {P} every version of every IDE counts, as do a project outside the home")
        print(f"  {P}   directory and one without a timestamp\n")


# ── T60: a path inside a project is taken to the project ─────────────────────
def test_t60_project_root_is_found_for_a_path_inside_it():
    print("T60: a path inside a project is taken to the project, by its deepest recorded root")
    with tempfile.TemporaryDirectory() as tmp:
        projects = Path(tmp).resolve() / "projects"
        svc = projects / "svc"
        inner = svc / "pkg" / "inner"
        inner.mkdir(parents=True)
        (projects / "other").mkdir()
        root = Path(tmp) / "config"
        recent_config(root, "GoLand2026.3", [(svc, 10)])
        recent_config(root, "IntelliJIdea2026.3", [(svc, 20), (projects, 30)])  # the folder above too
        recent_config(root, "WebStorm2026.3", [(projects / "other", 40)])

        with settings_with_discovery(root):
            for path in (svc, svc / "pkg", inner):
                found = recent_projects._recent_projects_for(path)
                assert [(r.product, r.path) for r in found] == [
                    ("GoLand", svc), ("IntelliJIdea", svc)
                ], (path, found)
            print(f"  {P} the project and every path inside it give its root and the IDEs that")
            print(f"  {P}   opened it; a root above it that also contains it does not")

            found = recent_projects._recent_projects_for(projects)  # a project other projects sit in
            assert [(r.product, r.path) for r in found] == [("IntelliJIdea", projects)], found
            assert recent_projects._recent_projects_for(Path(tmp).resolve()) == []  # above every root
            found = recent_projects._recent_projects_for(projects / "other" / "pkg" / "x")  # not on disk
            assert [(r.product, r.path) for r in found] == [("WebStorm", projects / "other")], found
            print(f"  {P} whichever recorded root contains the path and lies deepest is the project")

            assert recent_projects._recent_projects_for(Path(tmp).resolve() / "elsewhere") == []
            print(f"  {P} a path in no recorded project is nobody's\n")


# ── T61: the IDE to open a project with is chosen ────────────────────────────
async def test_t61_ide_to_open_with_is_chosen():
    print("T61: the IDE to open a project with: configured, else running, else most recently used")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve() / "config"
        svc = Path(tmp).resolve() / "svc"
        svc.mkdir()
        goland = recent_projects._RecentProject(svc, "GoLand", 100)
        webstorm = recent_projects._RecentProject(svc, "WebStorm", 200)

        def answering(*products):
            """A stand-in for _ide_reachable on which exactly ``products`` answer."""
            async def reachable(product):
                return product in products
            return AsyncMock(side_effect=reachable)

        config = cache_config(tmp, jetbrainsConfigDir=str(root))
        with settings_from(config, **NO_ENV):
            with patch.object(autoopen, "_ide_reachable", answering()) as probe:
                assert await autoopen._choose_ide([webstorm], svc) == "WebStorm"
                assert not probe.called, "one candidate: nothing is asked"
                assert await autoopen._choose_ide([goland, webstorm], svc) == "WebStorm"
                print(f"  {P} neither running: the IDE that used the project most recently")
            with patch.object(autoopen, "_ide_reachable", answering("GoLand")):
                assert await autoopen._choose_ide([goland, webstorm], svc) == "GoLand"
                print(f"  {P} one running: it is chosen over the IDE that used the project later")
            with patch.object(autoopen, "_ide_reachable", answering("GoLand", "WebStorm")):
                assert await autoopen._choose_ide([goland, webstorm], svc) == "WebStorm"
                print(f"  {P} both running: the IDE that used the project most recently")

            # For real: an IDE is running when its MCP server answers a handshake.
            ide_config(root, "GoLand2026.3", enableMcpServer="true")
            with started_ide(StartableIde(64422, svc)) as ide:
                assert await autoopen._ide_reachable("GoLand") is False
                ide.running = True
                assert await autoopen._ide_reachable("GoLand") is True
            print(f"  {P} running means: the IDE's MCP server answers on one of its ports")

        config = cache_config(tmp, jetbrainsConfigDir=str(root), ideForProject={str(svc): "PyCharm"})
        with settings_from(config, **NO_ENV), patch.object(autoopen, "_ide_reachable", answering()) as probe:
            assert await autoopen._choose_ide([goland, webstorm], svc) == "PyCharm"
            assert not probe.called, "ideForProject decides without asking any IDE"
            print(f"  {P} ideForProject names the IDE for the project\n")


# ── T62: a closed project is opened by starting the IDE that opened it before ─
async def test_t62_closed_project_is_opened_by_starting_its_ide():
    print("T62: a project an IDE opened before is opened again by starting that IDE")
    with tempfile.TemporaryDirectory() as tmp:
        svc = service_project(tmp)
        root = Path(tmp) / "config"
        ide_config(root, "GoLand2026.3", enableMcpServer="true")
        recent_config(root, "GoLand2026.3", [(svc, 10)])
        url = "http://127.0.0.1:64422/stream"  # GoLand's port; the only one discovery finds to probe
        ide = StartableIde(64422, svc, tools=IDE_TOOLS, reply={
            "content": [{"type": "text", "text": '{"ok":true}'}],  # JSON, as many IDE tools answer
            "structuredContent": {"roots": []},
        })
        inside = svc / "pkg"

        with open_settings(root, tmp) as problems, started_ide(ide):
            assert problems == [], problems
            result = await server.handle_call_tool("get_file_text_by_path", {"projectPath": str(inside)})
            await finish_background()

            assert ide.launches == [("GoLand", svc)], ide.launches
            print(f"  {P} GoLand was started once, with the project root and not the directory asked for")
            assert isinstance(result, types.CallToolResult)
            assert result.is_error is False and len(result.content) == 2, result
            assert result.content[0].text == '{"ok":true}' and result.structured_content == {"roots": []}
            assert "GoLand" in result.content[1].text and "indexing" in result.content[1].text, result
            print(f"  {P} the IDE's blocks and structuredContent came through as they were")
            print(f"  {P}   with a note of its own appended: just opened, may still be indexing")
            forwarded = [
                rpc["params"]["arguments"] for _, rpc in ide.requests
                if rpc["method"] == "tools/call" and rpc["params"]["name"] == "get_file_text_by_path"
            ]
            assert [args["projectPath"] for args in forwarded] == [str(inside)], forwarded
            assert {target for target, _ in ide.requests} == {url}, "only the IDE's own port was asked"
            assert cache._route_cache[cache._norm(str(inside))] == url
            assert read_cache(Path(tmp) / "cache.json") == {cache._norm(str(inside)): url}
            print(f"  {P} the call went on to the IDE with the path asked for; the route is kept")

            # The next call finds the route; nothing is started again and nothing is noted.
            result = await server.handle_call_tool("get_file_text_by_path", {"projectPath": str(inside)})
            assert result.is_error is False and len(result.content) == 1, result
            assert ide.launches == [("GoLand", svc)]
            assert autoopen._opening == {}, "the opening is forgotten once it is over"
            print(f"  {P} the next call is routed by the cache, with no second start and no note")

        # The default port range does not reach GoLand. A project GoLand has open is
        # still routed to, and that is no reason to start it.
        ide = StartableIde(64422, svc, tools=IDE_TOOLS)
        with open_settings(root, tmp, autoDiscoverPorts=False), started_ide(ide):
            ide.running = True
            result = await server.handle_call_tool("get_file_text_by_path", {"projectPath": str(svc)})
            assert ide.launches == [] and len(result.content) == 1, (ide.launches, result)
            assert cache._route_cache[cache._norm(str(svc))] == url
            asked = {target for target, _ in ide.requests}
            assert "http://127.0.0.1:64342/stream" in asked, "the default range was scanned first"
            print(f"  {P} an IDE that has the project open on a port the range misses: routed, not started\n")


# ── T63: the wait is not ended by a still-loading IDE ────────────────────────
async def test_t63_opening_waits_out_a_still_loading_ide():
    print("T63: the wait for a started IDE is not ended by its timeouts or its rejections")
    with tempfile.TemporaryDirectory() as tmp:
        svc = service_project(tmp)
        root = Path(tmp) / "config"
        recent_config(root, "GoLand2026.3", [(svc, 10)])
        # While it loads, the IDE first stalls, then says it has not got the project.
        loading = ["timeout", "reject", "timeout", "reject"]
        ide = StartableIde(64422, svc, tools=IDE_TOOLS, loading=loading)
        with open_settings(root, tmp, openSettleSeconds=0.2), started_ide(ide), open_timing(
            _OPEN_POLL_SECONDS=0.01
        ):
            started = time.monotonic()
            assert await autoopen._resolve_route(str(svc)) == ("http://127.0.0.1:64422/stream", "GoLand")
            assert ide.launches == [("GoLand", svc)], "one start, however many probes went badly"
            assert time.monotonic() - started >= 0.2, "the settle time comes before the route is given"
            print(f"  {P} two timeouts and two rejections later the project is routed; one start")
            print(f"  {P}   and openSettleSeconds were waited after the IDE had the project\n")


# ── T64: a started IDE that lands on another port is still found ─────────────
async def test_t64_opening_follows_the_ide_to_a_moved_port():
    print("T64: a started IDE that lands on another port is still found")
    with tempfile.TemporaryDirectory() as tmp:
        svc = service_project(tmp)
        root = Path(tmp) / "config"
        recent_config(root, "GoLand2026.3", [(svc, 10)])

        def moves_away():
            # Finding its default port taken, the IDE took another and wrote it down.
            ide_config(root, "GoLand2026.3", enableMcpServer="true", mcpServerPort="64500")

        ide = StartableIde(64500, svc, tools=IDE_TOOLS, on_probe=moves_away)
        with open_settings(root, tmp), started_ide(ide), open_timing(
            _OPEN_POLL_SECONDS=0.01, _OPEN_PORT_REREAD_SECONDS=0.01
        ):
            assert ports._ports_of_ide("GoLand") == [64422]
            assert await autoopen._resolve_route(str(svc)) == ("http://127.0.0.1:64500/stream", "GoLand")
            assert ide.launches == [("GoLand", svc)]
            assert ports._ports_of_ide("GoLand") == [64422, 64500]
            print(f"  {P} the IDE's settings are read again while waiting: it was found on 64500\n")


# ── T65: an IDE that does not open the project is reported, and started once ─
async def test_t65_opening_that_does_not_happen_is_reported_once():
    print("T65: an IDE that does not open the project is reported, and started only once")
    with tempfile.TemporaryDirectory() as tmp:
        svc = service_project(tmp)
        root = Path(tmp) / "config"
        recent_config(root, "GoLand2026.3", [(svc, 10)])
        ide = StartableIde(64422, svc, tools=IDE_TOOLS, opens=False)
        with open_settings(root, tmp, openTimeout=0.3), started_ide(ide), open_timing(
            _OPEN_POLL_SECONDS=0.01
        ):
            results = await asyncio.gather(
                server.handle_call_tool("get_file_text_by_path", {"projectPath": str(svc)}),
                server.handle_call_tool("get_file_text_by_path", {"projectPath": str(svc / "pkg")}),
                return_exceptions=True,
            )
            await asyncio.sleep(0)
            assert all(isinstance(result, autoopen.IdeOpenError) for result in results), results
            for error in results:
                message = str(error)
                assert "GoLand" in message and str(svc) in message, message
                assert "0.3s" in message and "dialog" in message, message
            print(f"  {P} both callers get the error: which IDE, which project, how long, what to look at")
            assert ide.launches == [("GoLand", svc)], "concurrent callers share one opening"
            assert autoopen._opening == {} and not cache._route_cache
            print(f"  {P} started once for two concurrent calls; nothing is routed or kept")

            # Once the IDE that was started has the project, a retry is routed to it.
            ide.opens = True
            result = await server.handle_call_tool("get_file_text_by_path", {"projectPath": str(svc)})
            assert result.is_error is False and len(result.content) == 1, result
            assert ide.launches == [("GoLand", svc)], "the IDE that is running is used, not started again"
            assert cache._route_cache[cache._norm(str(svc))] == "http://127.0.0.1:64422/stream"
            print(f"  {P} once that IDE has the project, a retry is routed to it, with no second start\n")


# ── T66: with autoOpen off nothing is started, and the error names the IDE ────
async def test_t66_closed_project_is_not_opened_unless_asked():
    print("T66: with autoOpen off nothing is started, and the error says which IDE opened it")
    with tempfile.TemporaryDirectory() as tmp:
        svc = service_project(tmp)
        root = Path(tmp) / "config"
        recent_config(root, "GoLand2026.3", [(svc, 10)])
        recent_config(root, "WebStorm2026.3", [(svc, 20)])
        with open_settings(root, tmp, autoOpen=False), started_ide(StartableIde(64422, svc)) as ide:
            try:
                await autoopen._route(str(svc))
                raise AssertionError("should have raised RuntimeError")
            except RuntimeError as error:
                message = str(error)
            assert "No JetBrains IDE found" in message, message
            assert "last opened in WebStorm" in message, message
            assert ide.launches == []
            print(f"  {P} the usual error, plus the IDE that used the project most recently")
            print(f"  {P} nothing was started")

        # An IDE that is merely busy is not taken for a closed project either.
        stalled = StartableIde(64422, svc, opens="stall")
        with open_settings(root, tmp, probeBudget=0.2), started_ide(stalled):
            stalled.running = True
            try:
                await autoopen._route(str(svc))
                raise AssertionError("should have raised IdeBusyError")
            except probe.IdeBusyError as error:
                message = str(error)
            assert "kept timing out or failing" in message, message
            assert stalled.launches == []
            print(f"  {P} an IDE that keeps timing out is not taken for a closed project:")
            print(f"  {P}   the busy error as before, and nothing was started")

        # The same when discovery never came near the busy IDE. With the default port
        # range its port is not among the candidates, so only the check made before
        # starting an IDE can tell that it is busy; WebStorm used the project last.
        stalled = StartableIde(64542, svc, opens="stall")
        commands = {"GoLand": OPEN_COMMAND, "WebStorm": OPEN_COMMAND}
        with open_settings(
            root, tmp, autoDiscoverPorts=False, probeBudget=0.2, openCommands=commands
        ), started_ide(stalled):
            stalled.running = True
            try:
                await autoopen._route(str(svc))
                raise AssertionError("should have raised IdeBusyError")
            except probe.IdeBusyError as error:
                message = str(error)
            assert "WebStorm was not started" in message, message
            assert ":64542/stream" in message, message
            assert stalled.launches == [], "a busy IDE may have the project open"
            assert not cache._route_cache, "nothing was routed"
            print(f"  {P} a busy IDE on a port outside the scanned range is not started either")

        # An overloaded IDE goes from stalling to dropping connections, or drops them
        # from the first probe on. It is the same busy IDE, and one that may well have
        # the project open: taken for a closed one, it would be started again by every
        # call made to it.
        def stalls_then_drops(ide, stalls, then):
            """``ide``'s post: each probe of its own port stalled ``stalls`` times, then ``then``."""
            left = [stalls]
            real_post = ide.post
            own_url = f"http://127.0.0.1:{ide.port}/stream"

            async def post(target_url, **kw):
                rpc = kw["json"]
                if (
                    target_url == own_url
                    and rpc["method"] == "tools/call"
                    and rpc["params"].get("name") == "get_repositories"
                ):
                    request = httpx.Request("POST", target_url)
                    if left[0] > 0:
                        left[0] -= 1
                        raise httpx.ReadTimeout("frozen", request=request)
                    if then == "cut":  # accepted, then closed without a word
                        raise httpx.RemoteProtocolError("cut", request=request)
                    raise httpx.ConnectError("refused", request=request)
                return await real_post(target_url, **kw)

            return post

        ways = (  # (stalls first, how it goes on, how to say it)
            (2, "refused", "stalls and then drops connections"),
            (0, "cut", "cuts connections from the first probe on"),
        )

        def probes_made():
            calls = transport._http.post.call_args_list
            return [
                c for c in calls
                if c.kwargs["json"].get("params", {}).get("name") == "get_repositories"
            ]

        overloaded = StartableIde(64422, svc)
        with (
            open_settings(root, tmp, probeBudget=0.3),
            started_ide(overloaded),
            open_timing(_PROBE_RETRY_SECONDS=0.01),  # the timeouts come at once: fit many in
        ):
            overloaded.running = True  # it has the project open all along
            for stalls, then, what in ways:
                transport._http.post.side_effect = stalls_then_drops(overloaded, stalls, then)
                try:
                    await autoopen._route(str(svc))
                    raise AssertionError("should have raised IdeBusyError")
                except probe.IdeBusyError as error:
                    message = str(error)
                assert ":64422/stream" in message, (what, message)
                assert "kept timing out or failing" in message, (what, message)
                assert overloaded.launches == [], (what, "an overloaded IDE has the project open")
                assert not cache._route_cache, (what, "nothing was routed")
                print(f"  {P} an IDE that {what}: not started either ({len(probes_made())} probes)")
            # Probing went on past the first dropped connection, not back to the first.
            assert len(probes_made()) >= 4, f"probing stopped at the dropped connections: {len(probes_made())}"

        # The same when only the check made before starting an IDE can tell.
        overloaded = StartableIde(64542, svc)
        commands = {"GoLand": OPEN_COMMAND, "WebStorm": OPEN_COMMAND}
        with (
            open_settings(root, tmp, autoDiscoverPorts=False, probeBudget=0.3, openCommands=commands),
            started_ide(overloaded),
        ):
            overloaded.running = True
            for stalls, then, what in ways:
                transport._http.post.side_effect = stalls_then_drops(overloaded, stalls, then)
                try:
                    await autoopen._route(str(svc))
                    raise AssertionError("should have raised IdeBusyError")
                except probe.IdeBusyError as error:
                    message = str(error)
                assert "WebStorm was not started" in message, (what, message)
                assert ":64542/stream" in message, (what, message)
                assert overloaded.launches == [], what
                print(f"  {P} an IDE that {what}: the same on a port outside the scanned range")
        print()


# ── T67: a project no IDE has opened is not opened ───────────────────────────
async def test_t67_project_no_ide_knows_is_not_opened():
    print("T67: a project no IDE has opened gets the plain error, and nothing is started")
    with tempfile.TemporaryDirectory() as tmp:
        fresh = service_project(tmp).parent / "fresh"
        fresh.mkdir()
        lapsed = fresh.parent / "lapsed"  # opened before, but hidden from the welcome screen
        lapsed.mkdir()
        root = Path(tmp) / "config"
        recent_config(root, "GoLand2026.3", [], raw=(
            f"<entry key={quoteattr(str(lapsed))}><value>"
            '<RecentProjectMetaInfo hidden="true">'
            '<option name="activationTimestamp" value="10" />'
            "</RecentProjectMetaInfo></value></entry>"
        ))
        with open_settings(root, tmp), started_ide(StartableIde(64422, fresh)) as ide:
            for path in (fresh, lapsed, fresh / "nope"):
                try:
                    await autoopen._route(str(path))
                    raise AssertionError(f"should have raised RuntimeError for {path}")
                except RuntimeError as error:
                    message = str(error)
                assert "No JetBrains IDE found" in message, message
                assert "recent project lists" not in message, message
            assert ide.launches == []
            print(f"  {P} a never-opened project, a hidden entry and a path that does not exist:")
            print(f"  {P}   the error as it has always been, and nothing was started\n")


# ── T68: when the IDE is not started, the error says why ─────────────────────
async def test_t68_why_nothing_was_started_is_spelled_out():
    print("T68: when the IDE is not started, the error says why")
    with tempfile.TemporaryDirectory() as tmp:
        svc = service_project(tmp)
        root = Path(tmp) / "config"
        recent_config(root, "GoLand2026.3", [(svc, 10)])
        ide = StartableIde(64422, svc)

        with open_settings(root, tmp, openCommands={}), started_ide(ide):
            try:
                await autoopen._route(str(svc))
                raise AssertionError("should have raised RuntimeError")
            except RuntimeError as error:
                message = str(error)
            assert "GoLand" in message and "openCommands has no command for it" in message, message
            assert "ideForProject" in message, message
            assert ide.launches == []
            print(f"  {P} no command for the IDE: said so, with the two ways to give it one")

        ide_config(root, "GoLand2026.3", enableMcpServer="false")
        with open_settings(root, tmp), started_ide(ide):
            try:
                await autoopen._route(str(svc))
                raise AssertionError("should have raised RuntimeError")
            except RuntimeError as error:
                message = str(error)
            assert "GoLand" in message and "MCP server is switched off" in message, message
            assert ide.launches == []
            print(f"  {P} the IDE's MCP server switched off: said so, and it was not started for nothing")

        # ideForProject sends the project to another IDE, which needs its own command.
        pycharm = StartableIde(64462, svc, tools=IDE_TOOLS)
        ide_config(root, "GoLand2026.3", enableMcpServer="true")
        with open_settings(root, tmp, ideForProject={str(svc): "PyCharm"}), started_ide(pycharm):
            try:
                await autoopen._resolve_route(str(svc))
                raise AssertionError("should have raised RuntimeError")
            except RuntimeError as error:
                message = str(error)
            assert "PyCharm" in message and "openCommands has no command for it" in message, message
            assert pycharm.launches == []
            print(f"  {P} an IDE named by ideForProject is held to the same rule")

        commands = {"GoLand": OPEN_COMMAND, "PyCharm": ["/path/to/pycharm.sh", "{project}", "--flag"]}
        with open_settings(root, tmp, ideForProject={str(svc): "PyCharm"}, openCommands=commands):
            with started_ide(pycharm):
                assert await autoopen._resolve_route(str(svc)) == (
                    "http://127.0.0.1:64462/stream", "PyCharm"
                )
                assert pycharm.launches == [("PyCharm", svc)]
                print(f"  {P} with a command, that IDE is the one started\n")


# ── T69: with no IDE running, the last tool list stands in ───────────────────
async def test_t69_tool_list_survives_no_ide_running():
    print("T69: with no IDE running, the last tool list stands in")
    with tempfile.TemporaryDirectory() as tmp:
        tools_file = Path(tmp) / "tools.json"
        timed = {  # its timeout is in milliseconds, which the router is to remember
            "name": "execute_run_configuration",
            "inputSchema": {
                "type": "object",
                "properties": {"timeout": {"type": "integer", "description": "Timeout in milliseconds"}},
            },
        }
        listed = [*IDE_TOOLS, timed]
        expected = ["get_file_text_by_path", "get_repositories", "execute_run_configuration"]
        config = cache_config(tmp, denyTools=["execute_tool"])

        async def refused(target_url, **kw):
            raise httpx.ConnectError("refused", request=httpx.Request("POST", target_url))

        def nothing_answers():
            mock = AsyncMock()
            mock.post.side_effect = refused
            transport._http = mock

        async def listing():
            return [tool.name for tool in await server.handle_list_tools()]

        with settings_from(config, **NO_ENV):
            with stub_ide(listed):
                assert await listing() == expected
            kept = json.loads(tools_file.read_text(encoding="utf-8"))["tools"]
            assert [tool["name"] for tool in kept] == [tool["name"] for tool in listed], kept
            print(f"  {P} a listing keeps the complete union, not only what denyTools lets through")

            # Keeping the list waits for the file's lock away from the event loop.
            held = threading.Event()

            def hold_the_lock():
                with cache._exclusive_lock(cache._lock_path_for(tools_file)):
                    held.set()
                    time.sleep(0.5)

            gaps = []  # time between two turns of a task that only sleeps

            async def heartbeat():
                last = time.monotonic()
                while True:
                    await asyncio.sleep(0.01)
                    now = time.monotonic()
                    gaps.append(now - last)
                    last = now

            with stub_ide(listed):
                holder = threading.Thread(target=hold_the_lock)
                holder.start()
                beat = asyncio.ensure_future(heartbeat())
                try:
                    await asyncio.to_thread(held.wait, 10)
                    started = time.monotonic()
                    assert await listing() == expected
                    waited = time.monotonic() - started
                finally:
                    beat.cancel()
                    holder.join(timeout=10)
            assert waited > 0.3, f"keeping the list should have waited for the lock, took {waited:.2f}s"
            assert len(gaps) > 20, f"the heartbeat barely ran: {len(gaps)} beats in {waited:.2f}s"
            assert max(gaps) < waited / 2, (
                f"the event loop stood still for {max(gaps):.2f}s while the lock was held"
            )
            print(f"  {P} while another process holds the lock, the router keeps serving ({len(gaps)} beats)")

            # No IDE answers: none is running yet, or one is being started.
            nothing_answers()
            reset()  # as a router that has just started knows no tool's timeout semantics
            assert await listing() == expected
            read_timeout = transport._resolve_tool_read_timeout("execute_run_configuration", {"timeout": 1000})
            assert read_timeout == 6.0, read_timeout  # the second, plus the grace
            assert tools_file.exists(), "a listing with nothing to go on does not throw the list away"
            print(f"  {P} the kept list is returned, less execute_tool; timeouts are taken from it")

        # A tool denied since the list was kept is left out the same way.
        write_config(config, {
            "cachePath": str(Path(tmp) / "cache.json"),
            "toolsCachePath": str(tools_file),
            "denyTools": ["execute_tool", "get_repositories", "execute_run_configuration"],
        })
        with settings_from(config, **NO_ENV):
            nothing_answers()
            assert await listing() == ["get_file_text_by_path"]
            print(f"  {P} a tool denied after the list was kept is left out as well")

        # Nothing usable to fall back on: the error there has always been.
        with settings_from(config, **NO_ENV):
            nothing_answers()
            tools_file.unlink()
            for gone in (
                None,
                "{not json",
                '[{"name": "fine", "inputSchema": {"type": "object"}}]',  # no object around it
                '{"tools": "none"}',
                '{"tools": []}',
            ):
                if gone is not None:
                    tools_file.write_text(gone, encoding="utf-8")
                try:
                    await listing()
                    raise AssertionError(f"should have raised RuntimeError for {gone!r}")
                except RuntimeError as error:
                    message = str(error)
                assert message.startswith("No JetBrains IDE found."), message
                assert "Start an IDE with MCP server enabled." in message, message
            print(f"  {P} with no kept list, or a damaged or empty one: the usual error")

            # A tool needs a name and a schema; each of the other entries lacks one or is no tool at all.
            tools_file.write_text(
                '{"tools": [7, {"name": "ok"}, {"name": ["x"]}, '
                '{"name": "fine", "inputSchema": {"type": "object"}}]}',
                encoding="utf-8",
            )
            assert await listing() == ["fine"]
            print(f"  {P} an entry that does not read as a tool costs only itself\n")


# ── T70: the client is told when a started IDE changes the tool list ─────────
class _Session:
    """What the router needs of an MCP session: a record of what it is told."""

    def __init__(self):
        self.told = []

    async def send_tool_list_changed(self):
        self.told.append("tools/list_changed")


def _ctx(session=None):
    """The least an SDK request context carries for the router: the client's session."""
    return SimpleNamespace(session=session)


async def test_t70_client_is_told_when_the_tool_list_changes():
    print("T70: the client is told to fetch the tools again when a started IDE changes the list")
    assert cli._initialization_options().capabilities.tools.list_changed is True, (
        "the client must be told it may get such notices"
    )
    print(f"  {P} the server declares tools.listChanged when it initialises")
    with tempfile.TemporaryDirectory() as tmp:
        svc = service_project(tmp)
        root = Path(tmp) / "config"
        recent_config(root, "GoLand2026.3", [(svc, 10)])
        ide = StartableIde(64422, svc, tools=IDE_TOOLS)
        session = _Session()
        with open_settings(root, tmp), started_ide(ide):
            result = await server.handle_call_tool(
                "get_file_text_by_path", {"projectPath": str(svc)}, session=session
            )
            assert result.is_error is False, result
            assert session.told == [], "the result does not wait for the announcement"
            await finish_background()
            assert session.told == ["tools/list_changed"], session.told
            assert server._listed_tools == {tool["name"] for tool in IDE_TOOLS}
            print(f"  {P} after the IDE was started: one tools/list_changed, sent in the background")

            # The client has that list now: there is nothing to tell it.
            await server._announce_tools_if_changed(session)
            assert session.told == ["tools/list_changed"], session.told
            print(f"  {P} a list the client already has is not announced again")

            # The session handed in is the one told: it goes where the call hands it,
            # and to no other session.
            ide.tools = [*IDE_TOOLS, {"name": "get_run_context", "inputSchema": {"type": "object"}}]
            other = _Session()
            await server._announce_tools_if_changed(session)
            assert session.told == ["tools/list_changed"] * 2, session.told
            assert other.told == [], "the session of another request was told instead"
            print(f"  {P} the session handed in is the one told")

            # Outside a request there is no session to tell, so no notice goes out. The
            # list is taken afresh all the same: _open_project_tool() answers by what the
            # router offers now, and a list left as it was would have it answer wrong.
            ide.tools = [*ide.tools, {"name": "get_file_problems", "inputSchema": {"type": "object"}}]
            await server._announce_tools_if_changed(None)
            assert session.told == ["tools/list_changed"] * 2, session.told
            assert server._listed_tools == {tool["name"] for tool in ide.tools}, server._listed_tools
            print(f"  {P} without a session nothing is announced, but the list is taken afresh all the same\n")


# ── T71: the IDE is started by its command, with the project as one argument ─
async def test_t71_ide_is_started_by_its_command():
    print("T71: the IDE is started by its configured command, with the project as one argument")
    with tempfile.TemporaryDirectory() as tmp:
        svc = Path(tmp).resolve() / "svc"
        svc.mkdir()
        commands = {
            "GoLand": OPEN_COMMAND,
            "PyCharm": ["/path/to/pycharm.sh", "{project}", "--flag"],
        }
        with settings_from(cache_config(tmp, openCommands=commands), **NO_ENV):
            # The project replaces {project} where that stands, and otherwise goes last.
            assert autoopen._launch_command("GoLand", svc) == [*OPEN_COMMAND, str(svc)]
            assert autoopen._launch_command("PyCharm", svc) == ["/path/to/pycharm.sh", str(svc), "--flag"]
            print(f"  {P} the project goes last, or in place of the argument {{project}}")

        # For real, with a Python standing in for the IDE: it exits 0 only if the
        # argument it was given is the project root.
        check = f"import sys; raise SystemExit(0 if sys.argv[1] == {str(svc)!r} else 3)"
        for command in ([sys.executable, "-c", check], [sys.executable, "-c", check, "{project}", "--flag"]):
            with settings_from(cache_config(tmp, openCommands={"GoLand": command}), **NO_ENV):
                autoopen._launch_ide("GoLand", svc)  # exits 0: the argument was the project root
        print(f"  {P} for real: the project root is one argument, last or in place of {{project}}")

        failing = {"GoLand": [sys.executable, "-c", "raise SystemExit(3)"]}
        with settings_from(cache_config(tmp, openCommands=failing), **NO_ENV):
            try:
                autoopen._launch_ide("GoLand", svc)
                raise AssertionError("a launcher that fails must be reported")
            except autoopen.IdeOpenError as error:
                message = str(error)
            assert "GoLand" in message and "status 3" in message, message
            print(f"  {P} a launcher that exits with an error is reported, with its status")

        # A launcher that stays in front of the IDE is not waited for any longer.
        staying = {"GoLand": [sys.executable, "-c", "import time; time.sleep(1)"]}
        with settings_from(cache_config(tmp, openCommands=staying), **NO_ENV), open_timing(
            _LAUNCH_EXIT_SECONDS=0.2
        ):
            started = time.monotonic()
            autoopen._launch_ide("GoLand", svc)
            assert time.monotonic() - started < 0.8, "the wait for the launcher outlived its use"
            print(f"  {P} one that keeps running is left to it after a moment")

        # One that cannot be run at all is an opening error, before any waiting starts.
        missing = {"GoLand": ["/no/such/launcher-{project}"]}
        with settings_from(cache_config(tmp, openCommands=missing), **NO_ENV):
            with patch.object(autoopen, "_wait_for_project", AsyncMock()) as wait:
                try:
                    await autoopen._start_and_wait("GoLand", svc)
                    raise AssertionError("a launcher that cannot run must be reported")
                except autoopen.IdeOpenError as error:
                    message = str(error)
                assert "Starting GoLand" in message and str(svc) in message, message
                wait.assert_not_called()
            print(f"  {P} one that cannot be run: reported at once, with nothing waited for\n")


# ── T72: an IDE that gives no list does not cost the tools of its own ─────────
async def test_t72_silent_ide_keeps_its_tools():
    print("T72: a list taken without one IDE is not written over the tools that IDE holds")
    with tempfile.TemporaryDirectory() as tmp:
        tools_file = Path(tmp) / "tools.json"
        first = [  # what the IDE on 9961 gives
            {
                "name": "get_repositories",
                "description": "from the first",
                "inputSchema": {"type": "object"},
            },
            *IDE_TOOLS[0:1],
        ]
        own = {
            "name": "convert_java_to_kotlin",
            "description": "its own",
            "inputSchema": {"type": "object"},
            # What a client tells a tool by. Kept with the tool, from the file as from an IDE.
            "title": "Convert Java to Kotlin",
            "annotations": {"readOnlyHint": True, "idempotentHint": True},
            "outputSchema": {"type": "object", "properties": {"converted": {"type": "string"}}},
            # Under the name it has on the wire, which is not that of the field behind it.
            "_meta": {"origin": "test"},
        }
        timed = {  # a timeout in milliseconds, which the router is to remember
            "name": "execute_run_configuration",
            "inputSchema": {
                "type": "object",
                "properties": {"timeout": {"type": "integer", "description": "Timeout in milliseconds"}},
            },
        }
        both = [*first, own, timed]  # what the IDE on 9962 adds to it, so the complete union
        later = [{**first[0], "description": "from the first, later"}, *first[1:]]  # a new definition

        def names(tools):
            return [tool["name"] for tool in tools]

        def kept():
            """The file's list, as name → the tool as it is kept."""
            data = json.loads(tools_file.read_text(encoding="utf-8"))["tools"]
            return {tool["name"]: tool for tool in data}

        def as_sent(tool):
            """What a tool becomes on the wire, fields that are unset left out."""
            return tool.model_dump(mode="json", by_alias=True, exclude_none=True)

        old_start, old_count = settings.port_start, settings.port_count
        second = ["answers"]  # what the IDE on 9962 does
        first_gives = ["tools"]  # "tools", "nothing" or "later"

        async def answer(target_url, **kw):
            request = httpx.Request("POST", target_url)
            if target_url.endswith(":9961/stream"):
                tools = {"nothing": [], "later": later}.get(first_gives[0], first)
                return make_json_resp({"tools": tools}, url=target_url)
            if second[0] == "answers":
                return make_json_resp({"tools": both}, url=target_url)
            if second[0] == "timeout":
                raise httpx.ReadTimeout("frozen", request=request)
            if second[0] in ("refused", "gone"):
                raise httpx.ConnectError("refused", request=request)
            if second[0] == "cut":  # it accepted the connection, then closed it without a word
                raise httpx.RemoteProtocolError("cut", request=request)
            if second[0] == "no JSON":  # something else is listening there
                return httpx.Response(200, content=b"<html>", headers={"content-type": "text/html"}, request=request)
            return make_json_resp({}, status=int(second[0]), url=target_url)

        async def listing():
            return [tool.name for tool in await server.handle_list_tools()]

        try:
            with settings_from(cache_config(tmp), **NO_ENV):

                def ask(second_ide):
                    reset()  # as a router that has just started knows no tool's timeout semantics
                    settings.port_start, settings.port_count = 9961, 2
                    for port in (9961, 9962):
                        transport._session_ids[f"http://127.0.0.1:{port}/stream"] = "s1"
                    second[0] = second_ide
                    mock = AsyncMock()
                    mock.post.side_effect = answer
                    transport._http = mock

                # Both answer: together they make up the list, and that is what is kept.
                ask("answers")
                assert await listing() == names(both)
                assert list(kept()) == names(both), kept()
                print(f"  {P} with every IDE answering, the complete union replaces the file")

                # The second is there but gives nothing: it is busy (to the point of
                # cutting the connection), it fails, or something else answers. The
                # first IDE's list has none of its own tools, so writing it over the
                # file would lose them. Meanwhile the first has changed one of its
                # definitions.
                first_gives[0] = "later"
                for how in ("timeout", "cut", "500", "503", "no JSON"):
                    ask(how)
                    tools = await server.handle_list_tools()
                    assert [tool.name for tool in tools] == names(both), how
                    assert tools[0].description == "from the first, later", (how, tools[0])
                    # What was kept from the file counts as much as what an IDE gave:
                    # its definition as a whole, and for the router's read timeout.
                    kept_tool = next(tool for tool in tools if tool.name == "convert_java_to_kotlin")
                    assert as_sent(kept_tool) == own, (how, as_sent(kept_tool))
                    read_timeout = transport._resolve_tool_read_timeout("execute_run_configuration", {"timeout": 1000})
                    assert read_timeout == 6.0, (how, read_timeout)  # the second, plus the grace
                    file = kept()
                    assert list(file) == names(both), (how, file)
                    assert file["convert_java_to_kotlin"] == own, (how, file)
                    assert file["get_repositories"]["description"] == "from the first, later", (how, file)
                first_gives[0] = "tools"
                print(f"  {P} an IDE that is there but gives no list: its tools stay, from the file")
                print(f"  {P} whole, annotations and outputSchema included")
                print(f"  {P} the tools an IDE did give are kept as that IDE gave them now")

                # Nothing at all was collected: the file is left alone, as before.
                first_gives[0] = "nothing"
                ask("timeout")
                assert await listing() == names(both)
                assert list(kept()) == names(both), kept()
                first_gives[0] = "tools"
                print(f"  {P} with no tool collected, the file is not touched")

                # Nothing on the port any more, or another IDE's restricted endpoint:
                # the list is not short of anything then, and replaces the file.
                for how in ("refused", "401"):
                    ask(how)
                    assert await listing() == names(first), how
                    assert list(kept()) == names(first), (how, kept())
                print(f"  {P} with no IDE missing, the file is replaced again")

                # Another router process keeps a list while this one waits for the
                # lock: what it kept is read under the lock, and merged with.
                held = threading.Event()

                def other_process():
                    with cache._exclusive_lock(cache._lock_path_for(tools_file)):
                        held.set()
                        time.sleep(0.3)
                        data = json.loads(tools_file.read_text(encoding="utf-8"))
                        data["tools"].append({"name": "get_run_context", "inputSchema": {"type": "object"}})
                        cache._write_json_atomically(tools_file, data)

                ask("timeout")
                holder = threading.Thread(target=other_process)
                holder.start()
                try:
                    await asyncio.to_thread(held.wait, 10)
                    assert await listing() == [*names(first), "get_run_context"], "merged under the lock"
                finally:
                    holder.join(timeout=10)
                assert list(kept()) == [*names(first), "get_run_context"], kept()
                print(f"  {P} what another process kept meanwhile is merged with, under the lock\n")
        finally:
            settings.port_start, settings.port_count = old_start, old_count
            reset()


# ── T73: with no list to offer and Auto-Open on, open_project stands in ────────
async def test_t73_open_project_stands_in():
    print("T73: with no list to offer and Auto-Open on, open_project is the one tool")

    def names(tools):
        return [tool["name"] for tool in tools]

    async def listing():
        return [tool.name for tool in await server.handle_list_tools()]

    def nothing_answers():
        async def refused(target_url, **kw):
            raise httpx.ConnectError("refused", request=httpx.Request("POST", target_url))

        mock = AsyncMock()
        mock.post.side_effect = refused
        transport._http = mock

    with tempfile.TemporaryDirectory() as tmp:
        tools_file = Path(tmp) / "tools.json"
        # With Auto-Open off there is no call that could start an IDE, and the error
        # stays the one there has always been (T69). With it on there is such a call,
        # and for a client to make it, it needs a tool: the router offers its own.
        opening = cache_config(tmp, autoOpen=True, openCommands={"GoLand": OPEN_COMMAND})
        with settings_from(opening, **NO_ENV):
            nothing_answers()
            offered = await server.handle_list_tools()
            assert [tool.name for tool in offered] == ["open_project"]
            stand_in = offered[0]
            assert "No IDE is running" in stand_in.description, stand_in.description
            assert set(stand_in.input_schema["properties"]) == {"projectPath"}
            # It starts an IDE, which is no read, undoes nothing, and is repeatable.
            assert stand_in.annotations.read_only_hint is False, stand_in.annotations
            assert stand_in.annotations.destructive_hint is False, stand_in.annotations
            assert stand_in.annotations.idempotent_hint is True, stand_in.annotations
            response = await server._on_list_tools(_ctx(), None)
            assert [tool.name for tool in response.tools] == ["open_project"]
            print(f"  {P} no list kept and no IDE answering: open_project alone, as the SDK gives it out")

            # Once there is a list, kept in the file or given by an IDE, the stand-in
            # is not in it.
            tools_file.write_text(json.dumps({"tools": IDE_TOOLS}), encoding="utf-8")
            assert await listing() == names(IDE_TOOLS)
            assert server._stand_in_listed is False
            tools_file.unlink()
            with stub_ide(IDE_TOOLS):
                assert await listing() == names(IDE_TOOLS)
            print(f"  {P} a kept list, or an IDE that answers, takes its place")

        # denyTools is applied at the one exit every list goes through.
        tools_file.unlink()  # the IDE above kept its list again
        denying = cache_config(
            tmp, autoOpen=True, openCommands={"GoLand": OPEN_COMMAND}, denyTools=["open_project"]
        )
        with settings_from(denying, **NO_ENV):
            nothing_answers()
            assert await listing() == []
            print(f"  {P} denied by name, the stand-in is left out like any other tool")

    # A cold start from nothing: no IDE, no kept list.
    with tempfile.TemporaryDirectory() as tmp:
        svc = service_project(tmp)
        root = Path(tmp) / "config"
        recent_config(root, "GoLand2026.3", [(svc, 10)])
        ide = StartableIde(64422, svc, tools=IDE_TOOLS)
        session = _Session()
        with open_settings(root, tmp), started_ide(ide):
            assert await listing() == ["open_project"]
            assert server._stand_in_listed is True, "the stand-in alone is offered, and it is the router's own"
            assert not (Path(tmp) / "tools.json").exists()

            # A project no IDE has opened before gets nothing started, as always.
            try:
                await server.handle_call_tool(
                    "open_project", {"projectPath": str(svc.parent / "nowhere")}, session=session
                )
                raise AssertionError("a project no IDE knows must not be opened")
            except RuntimeError as error:
                message = str(error)
            assert message.startswith("No JetBrains IDE found for project:"), message
            assert ide.launches == [] and session.told == [], (ide.launches, session.told)
            print(f"  {P} called for a project no IDE opened before: the usual error, nothing started")

            # One call is the whole cold start. The project root is what gets opened,
            # the IDE's tools take the stand-in's place, and the client is told so
            # before the answer returns: the call has no point until it is.
            result = await server.handle_call_tool(
                "open_project", {"projectPath": str(svc / "pkg")}, session=session
            )
            assert result.is_error is False, result
            text = result.content[0].text
            assert f"The router just had GoLand open {svc}." in text, text
            assert "the client has been told to fetch the list again" in text, text
            assert "may still be indexing" in text, text
            assert ide.launches == [("GoLand", svc)], ide.launches
            assert session.told == ["tools/list_changed"], session.told
            assert server._listed_tools == set(names(IDE_TOOLS)) and server._stand_in_listed is False
            kept = json.loads((Path(tmp) / "tools.json").read_text(encoding="utf-8"))["tools"]
            assert names(kept) == names(IDE_TOOLS), kept
            assert await listing() == names(IDE_TOOLS)
            print(f"  {P} one call starts the IDE with the project root, keeps its tools and tells the client")

            # The tools are back, and with them the name belongs to the IDEs again.
            result = await server.handle_call_tool("open_project", {"projectPath": str(svc)})
            assert result.is_error is False and result.content[0].text == "ok", result
            assert ide.requests[-1][1]["params"]["name"] == "open_project"
            print(f"  {P} once the IDE's tools are in place, the name is the IDE's own again")

            # The more so for a tool of the IDE's own that carries that name, which is
            # where the two meet: the stand-in was listed, the IDE was started for it,
            # and the IDE brings a tool called the same. What was offered tells them
            # apart, not the name, so the name is the IDE's now, and the call with it.
            same_name = {"name": "open_project", "inputSchema": {"type": "object"}}
            ide.tools = [*IDE_TOOLS, same_name]
            offered = await listing()
            assert offered == [*names(IDE_TOOLS), "open_project"], offered
            assert server._stand_in_listed is False, "an IDE's tool of that name is not the stand-in"
            result = await server.handle_call_tool("open_project", {"projectPath": str(svc)})
            assert result.is_error is False and result.content[0].text == "ok", result
            assert ide.requests[-1][1]["params"]["name"] == "open_project"
            assert ide.launches == [("GoLand", svc)], "the IDE that is running is called, not started again"
            print(f"  {P} an IDE started for the stand-in has a tool of that name:")
            print(f"  {P}   the name is the IDE's, and the call goes to it")

    # An IDE that is running from the start can have a tool of the stand-in's name too.
    # It is no stand-in then: a call by that name is kept back only while the router's
    # own tool is what the client was offered, and here it is the IDE that is asked.
    with tempfile.TemporaryDirectory() as tmp:
        svc = service_project(tmp)
        root = Path(tmp) / "config"
        recent_config(root, "GoLand2026.3", [(svc, 10)])
        same_name = {"name": "open_project", "inputSchema": {"type": "object"}}
        ide = StartableIde(64422, svc, tools=[*IDE_TOOLS, same_name])
        with open_settings(root, tmp), started_ide(ide):
            ide.running = True
            offered = await listing()
            assert offered == [*names(IDE_TOOLS), "open_project"], offered
            assert server._stand_in_listed is False, "an IDE's tool of that name is not the stand-in"
            result = await server.handle_call_tool("open_project", {"projectPath": str(svc)})
            assert result.is_error is False and result.content[0].text == "ok", result
            assert ide.requests[-1][1]["params"]["name"] == "open_project"
            assert ide.launches == [], "an IDE that is running is called, not started"
            print(f"  {P} an IDE with a tool of that name: the name is the IDE's, and the call goes to it")

    # Through the SDK's handler, the entry point a client's call arrives at.
    with tempfile.TemporaryDirectory() as tmp:
        svc = service_project(tmp)
        root = Path(tmp) / "config"
        recent_config(root, "GoLand2026.3", [(svc, 10)])
        ide = StartableIde(64422, svc, tools=IDE_TOOLS)
        session = _Session()
        with open_settings(root, tmp), started_ide(ide):
            # The client lists the tools before it calls: the stand-in is what it is
            # offered, and it is the call that starts the IDE.
            assert await listing() == ["open_project"]
            response = await server._on_call_tool(
                _ctx(session),
                types.CallToolRequestParams(
                    name="open_project", arguments={"projectPath": str(svc / "pkg")}
                ),
            )
            assert response.is_error is False, response
            assert ide.launches == [("GoLand", svc)], ide.launches
            assert session.told == ["tools/list_changed"], session.told
            assert server._listed_tools == set(names(IDE_TOOLS)), server._listed_tools
            kept = json.loads((Path(tmp) / "tools.json").read_text(encoding="utf-8"))["tools"]
            assert names(kept) == names(IDE_TOOLS), kept
            print(f"  {P} through the SDK's handler: the stand-in is answered and the client is told")

    # The call need not come while a request is being answered: outside one there is no
    # session, so no client can be told. The list is taken afresh all the same, because
    # the answer goes by what the router offers now: left as it was, the answer would
    # say the IDE had not given its tools yet, and the IDE has.
    with tempfile.TemporaryDirectory() as tmp:
        svc = service_project(tmp)
        root = Path(tmp) / "config"
        recent_config(root, "GoLand2026.3", [(svc, 10)])
        ide = StartableIde(64422, svc, tools=IDE_TOOLS)
        with open_settings(root, tmp), started_ide(ide):
            offered = await listing()
            assert offered == ["open_project"], offered  # a cold start: the stand-in alone

            # Not in a request, so the router has no session to tell.
            result = await server.handle_call_tool("open_project", {"projectPath": str(svc)})
            assert result.is_error is False, result
            text = result.content[0].text
            assert f"The router just had GoLand open {svc}." in text, text
            assert "Its tools have taken the place of this one" in text, text
            assert "has not answered the router's request for its tools yet" not in text, text
            assert "the client has been told" not in text, text
            assert server._listed_tools == set(names(IDE_TOOLS)), server._listed_tools
            assert server._stand_in_listed is False, "the stand-in is no longer what is offered"
            print(f"  {P} called outside a request: no client to tell, but the list is taken afresh all the same")

    # The IDE started, but gives no tool list yet: there is nothing to put in the
    # stand-in's place, so it stays and the client is told nothing.
    with tempfile.TemporaryDirectory() as tmp:
        svc = service_project(tmp)
        root = Path(tmp) / "config"
        recent_config(root, "GoLand2026.3", [(svc, 10)])
        ide = StartableIde(64422, svc, tools=IDE_TOOLS)
        session = _Session()
        with open_settings(root, tmp), started_ide(ide):
            assert await listing() == ["open_project"]
            real_post = ide.post

            async def no_tool_list(target_url, **kw):
                if kw["json"]["method"] == "tools/list":
                    raise httpx.ReadTimeout("frozen", request=httpx.Request("POST", target_url))
                return await real_post(target_url, **kw)

            transport._http.post.side_effect = no_tool_list
            result = await server.handle_call_tool(
                "open_project", {"projectPath": str(svc)}, session=session
            )
            assert result.is_error is False, result
            text = result.content[0].text
            assert f"{svc} was just opened in GoLand" in text, text
            assert "has not answered the router's request for its tools yet" in text, text
            assert "call this tool again in a moment" in text, text
            assert ide.launches == [("GoLand", svc)], ide.launches
            assert session.told == [] and server._stand_in_listed is True
            assert await listing() == ["open_project"]
            assert not (Path(tmp) / "tools.json").exists()
            print(f"  {P} an IDE that started but gives no list yet: the stand-in stays\n")


# ── T74: the changed-list notice reaches a real client over the real pipeline ─
async def test_t74_list_changed_reaches_the_client_over_a_real_session():
    print("T74: a real ClientSession over memory streams receives the changed-list notice")

    # The client keeps every server notification it is handed, and the event
    # fires on the one this test waits for. ClientSession._on_notify() in the
    # SDK parses each incoming notification and tees it to message_handler,
    # so nothing here is faked: the notice must survive the real Server.run(),
    # the real ServerSession and the JSON-RPC message stream.
    notifications: list[str] = []
    changed = asyncio.Event()

    async def on_message(message):
        if isinstance(message, types.ServerNotification):
            notifications.append(message.method)
            if message.method == "notifications/tools/list_changed":
                changed.set()

    with tempfile.TemporaryDirectory() as tmp:
        svc = service_project(tmp)
        root = Path(tmp) / "config"
        recent_config(root, "GoLand2026.3", [(svc, 10)])
        ide = StartableIde(64422, svc, tools=IDE_TOOLS)
        with open_settings(root, tmp), started_ide(ide):
            async with create_client_server_memory_streams() as (client_streams, server_streams):
                client_read, client_write = client_streams
                server_read, server_write = server_streams
                run_task = asyncio.ensure_future(
                    server.server.run(
                        server_read,
                        server_write,
                        cli._initialization_options(),
                        raise_exceptions=True,
                    )
                )
                try:
                    async with ClientSession(
                        client_read, client_write, message_handler=on_message
                    ) as session:
                        init = await asyncio.wait_for(session.initialize(), 10)
                        assert init.server_info.version == jetbrains_mcp_router.__version__, init.server_info
                        print(f"  {P} initialize reports serverInfo version {init.server_info.version!r}")
                        tools = await asyncio.wait_for(session.list_tools(), 10)
                        assert [tool.name for tool in tools.tools] == ["open_project"], tools
                        print(f"  {P} with no IDE answering, the client is offered the stand-in alone")

                        with patch.object(autoopen, "_launch_ide", ide.start):
                            result = await asyncio.wait_for(
                                session.call_tool("open_project", {"projectPath": str(svc / "pkg")}),
                                30,
                            )
                        assert result.is_error is False, result
                        assert ide.launches == [("GoLand", svc)], ide.launches
                        print(f"  {P} the call started the IDE, and its tools took the stand-in's place")

                        await asyncio.wait_for(changed.wait(), 5)
                        assert notifications == ["notifications/tools/list_changed"], notifications
                        print(f"  {P} the client received notifications/tools/list_changed")

                        tools = await asyncio.wait_for(session.list_tools(), 10)
                        assert [tool.name for tool in tools.tools] == [
                            tool["name"] for tool in IDE_TOOLS
                        ], tools
                        print(f"  {P} a fresh tools/list no longer offers the stand-in")

                        # A call that leaves the list as it is announces nothing. The
                        # background tasks, if any, are waited out first, so an
                        # announcement still in flight cannot slip in afterwards.
                        result = await asyncio.wait_for(
                            session.call_tool("get_file_text_by_path", {"projectPath": str(svc)}),
                            30,
                        )
                        assert result.is_error is False, result
                        await finish_background()
                        await asyncio.sleep(0.2)
                        assert notifications == ["notifications/tools/list_changed"], notifications
                        print(f"  {P} a call that changes nothing brings no second notification")
                finally:
                    # The client is gone, so the server loop has nothing left to read.
                    await asyncio.wait_for(run_task, 10)


# ── T75: shutdown cancels the background tasks before the IDE client closes ───
async def test_t75_shutdown_stops_background_tasks_before_the_ide_client():
    print("T75: cli._close() cancels background tasks before closing the IDE HTTP client")
    events = []  # what happened, in order: "cancelled" then "aclose"
    running = asyncio.Event()

    async def hang():
        running.set()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            events.append("cancelled")
            raise

    async def aclose():
        events.append("aclose")

    # The IDE client is whatever the tests before this one left behind, or nothing
    # at all: transport._http is only declared, never assigned, until a router runs.
    # So the test puts its own in and takes it back out, whatever it found.
    had_http = hasattr(transport, "_http")
    saved_http = getattr(transport, "_http", None)
    task = asyncio.ensure_future(hang())
    try:
        server._background.add(task)
        await asyncio.wait_for(running.wait(), 5)
        mock_http = AsyncMock()
        mock_http.aclose.side_effect = aclose
        transport._http = mock_http
        await cli._close()
        assert task.cancelled(), "the hanging task must end up cancelled"
        assert mock_http.aclose.await_count == 1, mock_http.aclose.await_count
        assert events == ["cancelled", "aclose"], events
        print(f"  {P} the task was cancelled first, then the client was closed, exactly once")
    finally:
        # Nothing of this test may outlive it: a task left in the set would be
        # waited for by every later test that drains the background tasks.
        server._background.discard(task)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        if had_http:
            transport._http = saved_http
        else:
            del transport._http


# ── T76: IDE HTTP client ignores proxy environment variables ──────────────────
async def test_t76_run_ignores_proxy_environment_variables():
    print("T76: cli._run() creates an AsyncClient with trust_env=False even under SOCKS proxy env")
    had_http = hasattr(transport, "_http")
    saved_http = getattr(transport, "_http", None)
    seen_client: list[httpx.AsyncClient] = []

    @asynccontextmanager
    async def fake_stdio():
        yield object(), object()

    async def fake_run(read_stream, write_stream, init_options):
        seen_client.append(transport._http)

    proxy_env = {
        "ALL_PROXY": "socks5://127.0.0.1:1080",
        "HTTP_PROXY": "http://127.0.0.1:8080",
    }
    try:
        with (
            patch.dict(os.environ, proxy_env),
            patch.object(cli, "_load_cache"),
            patch.object(cli, "stdio_server", fake_stdio),
            patch.object(cli.server, "run", side_effect=fake_run),
        ):
            await cli._run()
        assert len(seen_client) == 1
        assert seen_client[0]._trust_env is False
        print(f"  {P} cli._run() started cleanly under ALL_PROXY=socks5://... with trust_env=False")
    finally:
        if had_http:
            transport._http = saved_http
        elif hasattr(transport, "_http"):
            del transport._http



def always(reply):
    """A post for `_http` that answers every request with ``reply``.

    `reply` is returned as it is, or raised when it is an exception, so that a probe
    which retries meets the same failure as often as it asks.
    """
    async def post(target_url, **kw):
        if isinstance(reply, BaseException):
            raise reply
        return reply

    return post


# ── T77: a tool call is never repeated, whichever way the connection went ─────
async def test_t77_tool_call_is_not_repeated():
    print("T77: a tool call that may have been carried out is not repeated")
    reset()
    url = "http://127.0.0.1:9947/stream"
    project = _fake_path("project_a")
    norm = cache._norm(project)
    cache._route_cache[norm] = url  # the route is checked first, as for any call
    cut = httpx.RemoteProtocolError(
        "Server disconnected without sending a response.", request=req(9947)
    )
    args = {"projectPath": project, "command": "make"}

    def calls_of(name):
        """The tools/call requests for `name` the router sent."""
        return [
            call.kwargs["json"]
            for call in transport._http.post.call_args_list
            if call.kwargs["json"]["method"] == "tools/call"
            and call.kwargs["json"]["params"]["name"] == name
        ]

    for label, reply in (("cut connection", cut), ("HTTP 404", make_404(url=url))):
        transport._session_ids[url] = "s1"
        transport._protocol_versions[url] = "2025-11-25"
        mock, box = make_mock([make_json_resp(MATCH_OK, url=url), reply])
        transport._http = mock

        # Through the SDK's handler, as a client's call arrives: a failure is a result
        # with isError set, carrying the message.
        response = await server._on_call_tool(
            _ctx(), types.CallToolRequestParams(name="execute_tool", arguments=args)
        )
        assert response.is_error is True, (label, response)
        message = response.content[0].text
        assert "Outcome unknown" in message and "check before retrying" in message, (
            label, message
        )
        sent = calls_of("execute_tool")
        assert len(sent) == 1, (label, f"the call was sent {len(sent)} times")
        # Only the cache key is case-folded on Windows.
        resolved = str(Path(project).resolve())
        assert sent[0]["params"]["arguments"] == {**args, "projectPath": resolved}, (label, sent)
        assert box[0] == 2, (label, f"expected the route's check and the one call, got {box[0]}")
        # What was settled with the IDE is gone, and the router knows it is.
        assert url not in transport._session_ids, (label, "the stale session was kept")
        assert url not in transport._protocol_versions, (label, "the stale version was kept")
        # The route is no evidence that the project was closed: it stays.
        assert cache._route_cache[norm] == url, (label, "the route was dropped")
        print(f"  {P} {label}: sent once, isError says the outcome is unknown, session forgotten")

    # With the replay switched off, a plain read is sent once as well.
    transport._session_ids[url] = "s1"
    mock, box = make_mock([make_404(url=url)])
    transport._http = mock
    try:
        await transport._post(url, "tools/list", {}, _retry=False)
        raise AssertionError("should have raised ConnectionError")
    except ConnectionError as error:
        message = str(error)
    assert "Outcome unknown" in message, message
    assert box[0] == 1, f"expected one request, got {box[0]}"
    print(f"  {P} with the replay switched off, a plain read is sent once as well\n")


# ── T78: a plain read is sent again once, after a fresh handshake ─────────────
async def test_t78_plain_reads_are_replayed_once():
    print("T78: tools/list and get_repositories are sent again once after the connection goes")
    url = "http://127.0.0.1:9946/stream"
    cut = httpx.RemoteProtocolError(
        "Server disconnected without sending a response.", request=req(9946)
    )
    reads = (  # (label, method, params, what the IDE answers in the end)
        ("tools/list", "tools/list", {}, {"tools": [{"name": "x"}]}),
        (
            "get_repositories",
            "tools/call",
            {"name": "get_repositories", "arguments": {"projectPath": _fake_path("project_a")}},
            MATCH_OK,
        ),
    )
    for label, method, params, answer in reads:
        for how, first in (("cut connection", cut), ("HTTP 404", make_404(url=url))):
            reset()
            transport._session_ids[url] = "s1"  # held from an earlier handshake, ...
            transport._protocol_versions[url] = "2024-11-05"
            mock, box = make_mock([
                first,
                *init_seq("s2", protocol_version="2025-11-25"),  # ... which the replay renews
                make_json_resp(answer, url=url),
            ])
            transport._http = mock

            result = await transport._post(url, method, params)
            assert result == answer, (label, how, result)
            assert box[0] == 4, (label, how, f"expected the request, the handshake and the replay, got {box[0]}")
            sent = [call.kwargs["json"] for call in mock.post.call_args_list]
            assert sent[0]["method"] == sent[-1]["method"] == method, (label, how)
            assert sent[0]["params"] == sent[-1]["params"] == params, (label, how, "the replay asked for something else")
            assert transport._session_ids[url] == "s2", (label, how)
            assert transport._protocol_versions[url] == "2025-11-25", (
                label, how, "the version of the session that is gone was kept"
            )
            # And the replay went in with what the new handshake settled.
            assert mock.post.call_args_list[-1].kwargs["headers"]["MCP-Protocol-Version"] == "2025-11-25"
            print(f"  {P} {label}, {how}: sent again once, after a fresh handshake")
    print()


# ── T79: a handshake that fails sends no request, and a busy IDE keeps its route ─
async def test_t79_failed_handshake_is_classified_and_keeps_the_route():
    print("T79: a handshake that fails sends no request, settles nothing, and is classified like a request")
    reset()
    url = "http://127.0.0.1:9945/stream"
    project = _fake_path("project_a")
    norm = cache._norm(project)
    State = probe.ProbeResult
    stalled = httpx.ReadTimeout("stalled", request=req(9945))
    refused = httpx.ConnectError("refused", request=req(9945))

    # One attempt, no session: the handshake alone fails, each way it can.
    for label, reply, expected in (
        ("HTTP 503", make_json_resp({}, status=503, url=url), State.INDETERMINATE),
        ("HTTP 401", make_json_resp({}, status=401, url=url), State.NOT_MATCHED),
        ("read timeout", stalled, State.INDETERMINATE),
        ("connection cut", httpx.RemoteProtocolError("cut", request=req(9945)), State.INDETERMINATE),
        ("connection refused", refused, State.NOT_MATCHED),
    ):
        mock, box = make_mock([reply])
        transport._http = mock
        with warnings_logged() as loud:
            state = await discover._project_matches_at(url, norm)
        assert state is expected, (label, state)
        assert box[0] == 1, (label, f"the handshake was followed by a request: {box[0]}")
        assert url not in transport._session_ids, (label, "a failed handshake settled a session")
        assert url not in transport._protocol_versions, (label, "a failed handshake settled a version")
        assert not loud, (label, loud)
        print(f"  {P} {label} on the handshake alone -> {expected.name}, quietly, one request")

    # The handshake's second half counts as much: an IDE that answers initialize and
    # then fails the initialized notification has confirmed no session. What was
    # settled is forgotten, nothing is sent on it, and the probe is classified as
    # the same failure of the handshake alone would be.
    for label, reply, expected in (
        ("HTTP 503 on the notification", make_json_resp({}, status=503, url=url), State.INDETERMINATE),
        ("connection cut on the notification", httpx.RemoteProtocolError("cut", request=req(9945)), State.INDETERMINATE),
        ("read timeout on the notification", stalled, State.INDETERMINATE),
        ("HTTP 401 on the notification", make_json_resp({}, status=401, url=url), State.NOT_MATCHED),
    ):
        mock, box = make_mock([make_init_resp(session_id="s1", url=url), reply])
        transport._http = mock
        with warnings_logged() as loud:
            state = await discover._project_matches_at(url, norm)
        assert state is expected, (label, state)
        assert box[0] == 2, (label, f"the failed notification was followed by a request: {box[0]}")
        assert url not in transport._session_ids, (label, "the session of an unconfirmed handshake was kept")
        assert url not in transport._protocol_versions, (label, "the version of an unconfirmed handshake was kept")
        assert not loud, (label, loud)
        print(f"  {P} {label} -> {expected.name}, the session forgotten, no request")

    # A connection the router has not even made in time is a dead port, as ever.
    mock, box = make_mock([httpx.ConnectTimeout("no answer", request=req(9945))])
    transport._http = mock
    with patch.object(probe.sys, "platform", "linux"):
        state = await discover._project_matches_at(url, norm)
    assert state is State.NOT_MATCHED and box[0] == 1, state
    print(f"  {P} connect timeout on a port nothing is known about -> NOT_MATCHED, as before")

    # Once inconclusive, the port stays so: a handshake that stalls, then one that is
    # refused, is the same overloaded IDE.
    mock, box = make_mock([stalled, refused])
    transport._http = mock
    assert await discover._project_matches_at(url, norm) is State.INDETERMINATE
    assert await discover._project_matches_at(url, norm, inconclusive_before=True) is State.INDETERMINATE
    assert box[0] == 2, box[0]
    print(f"  {P} a stall, then a refused handshake -> INDETERMINATE (inconclusive_before)")

    # Through the routing that keeps or drops a cached route by the probe: the IDE
    # behind the route keeps failing its handshake, the route is kept, and the caller
    # is told the IDE is busy, not that the project is closed.
    for label, reply in (
        ("HTTP 503", make_json_resp({}, status=503, url=url)),
        ("read timeout", stalled),
    ):
        cache._route_cache[norm] = url
        mock = AsyncMock()
        mock.post.side_effect = always(reply)
        transport._http = mock
        with probe_timing(budget=0.2, timeout=0.05), warnings_logged() as loud:
            try:
                await autoopen._route(project)
                raise AssertionError(f"{label}: should have raised IdeBusyError")
            except probe.IdeBusyError as error:
                message = str(error)
        assert "cached route was kept" in message.lower(), (label, message)
        assert cache._route_cache[norm] == url, (label, "the cached route was evicted")
        assert all(call.args[0] == url for call in mock.post.call_args_list), (label, "probed other ports")
        assert url not in transport._session_ids, (label, "a failed handshake settled a session")
        assert len(loud) == 1 and "kept timing out or failing" in loud[0][1], (label, loud)
        print(f"  {P} {label} through the budget: IdeBusyError, the route kept, one summary warning")

    # Cancelled while the initialized notification is in flight: the session was
    # settled but never confirmed by the IDE, so it is forgotten all the same.
    reset()
    in_flight = asyncio.Event()

    async def cancel_on_notif(target, **kw):
        if kw["json"]["method"] == "initialize":
            return make_init_resp(session_id="s1", url=url)
        in_flight.set()
        await asyncio.sleep(3600)

    mock = AsyncMock()
    mock.post.side_effect = cancel_on_notif
    transport._http = mock
    task = asyncio.ensure_future(transport._initialize(url))
    await asyncio.wait_for(in_flight.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert url not in transport._session_ids, "an unconfirmed session was kept after cancellation"
    assert url not in transport._protocol_versions
    print(f"  {P} cancelled during notifications/initialized: unconfirmed session and version forgotten")
    print()


# ── T80: an endpoint that answers, but not as an MCP server ───────────────────
async def test_t80_endpoint_that_is_no_mcp_server():
    print("T80: an endpoint that is no MCP server is left out; an IDE not itself for a moment keeps the route")
    reset()
    url = "http://127.0.0.1:9944/stream"
    project = _fake_path("project_a")
    norm = cache._norm(project)
    State = probe.ProbeResult
    request = req(9944)
    html = httpx.Response(
        200, content=b"<html>welcome</html>", headers={"content-type": "text/html"}, request=request
    )
    plain = httpx.Response(
        200, content=b"pong", headers={"content-type": "text/plain"}, request=request
    )
    json_list = httpx.Response(
        200, content=b"[1, 2, 3]", headers={"content-type": "application/json"}, request=request
    )
    sse_empty = httpx.Response(
        200, content=b"event: ping\n\n", headers={"content-type": "text/event-stream"}, request=request
    )
    rpc_error = httpx.Response(
        200,
        content=json.dumps(
            {"jsonrpc": "2.0", "id": 1, "error": {"code": -32601, "message": "Method not found"}}
        ).encode(),
        headers={"content-type": "application/json"},
        request=request,
    )
    rpc_error_no_object = httpx.Response(
        200,
        content=json.dumps({"jsonrpc": "2.0", "id": 1, "error": "forbidden"}).encode(),
        headers={"content-type": "application/json"},
        request=request,
    )
    well_formed = {"serverInfo": {"name": "IDE", "version": "1"}, "capabilities": {"tools": {}}}
    for label, reply in (
        ("an HTML page", html),
        ("plain text", plain),
        ("a JSON array of non-objects", json_list),
        ("an SSE stream with no message", sse_empty),
        ("a JSON-RPC error", rpc_error),
        ("a JSON-RPC error that is no object", rpc_error_no_object),
        ("a result with no serverInfo", make_json_resp({}, url=url)),
        ("a serverInfo that is not an object", make_json_resp({**well_formed, "serverInfo": "IDE"}, url=url)),
        ("a server with no name", make_json_resp({**well_formed, "serverInfo": {"version": "1"}}, url=url)),
        ("a server that offers no tools", make_json_resp({**well_formed, "capabilities": {}}, url=url)),
        ("tools that are not an object", make_json_resp({**well_formed, "capabilities": {"tools": []}}, url=url)),
    ):
        mock, box = make_mock([reply])
        transport._http = mock
        with warnings_logged() as loud:
            state = await discover._project_matches_at(url, norm)
        assert state is State.NOT_MATCHED, (label, state)
        assert box[0] == 1, (label, f"the handshake's answer was followed by a request: {box[0]}")
        sent = mock.post.call_args_list[0].kwargs["json"]
        assert sent["method"] == "initialize", (label, sent)
        assert "projectPath" not in json.dumps(sent), (label, "the project's path went to a stranger")
        assert url not in transport._session_ids, (label, "a handshake settled a session")
        assert not loud, (label, loud)
        print(f"  {P} {label}: NOT_MATCHED, the handshake alone, nothing of the project sent")

    # Left out of discovery as any other empty port is: no IDE found, nothing settled.
    old_start, old_count = settings.port_start, settings.port_count
    settings.port_start, settings.port_count = 9944, 1
    try:
        mock = AsyncMock()
        mock.post.side_effect = always(html)
        transport._http = mock
        try:
            await autoopen._route(project)
            raise AssertionError("should have raised RuntimeError")
        except RuntimeError as error:
            message = str(error)
        assert message.startswith("No JetBrains IDE found"), message
        assert not transport._session_ids and not cache._route_cache
        print(f"  {P} nothing but such an endpoint: the usual 'No IDE found'")

        # tools/list treats a stranger on an unknown port the same way: quietly skipped,
        # not warned as an unexpected failure or counted as a silent IDE.
        old_tools_cache = settings.tools_cache_path
        with tempfile.TemporaryDirectory() as tmpdir:
            settings.tools_cache_path = Path(tmpdir) / "tools.json"
            try:
                with warnings_logged() as loud:
                    try:
                        await server.handle_list_tools()
                        raise AssertionError("should have raised RuntimeError")
                    except RuntimeError as error:
                        list_msg = str(error)
                assert list_msg.startswith("No JetBrains IDE found"), list_msg
                assert not loud, loud
                print(f"  {P} tools/list skips such an endpoint quietly")
            finally:
                settings.tools_cache_path = old_tools_cache
    finally:
        settings.port_start, settings.port_count = old_start, old_count
        reset()

    # The same answer from a port the router holds a session with: that is the IDE's
    # MCP server not being itself for a moment (starting, shutting down), which is no
    # evidence that the project is closed.
    cache._route_cache[norm] = url
    transport._session_ids[url] = "s1"
    mock, box = make_mock([html])
    transport._http = mock
    with warnings_logged() as loud:
        state = await discover._project_matches_at(url, norm)
    assert state is State.INDETERMINATE, state
    assert box[0] == 1, f"the request itself: the session is still there, got {box[0]} requests"
    assert not loud, loud
    print(f"  {P} the same from a port with a session -> INDETERMINATE, quietly")

    # Also once the session turned out to be gone: a 404, then a handshake that gets
    # that answer. The IDE is known to be there all the same.
    transport._session_ids[url] = "s1"
    mock, box = make_mock([make_404(url=url), html])
    transport._http = mock
    state = await discover._project_matches_at(url, norm)
    assert state is State.INDETERMINATE, state
    assert box[0] == 2 and url not in transport._session_ids, (box[0], transport._session_ids)
    print(f"  {P} a 404, then such a handshake, from a port with a session -> INDETERMINATE")

    # Even across repeated retries after the 404 cleared the session, the route stays
    # cached and the probe reports IdeBusyError instead of dropping it on round two.
    cache._route_cache[norm] = url
    transport._session_ids[url] = "s1"
    calls = 0

    async def forty_four_then_html(*a, **kw):
        nonlocal calls
        calls += 1
        return make_404(url=url) if calls == 1 else html

    mock = AsyncMock()
    mock.post.side_effect = forty_four_then_html
    transport._http = mock
    with probe_timing(budget=0.2, timeout=0.05), warnings_logged() as loud:
        try:
            await autoopen._route(project)
            raise AssertionError("should have raised IdeBusyError")
        except probe.IdeBusyError as error:
            message = str(error)
    assert "cached route was kept" in message.lower(), message
    assert cache._route_cache[norm] == url, "the cached route was evicted"
    assert calls >= 3, f"expected 404 plus at least two HTML handshakes, got {calls}"
    assert len(loud) == 1, loud
    print(f"  {P} a 404 followed by repeated non-MCP handshakes -> IdeBusyError, route kept ({calls} calls)")

    # So the cached route survives it, through the probe budget.
    transport._session_ids[url] = "s1"
    mock = AsyncMock()
    mock.post.side_effect = always(html)
    transport._http = mock
    with probe_timing(budget=0.2, timeout=0.05), warnings_logged() as loud:
        try:
            await autoopen._route(project)
            raise AssertionError("should have raised IdeBusyError")
        except probe.IdeBusyError as error:
            message = str(error)
    assert "cached route was kept" in message.lower(), message
    assert cache._route_cache[norm] == url, "the cached route was evicted"
    assert len(loud) == 1, loud
    print(f"  {P} through the budget: IdeBusyError, the route kept\n")


# ── T81: the protocol version is settled with each IDE, and anew with each session ─
async def test_t81_protocol_version_is_settled_per_ide_and_session():
    print("T81: the protocol version is settled with each IDE, and anew with each session")
    reset()
    old_url = "http://127.0.0.1:9943/stream"  # an IDE on the version the router asks for
    new_url = "http://127.0.0.1:9942/stream"  # one on a later version
    listed = make_json_resp({"tools": []})

    def sent_to(mock):
        """The headers of each request the router sent, in order."""
        return [call.kwargs["headers"] for call in mock.post.call_args_list]

    # The router asks for a version of its own choosing, and an IDE that settles on
    # it is not sent a header it does not know.
    mock, box = make_mock([*init_seq("s1", protocol_version="2024-11-05"), listed])
    transport._http = mock
    await transport._post(old_url, "tools/list", {})
    asked = mock.post.call_args_list[0].kwargs["json"]["params"]["protocolVersion"]
    assert asked == "2024-11-05", asked
    assert transport._protocol_versions == {old_url: "2024-11-05"}
    assert all("MCP-Protocol-Version" not in headers for headers in sent_to(mock))
    print(f"  {P} the router asks for {asked}; an IDE that settles on it gets no version header")

    # An IDE on a later version gets it back from the handshake's notification on,
    # next to the session; the handshake itself names the version in its body only.
    mock, box = make_mock([*init_seq("s2", protocol_version="2025-11-25"), listed])
    transport._http = mock
    await transport._post(new_url, "tools/list", {})
    assert transport._protocol_versions == {old_url: "2024-11-05", new_url: "2025-11-25"}, (
        "one IDE's version leaked into the other's"
    )
    init_headers, notif_headers, list_headers = sent_to(mock)
    assert "MCP-Protocol-Version" not in init_headers, init_headers
    assert notif_headers["MCP-Protocol-Version"] == "2025-11-25"
    assert list_headers["MCP-Protocol-Version"] == "2025-11-25"
    assert list_headers["Mcp-Session-Id"] == "s2"
    assert "MCP-Protocol-Version" not in transport._build_headers(old_url), "the first IDE's headers changed"
    print(f"  {P} an IDE on 2025-11-25 gets MCP-Protocol-Version from the handshake's notification on")
    print(f"  {P} the two IDEs' versions do not mix")

    # Where the header starts; and what is no version to go by.
    for version, header in (("2025-06-18", True), ("2025-06-17", False), ("2026-07-28", True)):
        transport._protocol_versions[old_url] = version
        assert ("MCP-Protocol-Version" in transport._build_headers(old_url)) is header, version
    print(f"  {P} the header goes in from 2025-06-18 on, and not before")
    transport._clear_session(old_url)
    for version in (None, "", 7, "bogus"):
        result = init_result()
        if version is None:
            del result["protocolVersion"]
        else:
            result["protocolVersion"] = version
        mock, box = make_mock([
            make_json_resp(result, url=old_url), make_notif_resp(url=old_url), listed
        ])
        transport._http = mock
        assert await transport._post(old_url, "tools/list", {}) == {"tools": []}
        assert old_url not in transport._protocol_versions, (version, "recorded as a version")
        assert "MCP-Protocol-Version" not in transport._build_headers(old_url), version
        transport._clear_session(old_url)
    print(f"  {P} an IDE that names no version (none, empty, not a string, or not a date) settles none: no header")

    # The clearing itself: both at once, and nothing left to clear is no complaint.
    transport._session_ids[old_url], transport._protocol_versions[old_url] = "s", "2025-11-25"
    transport._clear_session(old_url)
    assert old_url not in transport._session_ids and old_url not in transport._protocol_versions
    transport._clear_session(old_url)
    print(f"  {P} _clear_session() forgets the session and the version together")

    # A session that is gone takes its version with it, and the next handshake settles
    # anew: whichever way round the IDE moved.
    transport._session_ids[new_url], transport._protocol_versions[new_url] = "s2", "2025-11-25"
    mock, box = make_mock([
        httpx.RemoteProtocolError("cut", request=req(9942)),
        *init_seq("s3", protocol_version="2024-11-05"),
        listed,
    ])
    transport._http = mock
    await transport._post(new_url, "tools/list", {})
    assert transport._session_ids[new_url] == "s3"
    assert transport._protocol_versions[new_url] == "2024-11-05", "the version of the session that is gone was kept"
    assert "MCP-Protocol-Version" not in transport._build_headers(new_url)
    transport._session_ids[new_url], transport._protocol_versions[new_url] = "s3", "2024-11-05"
    mock, box = make_mock([make_404(url=new_url), *init_seq("s4", protocol_version="2025-11-25"), listed])
    transport._http = mock
    await transport._post(new_url, "tools/list", {})
    assert transport._session_ids[new_url] == "s4"
    assert transport._build_headers(new_url)["MCP-Protocol-Version"] == "2025-11-25"
    print(f"  {P} a cut connection and a 404 each take the version with them; the next handshake settles anew")

    # So does a route that no longer holds. The IDE moved from one port to another:
    # the old port's session and version are forgotten with the route, and the new
    # port is asked afresh, handshake and all.
    moved_url = "http://127.0.0.1:9941/stream"
    project = _fake_path("project_a")
    norm = cache._norm(project)

    async def moved(target_url, **kw):
        rpc = kw["json"]
        if target_url == new_url:
            if rpc["method"] == "initialize":
                raise httpx.ConnectError("gone", request=httpx.Request("POST", target_url))
            return make_json_resp(REJECT_PROJECT, url=target_url)
        if rpc["method"] == "initialize":
            return make_init_resp(session_id="s5", url=target_url)
        if rpc["method"] == "notifications/initialized":
            return make_notif_resp(url=target_url)
        return make_json_resp(MATCH_OK, url=target_url)

    old_start, old_count = settings.port_start, settings.port_count
    settings.port_start, settings.port_count = 9941, 2
    try:
        with tempfile.TemporaryDirectory() as tmp:
            with cache_file_at(Path(tmp) / "cache.json"):
                cache._route_cache[norm] = new_url
                transport._session_ids[new_url] = "s4"
                transport._protocol_versions[new_url] = "2025-11-25"
                mock = AsyncMock()
                mock.post.side_effect = moved
                transport._http = mock

                assert await autoopen._route(project) == moved_url
                assert new_url not in transport._session_ids, "the stale route's session was kept"
                assert new_url not in transport._protocol_versions, "the stale route's version was kept"
                assert transport._session_ids[moved_url] == "s5"
                assert transport._protocol_versions[moved_url] == "2024-11-05"
                assert cache._route_cache[norm] == moved_url
                asked = [
                    (call.args[0], call.kwargs["json"]["method"])
                    for call in mock.post.call_args_list
                ]
                assert asked[0] == (new_url, "tools/call"), asked  # the cached route's check
                assert (moved_url, "initialize") in asked, asked  # then the IDE that has it, afresh
    finally:
        settings.port_start, settings.port_count = old_start, old_count
        reset()
    print(f"  {P} a route found stale: its session and version forgotten, the new IDE asked afresh")

    # A concurrent request arriving while notifications/initialized is still in flight
    # must not see the unconfirmed session ID or jump straight to tools/call.
    reset()
    notif_started = asyncio.Event()
    release_notif = asyncio.Event()
    events: list[tuple[str, str]] = []  # (method, Mcp-Session-Id header)
    init_count = 0

    async def concurrent_handshake(target_url, **kw):
        nonlocal init_count
        rpc = kw["json"]
        method = rpc["method"]
        sid_header = (kw.get("headers") or {}).get("Mcp-Session-Id", "")
        events.append((method, sid_header))
        if method == "initialize":
            init_count += 1
            return make_init_resp(session_id=f"c{init_count}", url=target_url)
        if method == "notifications/initialized":
            if sid_header == "c1":
                notif_started.set()
                await release_notif.wait()
                return httpx.Response(500, request=httpx.Request("POST", target_url))
            return make_notif_resp(url=target_url)
        return make_json_resp(MATCH_OK, url=target_url)

    mock = AsyncMock()
    mock.post.side_effect = concurrent_handshake
    transport._http = mock

    first = asyncio.ensure_future(transport._post(new_url, "tools/call", {"name": "get_repositories", "arguments": {"projectPath": project}}))
    await notif_started.wait()
    assert new_url not in transport._session_ids, "session published before initialized notification succeeded"
    second = asyncio.ensure_future(transport._post(new_url, "tools/call", {"name": "get_repositories", "arguments": {"projectPath": project}}))
    await second
    assert transport._session_ids[new_url] == "c2"
    release_notif.set()
    try:
        await first
        raise AssertionError("expected IdeHTTPError for failed initialized notification")
    except probe.IdeHTTPError as exc:
        assert exc.status_code == 500, exc
    assert transport._session_ids[new_url] == "c2", "failed handshake cleared a confirmed session"
    assert ("tools/call", "c1") not in events, f"unconfirmed session used: {events}"
    assert ("tools/call", "c2") in events, events
    print(f"  {P} concurrent handshake: unconfirmed session is not exposed or able to clear a confirmed one\n")


# ── T82: an isError answer is judged by the open projects it names ───────────
async def test_t82_iserror_answer_is_judged_by_its_open_projects():
    print("T82: an isError answer is judged by the open projects it names, not as a rejection")
    reset()
    url = "http://127.0.0.1:9943/stream"
    project = _fake_path("project_a")
    norm = cache._norm(project)
    other = _fake_path("project_b")
    State = probe.ProbeResult

    def answer(structured=None, text=None):
        """An isError answer carrying a structuredContent and a text block, where given."""
        result = {"isError": True}
        if structured is not None:
            result["structuredContent"] = structured
        if text is not None:
            result["content"] = [{"type": "text", "text": text}]
        return result

    def listed(*projects):
        return json.dumps({"projects": [{"path": p} for p in projects]})

    rejected = "doesn't correspond to any open project."
    unable = "Unable to determine the target project for the current MCP tool call."
    empty = json.dumps({"projects": []})
    cases = [  # (label, the IDE's answer, expected)
        ("says the project corresponds to no open one, and lists the others",
         answer(text=f"projectPath={project} {rejected}\nCurrently open projects: {listed(other)}"),
         State.NOT_MATCHED),
        ("says so where the list that follows cannot be read",
         answer(text=f"{rejected}\nCurrently open projects: <none>"), State.NOT_MATCHED),
        ("structuredContent.projects is an empty list",
         answer(structured={"projects": []}), State.NOT_MATCHED),
        ("the text's embedded list is an empty object",
         answer(text=f"{unable}\nCurrently open projects: {empty}"), State.NOT_MATCHED),
        ("the text's embedded list is an empty array",
         answer(text=f"{unable}\nCurrently open projects: []"), State.NOT_MATCHED),
        ("structuredContent.projects names other projects only",
         answer(structured={"projects": [{"path": other}]}), State.NOT_MATCHED),
        ("the text's embedded list names other projects only",
         answer(text=f"{unable}\nCurrently open projects: {listed(other)}"), State.NOT_MATCHED),
        ("an internal error, with no list at all",
         answer(text="Indexing required"), State.INDETERMINATE),
        ("an internal error, and a text that is no list",
         answer(text="Cannot invoke Project.getComponent() because getProject() is null"),
         State.INDETERMINATE),
        ("no content and no structuredContent", answer(), State.INDETERMINATE),
        ("a content that is no list", {"isError": True, "content": None}, State.INDETERMINATE),
        ("a structuredContent that is no object", answer(structured="oops"), State.INDETERMINATE),
        ("a structuredContent.projects that is no list",
         answer(structured={"projects": None}), State.INDETERMINATE),
        ("content blocks that carry no text",
         {"isError": True, "content": [{"type": "image", "data": "..."}]}, State.INDETERMINATE),
        ("structuredContent.projects lists the project, and the call failed all the same",
         answer(structured={"projects": [{"path": project}]}), State.INDETERMINATE),
        ("the text's embedded list names the project, and the call failed all the same",
         answer(text=f"{unable}\nCurrently open projects: {listed(project, other)}"),
         State.INDETERMINATE),
        ("structuredContent.projects has entries, none of them a path",
         answer(structured={"projects": [{"name": "idea"}, 7]}), State.INDETERMINATE),
        ("structuredContent.projects names a path that is not a string",
         answer(structured={"projects": [{"path": 1}]}), State.INDETERMINATE),
        ("the text's embedded list has entries, none of them a path",
         answer(text=f"{unable}\nCurrently open projects: {json.dumps({'projects': [{'name': 'idea'}]})}"),
         State.INDETERMINATE),
        ("structuredContent.projects cannot be read, the text's list names the project",
         answer(structured={"projects": [{"name": "idea"}]},
                text=f"{unable}\nCurrently open projects: {listed(project)}"),
         State.INDETERMINATE),
        ("structuredContent.projects is partially readable with an unparseable entry",
         answer(structured={"projects": [{"path": other}, {"name": "project_a"}]}),
         State.INDETERMINATE),
    ]
    for label, ide_answer, expected in cases:
        transport._session_ids[url] = "s1"  # a session is held: no handshake, one request per probe
        mock, box = make_mock([make_json_resp(ide_answer, url=url)])
        transport._http = mock
        state = await discover._project_matches_at(url, norm)
        assert state is expected, f"{label}: expected {expected}, got {state}"
        assert box[0] == 1, f"{label}: expected 1 request, got {box[0]}"
        print(f"  {P} {label} -> {expected.name}")

    # Asked about a path inside a project it has open, the IDE fails the call and
    # lists the project's root: that is it having the project, not a rejection.
    inside = str(Path(project) / "modules" / "core")
    transport._session_ids[url] = "s1"
    mock, box = make_mock([make_json_resp(answer(structured={"projects": [{"path": project}]}), url=url)])
    transport._http = mock
    state = await discover._project_matches_at(url, inside)
    assert state is State.INDETERMINATE, f"a path inside a listed project: expected INDETERMINATE, got {state}"
    assert box[0] == 1, f"a path inside a listed project: expected 1 request, got {box[0]}"
    print(f"  {P} a path inside a project the list names -> INDETERMINATE")
    # A list of entries that name no path is no list at all, as far as the router goes.
    unreadable = {"isError": True, "structuredContent": {"projects": [{"name": "idea"}, 7]}}
    assert discover._project_paths_from_result(unreadable) is None, "an unreadable list is no list"
    partial = {"isError": True, "structuredContent": {"projects": [{"path": other}, {"name": "project_a"}]}}
    assert discover._project_paths_from_result(partial) is None, "a partial list is not complete"
    print(f"  {P} a list whose entries name no path -> None, as no list at all")

    # Malformed successful get_repositories results (null, [], {}) must neither break
    # discovery across candidates nor match an endpoint ahead of a healthy IDE.
    old_start, old_count = settings.port_start, settings.port_count
    bad_url = "http://127.0.0.1:9941/stream"
    good_url = "http://127.0.0.1:9942/stream"
    settings.port_start, settings.port_count = 9941, 2
    try:
        for bad_result in (None, [], {}):
            reset()
            transport._session_ids[bad_url] = "s1"
            transport._session_ids[good_url] = "s2"

            async def mixed_candidates(target_url, *, _bad=bad_result, **kw):
                if target_url == bad_url:
                    return make_json_resp(_bad, url=target_url)
                await asyncio.sleep(0.01)
                return make_json_resp(MATCH_OK, url=target_url)

            mock = AsyncMock()
            mock.post.side_effect = mixed_candidates
            transport._http = mock
            found = await discover._discover_ide(norm)
            assert found == good_url, f"bad result {bad_result!r}: expected {good_url}, got {found}"
        print(f"  {P} malformed get_repositories results (None, [], {{}}) do not break discovery or win")
    finally:
        settings.port_start, settings.port_count = old_start, old_count
        reset()
    print()


# ── T83: calls for one project share the routing, and nothing else ───────────
async def test_t83_calls_for_one_project_share_the_routing_alone():
    print("T83: concurrent calls for one project share the routing, and nothing else")
    with tempfile.TemporaryDirectory() as tmp:
        svc = service_project(tmp)
        root = Path(tmp) / "config"
        ide_config(root, "GoLand2026.3", enableMcpServer="true")
        ide = StartableIde(64422, svc, tools=IDE_TOOLS)
        with open_settings(root, tmp), started_ide(ide):
            ide.running = True  # the IDE is up and has the project; nothing is to be started
            calls = 3
            results = await asyncio.gather(*(
                server.handle_call_tool("get_file_text_by_path", {"projectPath": str(svc)})
                for _ in range(calls)
            ))
            assert all(result.is_error is False and len(result.content) == 1 for result in results), results
            sent = [rpc["params"]["name"] for _, rpc in ide.requests if rpc["method"] == "tools/call"]
            assert sent.count("get_repositories") == 1, f"one probe for all the calls, got {sent}"
            assert sent.count("get_file_text_by_path") == calls, f"each call goes through, got {sent}"
            handshakes = sum(1 for _, rpc in ide.requests if rpc["method"] == "initialize")
            assert handshakes == 1, f"one handshake for all the calls, got {handshakes}"
            assert autoopen._inflight_routes == {}, "the routing is forgotten once it is over"
            print(f"  {P} {calls} calls: one handshake and one probe, then {calls} tool calls of their own")
    reset()

# ── T84: a waiter that gives up leaves the others their result ──────────────
async def test_t84_a_waiter_giving_up_leaves_the_others_their_result():
    print("T84: a waiter that gives up leaves the others their result; the last one to go calls the shared task off")
    project = _fake_path("project_a")
    norm = cache._norm(project)
    url = "http://127.0.0.1:9943/stream"
    old_start, old_count, old_cache_path = settings.port_start, settings.port_count, settings.cache_path
    settings.port_start, settings.port_count = 9943, 1
    with tempfile.TemporaryDirectory() as tmp:
        settings.cache_path = Path(tmp) / "cache.json"
        try:
            # The probe waits for the test, so that the waiters can be seen waiting.
            def held_probe():
                """A post for the IDE client that reports the probe and holds it until let go."""
                probed, let_go, called_off = asyncio.Event(), asyncio.Event(), asyncio.Event()

                async def post(target_url, **kw):
                    probed.set()
                    try:
                        await let_go.wait()
                    except asyncio.CancelledError:
                        called_off.set()
                        raise
                    return make_json_resp(MATCH_OK, url=target_url)

                return post, probed, let_go, called_off

            transport._session_ids[url] = "s1"  # the handshake is done with: one probe per routing
            post, probed, let_go, _ = held_probe()
            mock = AsyncMock()
            mock.post.side_effect = post
            transport._http = mock
            first = asyncio.ensure_future(autoopen._resolve_route(project))
            second = asyncio.ensure_future(autoopen._resolve_route(project))
            await asyncio.wait_for(probed.wait(), 5)
            assert list(autoopen._inflight_routes) == [norm], autoopen._inflight_routes
            assert mock.post.call_count == 1, f"both wait on one probe, got {mock.post.call_count}"

            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            assert norm in autoopen._inflight_routes, "one waiter is left: the probe goes on"
            let_go.set()
            assert await asyncio.wait_for(second, 5) == (url, None)
            assert autoopen._inflight_routes == {}, "the routing is forgotten once it is over"
            assert cache._route_cache[norm] == url
            assert mock.post.call_count == 1, "nothing was probed again for the second waiter"
            print(f"  {P} one of two waiters cancelled: the other got the route from the one probe")

            # Now the last one gives up as well: the shared probe is called off rather
            # than left to finish for nobody, and nothing is routed or kept.
            other = _fake_path("project_b")
            other_norm = cache._norm(other)
            post, probed, _, called_off = held_probe()
            mock = AsyncMock()
            mock.post.side_effect = post
            transport._http = mock
            third = asyncio.ensure_future(autoopen._resolve_route(other))
            fourth = asyncio.ensure_future(autoopen._resolve_route(other))
            await asyncio.wait_for(probed.wait(), 5)
            third.cancel()
            with pytest.raises(asyncio.CancelledError):
                await third
            assert other_norm in autoopen._inflight_routes, "one waiter is left: the probe goes on"
            assert not called_off.is_set()
            fourth.cancel()
            with pytest.raises(asyncio.CancelledError):
                await fourth
            await asyncio.wait_for(called_off.wait(), 5)
            assert autoopen._inflight_routes == {}, "the shared routing is forgotten with its last waiter"
            assert other_norm not in cache._route_cache
            print(f"  {P} the last waiter gone: the shared probe is called off, nothing routed or kept")

            # The same for an opening: the last caller to give up calls it off, so that
            # no router task goes on waiting for an IDE that nobody asks for any more.
            with tempfile.TemporaryDirectory() as opened:
                svc = service_project(opened)
                root = Path(opened) / "config"
                recent_config(root, "GoLand2026.3", [(svc, 10)])
                ide = StartableIde(64422, svc, tools=IDE_TOOLS, opens="stall")
                with (
                    open_settings(root, opened, openTimeout=30),
                    started_ide(ide),
                    open_timing(_OPEN_POLL_SECONDS=0.01),
                ):
                    openings = [
                        asyncio.ensure_future(autoopen._open_project("GoLand", svc)) for _ in range(2)
                    ]
                    await asyncio.sleep(0.05)  # let both share the opening, and the IDE start
                    assert ide.launches == [("GoLand", svc)], "one start for both callers"
                    openings[0].cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await openings[0]
                    assert len(autoopen._opening) == 1, "one caller is left: the opening goes on"
                    openings[1].cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await openings[1]
                    await asyncio.sleep(0.05)  # the time the opening would have polled in
                    assert ide.launches == [("GoLand", svc)], "nothing was started again"
                    assert autoopen._opening == {}, "the opening is called off once nobody waits for it"
                    print(f"  {P} an opening too: called off with its last waiter, the IDE started once")

            # A shared task that is done, its done-callback not run yet in this very
            # tick, is not joined: a caller coming in now starts afresh, and gets
            # neither the result nor the failure of the one before.
            async def finished():
                return "the result of before"

            async def failed():
                raise RuntimeError("the failure of before")

            async def fresh():
                return "started afresh"

            done = asyncio.ensure_future(finished())
            await done
            assert await autoopen._wait_shared({"k": autoopen._Shared(done)}, "k", fresh) == "started afresh"
            print(f"  {P} a shared task that is done is not joined again: started afresh")
            broken = asyncio.ensure_future(failed())
            with pytest.raises(RuntimeError):
                await broken
            assert await autoopen._wait_shared({"k": autoopen._Shared(broken)}, "k", fresh) == "started afresh"
            print(f"  {P} nor one that failed: its failure is not handed out again")
            print()
        finally:
            settings.port_start, settings.port_count, settings.cache_path = old_start, old_count, old_cache_path
            reset()


# ── T85: callers that shared an opening are told of the new tools once ───────
async def test_t85_shared_opening_tells_the_client_once():
    print("T85: callers that shared one opening each note the indexing, and the client is told once")
    with tempfile.TemporaryDirectory() as tmp:
        svc = service_project(tmp)
        root = Path(tmp) / "config"
        recent_config(root, "GoLand2026.3", [(svc, 10)])
        ide = StartableIde(64422, svc, tools=IDE_TOOLS)
        session = _Session()
        with open_settings(root, tmp), started_ide(ide):
            results = await asyncio.gather(*(
                server.handle_call_tool(
                    "get_file_text_by_path", {"projectPath": str(svc)}, session=session
                )
                for _ in range(2)
            ))
            assert ide.launches == [("GoLand", svc)], "one opening for both calls"
            for result in results:
                assert result.is_error is False and len(result.content) == 2, result
                assert "GoLand" in result.content[1].text and "indexing" in result.content[1].text, result
            print(f"  {P} both callers got their result, each with the note of its own")
            assert session.told == [], "the result does not wait for the announcement"
            await finish_background()
            assert session.told == ["tools/list_changed"], session.told
            listings = [rpc for _, rpc in ide.requests if rpc["method"] == "tools/list"]
            assert len(listings) == 1, f"one refresh of the list for the session, got {len(listings)}"
            print(f"  {P} one tools/list refresh in the background, one tools/list_changed to the session")

            # Another session is told by a refresh of its own, the notice going to the
            # session handed in; one already running for a session and an IDE is not
            # started again.
            ide.tools = [*IDE_TOOLS, {"name": "get_run_context", "inputSchema": {"type": "object"}}]
            ide_url = f"http://127.0.0.1:{ide.port}/stream"
            one, two = _Session(), _Session()
            server._announce_in_background(one, ide_url)
            server._announce_in_background(two, ide_url)
            server._announce_in_background(two, ide_url)
            await finish_background()
            assert one.told == ["tools/list_changed"], one.told
            assert two.told == ["tools/list_changed"], two.told
            listings = [rpc for _, rpc in ide.requests if rpc["method"] == "tools/list"]
            assert len(listings) == 3, f"one refresh per session, not per call: {len(listings)}"
            assert server._announcing == {}, "the refreshes are forgotten once they are done"
            print(f"  {P} a second session: a refresh and a notice of its own; a running one is not restarted")

            # Two IDEs ready one after the other, for calls of the same session: the
            # second is not taken for the first, and each has the list refreshed for it.
            other_url = f"http://127.0.0.1:{ide.port + 1}/stream"
            server._announce_in_background(two, ide_url)
            server._announce_in_background(two, other_url)
            assert len(server._announcing) == 2, "the second IDE's refresh was dropped for the first's"
            await finish_background()
            listings = [rpc for _, rpc in ide.requests if rpc["method"] == "tools/list"]
            assert len(listings) == 5, f"a refresh for each IDE, not one per session: {len(listings)}"
            assert server._announcing == {}, "the refreshes are forgotten once they are done"
            print(f"  {P} one session, two IDEs ready: a refresh for each, neither dropped")

        # Staggered completion of two calls that shared one opening still refreshes the
        # list only once, even after the first refresh has already finished and been
        # removed from _announcing.
        with tempfile.TemporaryDirectory() as tmp2:
            reset()
            svc2 = service_project(tmp2)
            root2 = Path(tmp2) / "config"
            recent_config(root2, "GoLand2026.3", [(svc2, 10)])
            ide2 = StartableIde(64422, svc2, tools=IDE_TOOLS)
            session2 = _Session()
            second_started = asyncio.Event()
            release_second = asyncio.Event()
            orig_post = ide2.post
            tool_calls = 0

            async def staggered_post(target_url, **kw):
                nonlocal tool_calls
                rpc = kw["json"]
                if rpc["method"] == "tools/call" and rpc["params"]["name"] != "get_repositories":
                    tool_calls += 1
                    if tool_calls == 2:
                        second_started.set()
                        await release_second.wait()
                return await orig_post(target_url, **kw)

            ide2.post = staggered_post
            with open_settings(root2, tmp2), started_ide(ide2):
                first = asyncio.ensure_future(
                    server.handle_call_tool(
                        "get_file_text_by_path", {"projectPath": str(svc2)}, session=session2
                    )
                )
                second = asyncio.ensure_future(
                    server.handle_call_tool(
                        "get_file_text_by_path", {"projectPath": str(svc2)}, session=session2
                    )
                )
                await first
                await second_started.wait()
                await finish_background()
                assert server._announcing == {}, server._announcing
                release_second.set()
                await second
                await finish_background()
                assert ide2.launches == [("GoLand", svc2)], ide2.launches
                listings = [rpc for _, rpc in ide2.requests if rpc["method"] == "tools/list"]
                assert len(listings) == 1, f"expected 1 refresh for staggered shared opening, got {len(listings)}"
                print(f"  {P} staggered completion after one opening: still only one background refresh")

                # Interleaved open IDs (1 -> 2 -> 1 -> 2) never regress and only refresh twice.
                ide2_url = f"http://127.0.0.1:{ide2.port}/stream"
                seq_session = _Session()
                before_count = len([rpc for _, rpc in ide2.requests if rpc["method"] == "tools/list"])
                for oid in (1, 2, 1, 2):
                    server._announce_in_background(seq_session, ide2_url, open_id=oid)
                    await finish_background()
                after_count = len([rpc for _, rpc in ide2.requests if rpc["method"] == "tools/list"])
                assert after_count - before_count == 2, f"expected 2 refreshes for 1->2->1->2, got {after_count - before_count}"
                assert server._announced_open_id[(seq_session, ide2_url)] == 2
                print(f"  {P} interleaved open IDs 1->2->1->2: only two refreshes, no regression")

                # A newer open ID (4) arriving while open ID 3's refresh is still running
                # triggers exactly one follow-up refresh once 3 finishes.
                list_started = asyncio.Event()
                release_list = asyncio.Event()
                orig_side_effect = transport._http.post.side_effect
                list_hits = 0

                async def blocking_list_post(target_url, **kw):
                    nonlocal list_hits
                    if kw["json"]["method"] == "tools/list":
                        list_hits += 1
                        if list_hits == 1:
                            list_started.set()
                            await release_list.wait()
                    return await orig_side_effect(target_url, **kw)

                transport._http.post.side_effect = blocking_list_post
                server._announce_in_background(seq_session, ide2_url, open_id=3)
                await asyncio.wait_for(list_started.wait(), timeout=5.0)
                server._announce_in_background(seq_session, ide2_url, open_id=4)
                assert server._pending_open_id[(seq_session, ide2_url)] == 4
                release_list.set()
                await finish_background()
                assert list_hits == 2, f"expected follow-up refresh for open_id=4, got {list_hits}"
                assert server._announced_open_id[(seq_session, ide2_url)] == 4
                assert (seq_session, ide2_url) not in server._pending_open_id
                print(f"  {P} overlapping open IDs 3 then 4: follow-up refresh runs once 3 finishes")
    print()


# ── T86: a known IDE that does not answer holds up nobody ────────────────────
async def test_t86_busy_known_ide_does_not_hold_up_another_with_the_project():
    print("T86: a known IDE that does not answer holds up neither the other IDEs nor the call")
    project = _fake_path("project_a")
    old_start, old_count, old_cache_path = settings.port_start, settings.port_count, settings.cache_path
    settings.port_start, settings.port_count = 9942, 2  # 9942 is known and stuck; 9943 has the project
    stuck_url = "http://127.0.0.1:9942/stream"
    match_url = "http://127.0.0.1:9943/stream"

    def answering(stuck):
        """A post for the IDE client: 9943 shakes hands and has the project; the known 9942 is ``stuck``."""

        async def post(target_url, **kw):
            rpc = kw["json"]
            if target_url == match_url:  # not met before: it shakes hands, then has the project
                if rpc["method"] == "initialize":
                    return make_init_resp(url=target_url)
                if rpc["method"] == "notifications/initialized":
                    return make_notif_resp(url=target_url)
                return make_json_resp(MATCH_OK, url=target_url)
            if stuck == "stall":
                raise httpx.ReadTimeout("stalled", request=req(9942))
            await asyncio.sleep(3600)  # the connection is made, and no answer comes

        return post

    with tempfile.TemporaryDirectory() as tmp:
        settings.cache_path = Path(tmp) / "cache.json"
        try:
            for label, budget, timeout, stuck in (
                ("stalls, within the probe timeout", 5.0, 0.05, "stall"),
                ("stalls, with the probe timeout off", 5.0, None, "stall"),
                ("stalls, with the probe budget off", None, 0.05, "stall"),
                ("takes the connection and never answers, both off", None, None, "hang"),
            ):
                reset()
                transport._session_ids[stuck_url] = "s1"  # a session is held there: a known IDE

                mock = AsyncMock()
                mock.post.side_effect = answering(stuck)
                transport._http = mock
                with probe_timing(budget=budget, timeout=timeout):
                    started = time.monotonic()
                    result_url = await asyncio.wait_for(autoopen._route(project), 5)
                    elapsed = time.monotonic() - started
                assert result_url == match_url, (label, result_url)
                assert elapsed < 2.0, (label, f"{elapsed:.2f}s, with a budget of {budget}s or none at all")
                asked = [call.args[0] for call in mock.post.call_args_list]
                assert asked[0] == stuck_url, (label, "the known IDE is asked first")
                assert stuck_url in asked, (label, "the known IDE was not probed")
                print(
                    f"  {P} {label}: routed to the other IDE after {elapsed * 1000:.0f}ms, "
                    f"the known one asked {asked.count(stuck_url)}x"
                )
            print()
        finally:
            settings.port_start, settings.port_count, settings.cache_path = old_start, old_count, old_cache_path
            reset()


# Discovered-instance helpers: the file a running IDE writes, and several IDEs at once.
def discovery_instance(root, number, mcp_server_url, product="GoLand2026.3", projects=(), **extra):
    """Write <root>/discovery/<number>-ide-instance.json as a running IDE does; return its path.

    The record's ``pid`` is ``number``, the IDE is ``product`` by its configuration
    directory, which is how the router tells it, and ``projects`` are its
    ``openProjectPaths``. With ``mcp_server_url`` None the IDE's MCP server is off, and
    no URL is written, as such an IDE writes none. ``extra`` go on top of the record,
    ``pid`` included, for files that are damaged or incomplete.
    """
    directory = Path(root) / "discovery"
    directory.mkdir(parents=True, exist_ok=True)
    product_name = {"IntelliJIdea": "IntelliJ IDEA"}.get(product.split("20")[0], product.split("20")[0])
    data = {
        "url": "http://127.0.0.1:63345",
        "pid": number,
        "paths": {"config": str(Path(root) / product)},
        "ideInfo": {"productCode": "XX", "productName": product_name, "buildNumber": "XX-263.9005.82"},
        "properties": {"openProjectPaths": [str(path) for path in projects]},
    }
    if mcp_server_url is not None:
        data["properties"]["mcpServerUrl"] = mcp_server_url
    data.update(extra)
    file = directory / f"{number}-ide-instance.json"
    file.write_text(json.dumps(data), encoding="utf-8")
    return file


def serving(*ides):
    """A post for the IDE client that answers each request from the IDE with that port.

    A port none of the ``ides`` is on has nothing listening, and refuses the connection.
    Returns the mock, which records every request the router sends.
    """
    mock = AsyncMock()

    async def post(target_url, **kw):
        for ide in ides:
            if target_url == f"http://127.0.0.1:{ide.port}/stream":
                return await ide.post(target_url, **kw)
        raise httpx.ConnectError("refused", request=httpx.Request("POST", target_url))

    mock.post.side_effect = post
    transport._http = mock
    return mock


# ── T87: running IDEs are found through their discovery files, next to IDEs without them ──
async def test_t87_running_ides_are_found_through_their_discovery_files():
    print("T87: running IDEs are found through their discovery files, next to IDEs that write none")
    with tempfile.TemporaryDirectory() as tmp:
        svc = service_project(tmp)
        above = svc.parent  # the folder the project sits in
        root = Path(tmp) / "config"
        ide_config(root, "GoLand2026.3", enableMcpServer="true")  # on 64422, the port its file names too
        ide_config(root, "WebStorm2026.3", enableMcpServer="true")  # an older IDE: no file, 64542
        goland_url = "http://127.0.0.1:64422/stream"
        idea_url = "http://[::1]:64342/stream"  # the other loopback family, as its file names it
        webstorm_url = "http://127.0.0.1:64542/stream"
        discovery_instance(root, 4242, goland_url, projects=[above])
        discovery_instance(root, 4243, idea_url, product="IntelliJIdea2026.3", projects=[_fake_path("elsewhere")])
        config = cache_config(tmp, autoDiscoverPorts=True, jetbrainsConfigDir=str(root))
        goland = StartableIde(64422, _fake_path("other"))  # running, with another project open
        webstorm = StartableIde(64542, svc, tools=IDE_TOOLS)  # the older IDE, which has this one
        reset()
        try:
            with settings_from(config, **NO_ENV), patch.object(ports, "_pid_alive", return_value=True):
                found = {instance.url: instance for instance in ports._read_discovery_instances()}
                assert set(found) == {goland_url, idea_url}, found
                assert found[goland_url].product == "GoLand" and found[goland_url].open_projects == (str(above),)
                assert found[idea_url].product == "IntelliJIdea", "by its configuration directory, not its product name"
                print(f"  {P} both files read: the URL as written, the IDE by its configuration directory, the open projects")

                # GoLand's port is named by its file and by its configuration alike: once.
                assert ports._candidate_urls() == [idea_url, goland_url, webstorm_url], ports._candidate_urls()
                assert ports._candidate_ports() == [64342, 64422, 64542]
                assert ports._urls_of_ide("GoLand") == [goland_url]
                assert ports._urls_of_ide("WebStorm") == [webstorm_url], "no file: its configuration alone"
                assert ports._urls_of_ide("IntelliJIdea") == [idea_url]
                print(f"  {P} the candidates: the files' URLs as written, IPv6 included, and the older IDE's port, each once")

                # The order the probes start in: the IDE whose file names the project or a
                # folder above it first, then an IDE the router knows, then the rest.
                transport._session_ids[webstorm_url] = "s1"
                assert discover._probe_order(ports._candidate_urls(), str(svc / "pkg")) == [
                    goland_url, webstorm_url, idea_url
                ]
                assert discover._probe_order(ports._candidate_urls(), _fake_path("unrelated")) == [
                    webstorm_url, idea_url, goland_url
                ]
                transport._session_ids.clear()
                print(f"  {P} probes start with the IDEs whose files name the project, then the known ones, then the rest")

                # An entry of openProjectPaths the router cannot read is skipped, not
                # held against the project: the one after it may name it.
                damaged = ports._IdeInstance(goland_url, "GoLand", ("/no/such\x00path", str(above)))
                assert discover._instance_has_project(damaged, cache._norm(str(svc / "pkg"))), \
                    "the path after the one that cannot be read"
                print(f"  {P} an openProjectPaths entry that cannot be read is skipped; the ones after it still count")

                # Routing: the project is the older IDE's, which no file names. The hinted
                # IDE is asked first and does not have it; every candidate is probed all the same.
                mock = serving(goland, webstorm)
                goland.running = webstorm.running = True
                assert await autoopen._route(str(svc)) == webstorm_url
                asked = [call.args[0] for call in mock.post.call_args_list]
                assert asked[0] == goland_url, asked[:3]
                assert {goland_url, idea_url, webstorm_url} <= set(asked), asked
                assert cache._route_cache[cache._norm(str(svc))] == webstorm_url
                print(f"  {P} routed to the older IDE that has the project, the hinted one having been asked first")
        finally:
            reset()
    print()


# ── T88: a discovery file that cannot be trusted is skipped, and the rest still count ──
def test_t88_damaged_discovery_files_are_skipped():
    print("T88: discovery files that are damaged, stale or point elsewhere are skipped")
    assert ports._pid_alive(os.getpid()) is True, "the test's own process runs"
    for no_pid in (0, -1, "4242", None, True):
        assert ports._pid_alive(no_pid) is False, no_pid
    # A pid more than a DWORD holds is no process': Windows would cut it down to
    # another's, and POSIX's kill takes no C int that large.
    too_large = 0x1_0000_0000
    assert ports._pid_alive(too_large) is False, too_large
    assert ports._pid_alive_windows(too_large) is False, too_large
    assert ports._mcp_server_url("http://[::1]:64342/stream") == "http://[::1]:64342/stream"
    assert ports._mcp_server_url("http://127.0.0.1:0/stream") is None

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "config"
        good = "http://127.0.0.1:64422/stream"
        discovery_instance(root, 4243, good)
        on_localhost = "http://localhost:64342/stream"  # this machine too, under its name
        discovery_instance(root, 4251, on_localhost)
        # Left behind by an IDE that has quit since.
        discovery_instance(root, 9999, "http://127.0.0.1:64399/stream")
        # Damaged in the ways a file can be.
        directory = root / "discovery"
        (directory / "1-ide-instance.json").write_text("{not json", encoding="utf-8")
        (directory / "2-ide-instance.json").write_text("[1, 2, 3]", encoding="utf-8")
        (directory / "3-ide-instance.json").write_text(json.dumps({"pid": 4243}), encoding="utf-8")
        discovery_instance(root, 4244, None)  # the IDE's MCP server is off: it writes no URL
        discovery_instance(root, 4245, "http://10.0.0.5:64342/stream")  # another machine
        discovery_instance(root, 4246, "https://127.0.0.1:64342/stream")  # not the scheme an IDE's server speaks
        discovery_instance(root, 4247, "http://127.0.0.1:70000/stream")  # no such port
        discovery_instance(root, 4248, "http://127.0.0.1/stream")  # no port at all
        discovery_instance(root, 4249, "ftp://127.0.0.1:64342/stream")
        discovery_instance(root, 4250, "http://user:pw@127.0.0.1:64342/stream")  # credentials: not the IDE's own address
        discovery_instance(root, 4252, "http://127.0.0.1:64342/stream", pid="4252")  # a pid that is not a number
        discovery_instance(root, 4253, 42)  # a URL that is not a string

        with settings_with_discovery(root), patch.object(ports, "_pid_alive", side_effect=lambda pid: pid != 9999):
            urls = [instance.url for instance in ports._read_discovery_instances()]
            assert urls == [good, on_localhost], urls
            print(f"  {P} unreadable, no properties, a pid that is gone or no pid, no URL, another host,")
            print(f"  {P}   another scheme, no port or none in range, credentials: all left out")
            print(f"  {P} the IDE on localhost counts, as one on 127.0.0.1 does")
            assert ports._candidate_urls() == [on_localhost, good], "by port"
            print(f"  {P} with nothing else installed, the two are the candidates, and no default range")

        # With nothing valid left, and no IDE configuration either, there is nothing to
        # go by: the default port range.
        stale = Path(tmp) / "stale"
        discovery_instance(stale, 9999, "http://127.0.0.1:64399/stream")
        (stale / "discovery" / "1-ide-instance.json").write_text("{not json", encoding="utf-8")
        with settings_with_discovery(stale), patch.object(ports, "_pid_alive", return_value=False):
            assert ports._read_discovery_instances() == []
            assert ports._candidate_urls() == [f"http://127.0.0.1:{p}/stream" for p in range(64342, 64352)]
            print(f"  {P} nothing valid and no IDE configuration: the default port range\n")


# ── T89: with a port range given, or auto-discovery off, the files are not read ──
async def test_t89_discovery_files_are_not_read_with_an_explicit_port_range():
    print("T89: with an explicit port range, or auto-discovery off, the discovery files are left alone")
    with tempfile.TemporaryDirectory() as tmp:
        svc = service_project(tmp)
        root = Path(tmp) / "config"
        ide_config(root, "GoLand2026.3", enableMcpServer="true")
        recent_config(root, "GoLand2026.3", [(svc, 10)])
        moved = "http://127.0.0.1:64999/stream"  # the port a running GoLand took, outside any range here
        discovery_instance(root, 4242, moved, projects=[svc])
        configured = "http://127.0.0.1:64422/stream"

        # A port range given explicitly is probed as it is, files or no files.
        config = cache_config(tmp, autoDiscoverPorts=True, jetbrainsConfigDir=str(root), portCount=3)
        with settings_from(config, **NO_ENV), patch.object(ports, "_pid_alive", return_value=True):
            assert ports._candidate_urls() == [f"http://127.0.0.1:{p}/stream" for p in range(64342, 64345)]
            assert ports._urls_of_ide("GoLand") == [configured], "the IDE's own endpoints: its configuration alone"
            print(f"  {P} portCount given: that range, and nothing from the files")

        # Auto-discovery switched off: the default range, and the same for the IDE's own endpoints.
        config = cache_config(tmp, autoDiscoverPorts=False, jetbrainsConfigDir=str(root))
        with settings_from(config, **NO_ENV), patch.object(ports, "_pid_alive", return_value=True):
            assert ports._candidate_urls() == [f"http://127.0.0.1:{p}/stream" for p in range(64342, 64352)]
            assert ports._urls_of_ide("GoLand") == [configured]
            print(f"  {P} autoDiscoverPorts off: the default range, and nothing from the files")

        # autoOpen's check before starting an IDE goes on as before in both modes: an IDE
        # that has the project open on its configured port is routed to, not started
        # again, and the port only its file names is not asked.
        for changes in ({"portCount": 3}, {"autoDiscoverPorts": False}):
            ide = StartableIde(64422, svc, tools=IDE_TOOLS)
            with open_settings(root, tmp, **changes), patch.object(ports, "_pid_alive", return_value=True):
                reset()
                try:
                    mock = serving(ide)
                    ide.running = True
                    assert await autoopen._route(str(svc)) == configured, changes
                    assert ide.launches == [], changes
                    asked = {call.args[0] for call in mock.post.call_args_list}
                    assert configured in asked and moved not in asked, (changes, asked)
                finally:
                    reset()
        print(f"  {P} the IDE has the project on its configured port: routed to, not started; the file's port not asked\n")


# ── T90: a remote host is not given this machine's files; nothing to go by is the default range ──
def test_t90_remote_host_and_nothing_to_go_by():
    print("T90: a remote host is not given this machine's files; nothing to go by is the default range")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "config"
        ide_config(root, "GoLand2026.3", enableMcpServer="true")
        discovery_instance(root, 4242, "http://127.0.0.1:64999/stream", projects=[_fake_path("svc")])

        # A remote host: the files and the installed IDEs' configuration describe IDEs on
        # this machine and say nothing about it: the default range, on that host.
        remote = {"JBMCP_HOST": "10.0.0.5"}
        remote_default = [f"http://10.0.0.5:{p}/stream" for p in range(64342, 64352)]
        with settings_with_discovery(root, **remote), patch.object(ports, "_pid_alive", return_value=True):
            assert ports._candidate_urls() == remote_default, ports._candidate_urls()
            # The check before autoOpen is the IDE's own: it asks for the configured port there, as ever.
            assert ports._urls_of_ide("GoLand") == ["http://10.0.0.5:64422/stream"]
            print(f"  {P} a remote host: the default range there; this machine's files and configuration not applied")

        # The same with this machine's IDE switched off: that is no reason to probe nothing there.
        off_here = Path(tmp) / "off-here"
        ide_config(off_here, "GoLand2026.3", enableMcpServer="false")
        discovery_instance(off_here, 4242, None, projects=[_fake_path("svc")])
        with settings_with_discovery(off_here, **remote), patch.object(ports, "_pid_alive", return_value=True):
            assert ports._candidate_urls() == remote_default, ports._candidate_urls()
            print(f"  {P} an IDE switched off here: the remote host still gets the default range")

        # A remote host with nothing installed to go by: the default range, on that host.
        empty = Path(tmp) / "empty"
        discovery_instance(empty, 4242, "http://127.0.0.1:64999/stream")
        with settings_with_discovery(empty, **remote), patch.object(ports, "_pid_alive", return_value=True):
            assert ports._candidate_urls() == remote_default, ports._candidate_urls()
            print(f"  {P} a remote host with nothing to go by: the default range, on that host")

        # The other loopback family is this machine too: its files count, and a port put
        # next to that host is bracketed as a URL needs.
        with settings_with_discovery(root, JBMCP_HOST="::1"), patch.object(ports, "_pid_alive", return_value=True):
            expected = ["http://[::1]:64422/stream", "http://127.0.0.1:64999/stream"]
            assert ports._candidate_urls() == expected, ports._candidate_urls()
            assert ports._urls_of_ide("GoLand") == expected
            print(f"  {P} ::1 is this machine: the file's URL as written, the configured port as http://[::1]:...")

        # An installed IDE with its MCP server switched off, running or not, is not nothing
        # to go by: the range is not scanned in its place.
        off = Path(tmp) / "off"
        ide_config(off, "GoLand2026.3", enableMcpServer="false")
        discovery_instance(off, 4242, None, projects=[_fake_path("svc")])  # running, server off: no URL
        with settings_with_discovery(off), patch.object(ports, "_pid_alive", return_value=True):
            assert ports._read_discovery_instances() == []
            assert ports._candidate_ports() == []
            # Its own check still asks the port its configuration gives, as it always did;
            # that the server is switched off is what autoOpen reports before starting it.
            assert ports._urls_of_ide("GoLand") == ["http://127.0.0.1:64422/stream"]
            print(f"  {P} every IDE switched off: no port for discovery, and no default range in its place\n")


# ── T91: a starting IDE is found on the port its discovery file comes to name ──
async def test_t91_opening_follows_the_ide_into_its_discovery_file():
    print("T91: a started IDE is found through the discovery file it writes while starting")
    with tempfile.TemporaryDirectory() as tmp:
        svc = service_project(tmp)
        root = Path(tmp) / "config"
        recent_config(root, "GoLand2026.3", [(svc, 10)])
        file = root / "discovery" / "4242-ide-instance.json"
        taken = "http://127.0.0.1:64999/stream"  # outside the default range: only its file names it
        configured = "http://127.0.0.1:64422/stream"

        def writes_its_file():
            discovery_instance(root, 4242, taken, projects=[svc])

        # The IDE writes its file once it runs. Until then its port is in no file, and
        # the wait for the project reads the files again every few seconds.
        ide = StartableIde(64999, svc, tools=IDE_TOOLS, on_start=writes_its_file)
        with (
            open_settings(root, tmp),
            patch.object(ports, "_pid_alive", return_value=True),
            started_ide(ide),
            open_timing(_OPEN_POLL_SECONDS=0.01, _OPEN_PORT_REREAD_SECONDS=0.01),
        ):
            assert ports._urls_of_ide("GoLand") == [configured]
            assert await autoopen._resolve_route(str(svc)) == (taken, "GoLand")
            assert ide.launches == [("GoLand", svc)]
            assert ports._urls_of_ide("GoLand") == [configured, taken]
            print(f"  {P} started; its file appeared while waiting, and it was found on the port it took")

        # Running on such a port with the project open: reachable through it, and the
        # check before starting anything finds it there, also when its file appears
        # between the scan and that check, as it does for an IDE still starting.
        ide = StartableIde(64999, svc, tools=IDE_TOOLS)
        with open_settings(root, tmp), patch.object(ports, "_pid_alive", return_value=True), started_ide(ide):
            ide.running = True
            assert await autoopen._ide_reachable("GoLand") is True
            file.unlink()
            assert ports._urls_of_ide("GoLand") == [configured]
            ide.on_probe = writes_its_file  # asked on its configured port first: the file is there by the check
            assert await autoopen._resolve_route(str(svc)) == (taken, None)
            assert ide.launches == [], "found, not started again"
            print(f"  {P} running on such a port with the project open: routed to, and nothing started\n")


# ── T92: path settings take ~, and an empty one stays empty ────────────────────
def test_t92_path_settings_expand_the_home_directory():
    print("T92: path settings take ~, and an empty one stays empty")
    home = Path.home()
    with tempfile.TemporaryDirectory() as tmp:
        plain = str(Path(tmp).resolve())  # a path given as it is
        config = write_config(Path(tmp) / "config.json", {
            "cachePath": "~/cache/routes.json",
            "toolsCachePath": "~/cache/tools.json",
            "defaultProject": "~/projects/svc",
            "logFile": "~/logs/router.log",
            "jetbrainsConfigDir": "~/jetbrains-config",
            "ideForProject": {"~/projects/svc": "GoLand", plain: "PyCharm"},
            "openCommands": {
                "GoLand": ["~/bin/goland", "{project}", "--config", "~/goland.json"],
                "PyCharm": ["/usr/bin/pycharm.sh", "~"],
            },
        })
        with settings_from(config, **NO_ENV) as problems:
            assert problems == [], problems
            assert settings.cache_path == home / "cache" / "routes.json"
            assert settings.tools_cache_path == home / "cache" / "tools.json"
            assert Path(settings.default_project) == home / "projects" / "svc"
            assert Path(settings.log_file) == home / "logs" / "router.log"
            assert Path(settings.jetbrains_config_dir) == home / "jetbrains-config"
            assert settings.ide_for_project == {f"{home}/projects/svc": "GoLand", plain: "PyCharm"}
            # Expanding ~ preserves the separators in the rest of each argument.
            goland = f"{home}/bin/goland"
            goland_config = f"{home}/goland.json"
            assert settings.open_commands == {
                "GoLand": (goland, "{project}", "--config", goland_config),
                "PyCharm": ("/usr/bin/pycharm.sh", str(home)),
            }
            assert autoopen._launch_command("GoLand", Path(plain)) == [
                goland, plain, "--config", goland_config
            ]
            print(f"  {P} cachePath, toolsCachePath, defaultProject, logFile, jetbrainsConfigDir,")
            print(f"  {P}   ideForProject's keys and openCommands' arguments; {{project}} and plain paths as they were")

        # Empty stays empty: where a path is optional, it means "off".
        write_config(config, {"logFile": "", "jetbrainsConfigDir": "", "defaultProject": ""})
        with settings_from(config, **NO_ENV):
            assert settings.log_file == "" and settings.jetbrains_config_dir == "" and settings.default_project == ""
            print(f"  {P} \"\" stays \"\": logFile=\"\" is still no file logging")

        # The environment's paths take ~ too.
        env = NO_ENV | {
            "JBMCP_DEFAULT_PROJECT": "~/from-env",
            "JBMCP_LOG_FILE": "~/from-env.log",
            "JBMCP_JETBRAINS_CONFIG_DIR": "~/from-env-jb",
        }
        with settings_from(config, **env):
            assert Path(settings.default_project) == home / "from-env"
            assert Path(settings.log_file) == home / "from-env.log"
            assert Path(settings.jetbrains_config_dir) == home / "from-env-jb"
            print(f"  {P} the same from the environment\n")


# ── T93: every content block the protocol defines goes through as it came ─────
async def test_t93_every_content_block_is_passed_on():
    print("T93: every content block the protocol defines goes through as it came")
    reset()
    structured = {"answer": 42}
    result = await routed_call({
        "content": [
            {"type": "text", "text": "see attached"},
            {"type": "audio", "data": "AAAA", "mimeType": "audio/wav"},
            {"type": "resource_link", "name": "report", "uri": "file:///path/to/report.txt"},
        ],
        "structuredContent": structured,
        "isError": True,
        "_meta": {"origin": "ide"},
    })
    assert isinstance(result, types.CallToolResult), type(result)
    assert [block.type for block in result.content] == ["text", "audio", "resource_link"]
    audio = result.content[1]
    assert isinstance(audio, types.AudioContent) and audio.data == "AAAA", audio
    assert audio.mime_type == "audio/wav", audio
    link = result.content[2]
    assert isinstance(link, types.ResourceLink), link
    assert str(link.uri) == "file:///path/to/report.txt" and link.name == "report", link
    assert result.structured_content == structured
    assert result.is_error is True
    assert result.meta == {"origin": "ide"}, result.meta
    print(f"  {P} text, audio and resource_link blocks kept as typed content, in order")
    print(f"  {P} structuredContent, isError and _meta came through as the IDE gave them")

    # structuredContent is kept as an object only, and isError is set by true alone:
    # left to the SDK alone, a list would go through and a string would become true.
    result = await routed_call({"content": [{"type": "text", "text": "t"}], "structuredContent": [1], "isError": "yes"})
    assert result.structured_content is None and result.is_error is False, (result.structured_content, result.is_error)
    result = await routed_call({"content": [{"type": "text", "text": "t"}], "isError": True})
    assert result.is_error is True
    print(f"  {P} structuredContent kept only as an object; isError only when literally true")

    # No content at all, or none the SDK can read: the result goes on whole as JSON
    # text, with the two fields as above, so that nothing the IDE said is lost.
    for ide_result in (
        {"isError": True, "structuredContent": {"projects": []}},
        {"content": []},
        {"content": [{"type": "hologram", "data": "x"}]},
        {"content": [{"type": "image", "data": "AA"}]},  # no mimeType: the SDK cannot read it
    ):
        result = await routed_call(ide_result)
        assert len(result.content) == 1 and result.content[0].type == "text", ide_result
        assert json.loads(result.content[0].text) == ide_result, ide_result
        assert result.is_error is (ide_result.get("isError") is True), ide_result
        structured = ide_result.get("structuredContent")
        assert result.structured_content == (structured if isinstance(structured, dict) else None), ide_result
    print(f"  {P} no content, or a block the SDK cannot read: the result as JSON text\n")


# Two IDEs on these ports, each asked for its list; what each gives is in ``lists``.
_TWO_PORTS = (9961, 9962)
_CLEAR_MS = {
    "type": "object",
    "properties": {"timeout": {"type": "integer", "description": "Timeout in milliseconds"}},
}
_UNCLEAR_MS = {
    "type": "object",
    "properties": {"timeout": {"type": "integer", "description": "Retry timeout count"}},
}
_NO_TIMEOUT = {"type": "object", "properties": {"projectPath": {"type": "string"}}}


def _port_of(url):
    return int(url.rsplit(":", 1)[1].split("/")[0])


def logged(mocked, text):
    """The calls made to a mocked log method whose message holds ``text``."""
    return [call for call in mocked.call_args_list if text in call.args[0]]


def no_ide_answers():
    """No port can be connected to: no IDE is running, as far as the router can tell."""
    async def refused(target_url, **kw):
        raise httpx.ConnectError("refused", request=httpx.Request("POST", target_url))

    mock = AsyncMock()
    mock.post.side_effect = refused
    transport._http = mock


@contextmanager
def two_ides(lists):
    """Two IDEs, on ``_TWO_PORTS``, that give what ``lists`` says for their port.

    A port whose entry is the string ``silent`` accepts the connection and then says
    nothing in time. Yields a function that lists the tools, both IDEs taken as known.
    """
    old_start, old_count = settings.port_start, settings.port_count
    settings.port_start, settings.port_count = _TWO_PORTS[0], len(_TWO_PORTS)
    for port in _TWO_PORTS:
        transport._session_ids[f"http://127.0.0.1:{port}/stream"] = "s1"

    async def answer(target_url, **kw):
        if lists[_port_of(target_url)] == "silent":
            raise httpx.ReadTimeout("frozen", request=httpx.Request("POST", target_url))
        return make_json_resp({"tools": lists[_port_of(target_url)]}, url=target_url)

    mock = AsyncMock()
    mock.post.side_effect = answer
    transport._http = mock
    try:
        yield server.handle_list_tools
    finally:
        settings.port_start, settings.port_count = old_start, old_count
        reset()


def _timed(name, schema):
    return {"name": name, "inputSchema": schema}


# ── T94: a complete refresh rebuilds the record of timeout semantics ───────────
async def test_t94_complete_refresh_rebuilds_timeout_record():
    print("T94: a complete refresh rebuilds the record of timeout semantics")
    with tempfile.TemporaryDirectory() as tmp:
        lists = {}
        with settings_from(cache_config(tmp), **NO_ENV):
            with two_ides(lists) as listing:
                # Every IDE answers, and one of them gives the unit as unclear: the
                # tool is unclear for the router, whichever port that one is on.
                for first in (_CLEAR_MS, _UNCLEAR_MS):
                    transport._timeout_is_ms.clear()  # as a router that has just started
                    lists.update({9961: [_timed("run", first)], 9962: [_timed("run", _UNCLEAR_MS if first is _CLEAR_MS else _CLEAR_MS)]})
                    with patch.object(transport.log, "warning") as warned:
                        await listing()
                    assert transport._timeout_is_ms == {"run": False}, transport._timeout_is_ms
                    assert len(logged(warned, "unclear semantics")) == 1, warned.call_args_list
                print(f"  {P} one unclear definition makes the tool unclear, whatever the port order; warned once")

                # A complete round with every definition clear restores the tool.
                lists.update({9961: [_timed("run", _CLEAR_MS)], 9962: [_timed("run", _CLEAR_MS)]})
                with patch.object(transport.log, "warning") as warned:
                    await listing()
                assert transport._timeout_is_ms == {"run": True}, transport._timeout_is_ms
                assert logged(warned, "unclear semantics") == []
                read_timeout = transport._resolve_tool_read_timeout("run", {"timeout": 1000})
                assert read_timeout == 6.0, read_timeout  # the second, plus the grace
                print(f"  {P} a complete round with the unit clear in every definition restores it")

                # Clear before and unclear now: that is news, and said once more.
                lists.update({9961: [_timed("run", _CLEAR_MS)], 9962: [_timed("run", _UNCLEAR_MS)]})
                with patch.object(transport.log, "warning") as warned:
                    await listing()
                assert transport._timeout_is_ms == {"run": False}
                assert len(logged(warned, "unclear semantics")) == 1, warned.call_args_list
                print(f"  {P} clear before and unclear now: warned once more")

                # A tool without the argument any more, or one not offered any more,
                # is no longer classified: the record is rebuilt, never added to.
                lists.update({9961: [_timed("run", _NO_TIMEOUT)], 9962: []})
                await listing()
                assert transport._timeout_is_ms == {}, transport._timeout_is_ms
                print(f"  {P} a tool that lost the argument, or that is gone, is dropped from the record\n")


# ── T95: an IDE that is not heard from keeps its word on a tool's timeout ──────
async def test_t95_silent_ide_keeps_its_unclear_verdict():
    print("T95: an IDE that is not heard from keeps its word on a tool's timeout")
    with tempfile.TemporaryDirectory() as tmp:
        lists = {}
        with settings_from(cache_config(tmp), **NO_ENV):
            with two_ides(lists) as listing:
                # Both answer: the second's unit is unclear, and that is the verdict.
                lists.update({9961: [_timed("run", _CLEAR_MS)], 9962: [_timed("run", _UNCLEAR_MS)]})
                await listing()
                assert transport._timeout_is_ms == {"run": False}

                # The second is there but says nothing in time. The first's clear
                # definition does not overrule it, whether the tool comes from that IDE
                # or, with the first not offering it, from the file.
                for first_gives in ([_timed("run", _CLEAR_MS)], [_timed("other", _CLEAR_MS)]):
                    lists.update({9961: first_gives, 9962: "silent"})
                    with patch.object(transport.log, "warning") as warned:
                        tools = await listing()
                    assert "run" in [tool.name for tool in tools], [tool.name for tool in tools]
                    assert transport._timeout_is_ms["run"] is False, transport._timeout_is_ms
                    assert logged(warned, "unclear semantics") == [], warned.call_args_list
                    read_timeout = transport._resolve_tool_read_timeout("run", {"timeout": 1000})
                    assert read_timeout is transport._TIMEOUT_UNSET, read_timeout
                print(f"  {P} the unclear verdict stays, from the IDE or from the file; no timeout derived")

                # Heard from again, and clear: the round is complete and settles it.
                # (other went with the IDEs that no longer offer it.)
                lists.update({9961: [_timed("run", _CLEAR_MS)], 9962: [_timed("run", _CLEAR_MS)]})
                await listing()
                assert transport._timeout_is_ms == {"run": True}, transport._timeout_is_ms
                print(f"  {P} heard from again, the complete round settles it")

                # A malformed tools/list result (missing "tools" key) must also be treated
                # as silent so it neither clears an existing conflict nor drops cached tools.
                lists.update({
                    9961: [_timed("run", _CLEAR_MS)],
                    9962: [_timed("run", _UNCLEAR_MS), {"name": "only_on_second", "inputSchema": {"type": "object"}}],
                })
                await listing()
                assert transport._timeout_is_ms == {"run": False}

                async def missing_tools_answer(target_url, **kw):
                    if _port_of(target_url) == 9962:
                        return make_json_resp({}, url=target_url)
                    return make_json_resp({"tools": [_timed("run", _CLEAR_MS)]}, url=target_url)

                transport._http.post.side_effect = missing_tools_answer
                with warnings_logged() as loud:
                    tools = await listing()
                assert "only_on_second" in [tool.name for tool in tools], [tool.name for tool in tools]
                assert transport._timeout_is_ms["run"] is False, transport._timeout_is_ms
                assert any("no tools list" in msg for _, msg in loud), loud
                print(f"  {P} malformed tools/list result keeps conflict snapshot and cached tools\n")


# ── T96: with no IDE answering, the file restores the record as far as it can ─
async def test_t96_offline_list_restores_timeout_record():
    print("T96: with no IDE answering, the file restores the record as far as it can")
    with tempfile.TemporaryDirectory() as tmp:
        lists = {}
        with settings_from(cache_config(tmp), **NO_ENV):
            with two_ides(lists) as listing:
                lists.update({9961: [_timed("run", _CLEAR_MS)], 9962: [_timed("run", _UNCLEAR_MS)]})
                await listing()
                assert transport._timeout_is_ms == {"run": False}
                no_ide_answers()  # while the record of the conflict above still stands
                assert [tool.name for tool in await server.handle_list_tools()] == ["run"]
                assert transport._timeout_is_ms == {"run": False}, transport._timeout_is_ms
                print(f"  {P} a conflict recorded before is not washed clean by the file's one definition")
                reset()  # a router that has just started has only the file to go by
                assert [tool.name for tool in await server.handle_list_tools()] == ["run"]
                assert transport._timeout_is_ms == {"run": True}, transport._timeout_is_ms
                read_timeout = transport._resolve_tool_read_timeout("run", {"timeout": 1000})
                assert read_timeout == 6.0, read_timeout
                print(f"  {P} with nothing recorded before, the file's definition is what there is\n")


# ── T97: the stand-in alone is no tool list, and leaves the record as it is ────
async def test_t97_stand_in_leaves_timeout_record_alone():
    print("T97: the stand-in alone is no tool list, and leaves the record as it is")
    with tempfile.TemporaryDirectory() as tmp:
        opening = cache_config(tmp, autoOpen=True, openCommands={"GoLand": OPEN_COMMAND})
        with settings_from(opening, **NO_ENV):
            no_ide_answers()  # no IDE, and no file: nothing but the stand-in to offer
            reset()
            transport._timeout_is_ms["run"] = False
            before = transport._timeout_is_ms
            assert [tool.name for tool in await server.handle_list_tools()] == ["open_project"]
            assert transport._timeout_is_ms is before, (transport._timeout_is_ms, before)
            assert before == {"run": False}
            print(f"  {P} open_project offered alone: the record is the very same, untouched\n")


# ── T98: a listing that fails leaves the record of timeout semantics as it was ──
async def test_t98_failed_listing_keeps_timeout_record():
    print("T98: a listing that fails leaves the record of timeout semantics as it was")
    with tempfile.TemporaryDirectory() as tmp:
        with settings_from(cache_config(tmp), **NO_ENV):  # Auto-Open off
            no_ide_answers()  # no IDE, and no file: the listing fails
            reset()
            transport._timeout_is_ms["run"] = False
            before = transport._timeout_is_ms
            with pytest.raises(RuntimeError):
                await server.handle_list_tools()
            assert transport._timeout_is_ms is before
            # Failing before an IDE is even asked: the same.
            with patch.object(ports, "_candidate_urls", side_effect=OSError("no candidates")):
                with pytest.raises(OSError):
                    await server.handle_list_tools()
            assert transport._timeout_is_ms is before
            print(f"  {P} a listing that raises, before or after asking the IDEs: the record stays\n")


# ── T99: one tool given with two inputSchemas is logged, the first kept ─────────
async def test_t99_tool_given_with_two_schemas_is_logged():
    print("T99: one tool given with two inputSchemas is logged, the first kept")
    schema = {"type": "object", "properties": {"q": {"type": "string"}}}
    wider = {"type": "object", "properties": {"q": {"type": "string"}, "limit": {"type": "integer"}}}
    with tempfile.TemporaryDirectory() as tmp:
        lists = {}
        with settings_from(cache_config(tmp), **NO_ENV):
            with two_ides(lists) as listing:
                lists.update({9961: [_timed("search", schema)], 9962: [_timed("search", wider)]})
                with patch.object(server.log, "debug") as debugged:
                    tools = await listing()
                assert [tool.name for tool in tools] == ["search"]
                assert tools[0].input_schema == schema, tools[0].input_schema
                (told,) = logged(debugged, "inputSchema differs")
                assert told.args[1:] == ("search", "http://127.0.0.1:9961/stream", "http://127.0.0.1:9962/stream"), told
                print(f"  {P} said at DEBUG: the tool, the endpoint kept and the one ignored")
                # The same definition from both: nothing to tell.
                lists.update({9961: [_timed("search", schema)], 9962: [_timed("search", dict(schema))]})
                with patch.object(server.log, "debug") as debugged:
                    await listing()
                assert logged(debugged, "inputSchema differs") == []
                print(f"  {P} the same schema from both: nothing to tell\n")


def _timings(mocked, prefix):
    """The arguments of the calls to ``mocked`` whose message starts with ``prefix``.

    Each is (format, subject, elapsed_ms), as the router logs a duration.
    """
    return [
        call.args
        for call in mocked.call_args_list
        if call.args[0].startswith(prefix) and "elapsed_ms=" in call.args[0]
    ]


# ── T100: routing and tool calls say at DEBUG how long they took ──────────────
async def test_t100_routing_and_calls_say_how_long_they_took():
    print("T100: routing and tool calls say at DEBUG how long they took")
    with tempfile.TemporaryDirectory() as tmp:
        with settings_from(cache_config(tmp), **NO_ENV):
            with stub_ide(IDE_TOOLS):
                project = _fake_path("project_a")
                with patch.object(autoopen.log, "debug") as debugged:
                    url, _ = await autoopen._resolve_route(project)
                assert url == "http://127.0.0.1:9963/stream"
                (routing,) = _timings(debugged, "Routing ")
                assert routing[:2] == ("Routing %s: elapsed_ms=%.2f", project) and routing[2] >= 0.0, routing
                print(f"  {P} routing logs elapsed_ms at DEBUG")

                with patch.object(server.log, "debug") as debugged:
                    await server.handle_call_tool("get_repositories", {"projectPath": project})
                (call,) = _timings(debugged, "tool=")
                assert call[:2] == ("tool=%s: elapsed_ms=%.2f", "get_repositories") and call[2] >= 0.0, call
                print(f"  {P} a tool call logs elapsed_ms at DEBUG")

                # A call that fails is timed all the same.
                async def no_route(_project_path):
                    raise RuntimeError("no IDE has it")

                with patch.object(autoopen, "_resolve_route", no_route):
                    with patch.object(server.log, "debug") as debugged:
                        with pytest.raises(RuntimeError):
                            await server.handle_call_tool("get_repositories", {"projectPath": project})
                (failed,) = _timings(debugged, "tool=")
                assert failed[0] == "tool=%s: elapsed_ms=%.2f", failed
                print(f"  {P} a call that fails is timed too\n")


# ── outputSchema of a tool that several IDEs offer ───────────────────────────
# What two IDEs may each say of one tool's output. A client's SDK validates the
# structuredContent of a CallToolResult against the outputSchema it was given, while
# the call goes to whichever IDE has the project open. The list a client gets may
# therefore carry an outputSchema only where every IDE offering the tool says the same.
_OUT_A = {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"]}
_OUT_B = {"type": "object", "properties": {"b": {"type": "integer"}}, "required": ["b"]}
_THREE_PORTS = (9961, 9962, 9963)


def _tooled(name, output=None, **fields):
    """A tool definition as an IDE gives it; with ``output`` it declares that outputSchema."""
    tool = {"name": name, "inputSchema": {"type": "object"}, **fields}
    if output is not None:
        tool["outputSchema"] = output
    return tool


def _schema_key(schema):
    """``schema`` the way the router records it: canonical JSON, None for no schema."""
    return None if schema is None else json.dumps(schema, sort_keys=True)


@contextmanager
def port_range(start, count):
    """Probe the ``count`` ports from ``start`` and no others, for the duration of the block."""
    old_start, old_count = settings.port_start, settings.port_count
    settings.port_start, settings.port_count = start, count
    try:
        yield
    finally:
        settings.port_start, settings.port_count = old_start, old_count


@contextmanager
def ides_on(ports_, lists):
    """IDEs on ``ports_`` that answer ``tools/list`` with what ``lists`` says for their port.

    Every IDE is taken as known, so no handshake is asked of it. A port whose entry is
    the string ``silent`` is there but says nothing in time. Yields the router's
    handle_list_tools; enter it inside ``settings_from``, after the settings are loaded.
    """
    with port_range(ports_[0], ports_[-1] - ports_[0] + 1):
        reset()
        for port in ports_:
            transport._session_ids[f"http://127.0.0.1:{port}/stream"] = "s1"

        async def answer(target_url, **kw):
            given = lists.get(_port_of(target_url), [])
            if given == "silent":
                raise httpx.ReadTimeout("frozen", request=httpx.Request("POST", target_url))
            return make_json_resp({"tools": given}, url=target_url)

        mock = AsyncMock()
        mock.post.side_effect = answer
        transport._http = mock
        try:
            yield server.handle_list_tools
        finally:
            reset()


# ── T101: a tool one IDE offers keeps the outputSchema that IDE gave ─────────
async def test_t101_one_ide_output_schema_is_kept():
    print("T101: a tool's outputSchema is kept when one IDE offers the tool")
    with tempfile.TemporaryDirectory() as tmp:
        lists = {9961: [_tooled("lookup", _OUT_A)]}
        with settings_from(cache_config(tmp), **NO_ENV):
            with ides_on((9961,), lists) as listing:
                (tool,) = await listing()
                assert tool.name == "lookup"
                assert tool.output_schema == _OUT_A, tool.output_schema
                assert server._listed_output_schemas == {"lookup": _schema_key(_OUT_A)}
                print(f"  {P} the one definition is offered with its outputSchema as it came\n")


# ── T102: the same outputSchema from every IDE offering the tool is kept ─────
async def test_t102_same_output_schema_from_both_ides_is_kept():
    print("T102: a tool's outputSchema is kept when every IDE offering it says the same")
    with tempfile.TemporaryDirectory() as tmp:
        lists = {}
        with settings_from(cache_config(tmp), **NO_ENV):
            with ides_on(_TWO_PORTS, lists) as listing:
                for first_description in ("from the lower port", "from the higher port"):
                    lists.clear()
                    lists.update({
                        9961: [_tooled("lookup", _OUT_A, description=first_description)],
                        9962: [_tooled("lookup", dict(_OUT_A), description="the other port")],
                    })
                    (tool,) = await listing()
                    assert tool.output_schema == _OUT_A, tool.output_schema
                    assert tool.description == first_description, tool.description
                    assert server._listed_output_schemas == {"lookup": _schema_key(_OUT_A)}
                print(f"  {P} kept, and the first definition keeps its other fields, whichever port holds it\n")


# ── T103: an IDE offering the tool without an outputSchema has it left out ──
async def test_t103_output_schema_missing_from_one_ide_is_left_out():
    print("T103: a tool's outputSchema is left out when an IDE offering it gives none")
    with tempfile.TemporaryDirectory() as tmp:
        lists = {}
        with settings_from(cache_config(tmp), **NO_ENV):
            with ides_on(_TWO_PORTS, lists) as listing:
                for with_schema_on in _TWO_PORTS:
                    without = _TWO_PORTS[1] if with_schema_on == _TWO_PORTS[0] else _TWO_PORTS[0]
                    lists.clear()
                    lists.update({
                        with_schema_on: [_tooled("lookup", _OUT_A)],
                        without: [_tooled("lookup")],
                    })
                    (tool,) = await listing()
                    assert tool.output_schema is None, tool.output_schema
                    assert "outputSchema" not in tool.model_dump(by_alias=True, exclude_none=True)
                    assert server._listed_output_schemas == {"lookup": None}
                print(f"  {P} left out, whichever port's definition carries the schema\n")


# ── T104: outputSchemas that differ between IDEs have it left out ───────────
async def test_t104_differing_output_schemas_are_left_out():
    print("T104: a tool's outputSchema is left out when the IDEs offering it disagree")
    with tempfile.TemporaryDirectory() as tmp:
        lists = {}
        with settings_from(cache_config(tmp), **NO_ENV):
            with ides_on(_TWO_PORTS, lists) as listing:
                for first in (_OUT_A, _OUT_B):
                    lists.clear()
                    lists.update({
                        9961: [_tooled("lookup", first)],
                        9962: [_tooled("lookup", _OUT_B if first is _OUT_A else _OUT_A)],
                    })
                    (tool,) = await listing()
                    assert tool.output_schema is None, tool.output_schema
                    assert server._listed_output_schemas == {"lookup": None}
                print(f"  {P} left out, whichever of the two schemas comes first\n")


# ── T105: once left out, a later IDE's matching outputSchema does not bring it back ──
async def test_t105_output_schema_left_out_stays_out():
    print("T105: once left out, a later IDE's matching outputSchema does not bring it back")
    with tempfile.TemporaryDirectory() as tmp:
        lists = {}
        with settings_from(cache_config(tmp), **NO_ENV):
            with ides_on(_THREE_PORTS, lists) as listing:
                for second, third in ((_OUT_B, _OUT_A), (_OUT_B, _OUT_B), (_OUT_A, _OUT_B)):
                    lists.clear()
                    lists.update({
                        9961: [_tooled("lookup", _OUT_A)],
                        9962: [_tooled("lookup", second)],
                        9963: [_tooled("lookup", third)],
                    })
                    (tool,) = await listing()
                    assert tool.output_schema is None, (second, third)
                    assert server._listed_output_schemas == {"lookup": None}
                print(f"  {P} X → Y → X stays left out, as do X → Y → Y and X → X → Y\n")


# ── T106: an IDE that does not offer the tool has no say on its outputSchema ──
async def test_t106_ide_without_the_tool_leaves_its_output_schema_alone():
    print("T106: an IDE that does not offer the tool has no say on its outputSchema")
    lists = {
        9961: [_tooled("lookup", _OUT_A), _tooled("shared", _OUT_A)],
        9962: [_tooled("shared"), _tooled("elsewhere")],
    }
    with tempfile.TemporaryDirectory() as tmp:
        with settings_from(cache_config(tmp), **NO_ENV):
            with ides_on(_TWO_PORTS, lists) as listing:
                tools = {tool.name: tool for tool in await listing()}
                assert set(tools) == {"lookup", "shared", "elsewhere"}
                assert tools["lookup"].output_schema == _OUT_A, "only one IDE offers it"
                assert tools["shared"].output_schema is None, "the other IDE offers it without one"
                print(f"  {P} the tool the second IDE does not offer keeps its outputSchema\n")


# ── T107: with the outputSchema left out, the rest of the first definition stays ──
async def test_t107_output_schema_conflict_keeps_the_first_definitions_rest():
    print("T107: with the outputSchema left out, the rest of the first definition stays")
    first = _tooled(
        "lookup",
        _OUT_A,
        title="Lookup (lower port)",
        description="Defined by the lower port",
        inputSchema={"type": "object", "properties": {"a": {"type": "string"}}},
        annotations={"title": "The lower port's lookup", "readOnlyHint": True},
        _meta={"from": "lower"},
    )
    second = _tooled(
        "lookup",
        _OUT_B,
        title="Lookup (higher port)",
        description="Defined by the higher port",
        inputSchema={"type": "object", "properties": {"b": {"type": "integer"}}},
        annotations={"title": "The higher port's lookup", "readOnlyHint": False},
        _meta={"from": "higher"},
    )
    lists = {9961: [first], 9962: [second]}
    with tempfile.TemporaryDirectory() as tmp:
        with settings_from(cache_config(tmp), **NO_ENV):
            with ides_on(_TWO_PORTS, lists) as listing:
                (tool,) = await listing()
                assert tool.output_schema is None, tool.output_schema
                assert tool.title == "Lookup (lower port)" and tool.description == "Defined by the lower port"
                assert tool.input_schema == first["inputSchema"], "neither joined nor replaced"
                assert tool.annotations.title == "The lower port's lookup"
                assert tool.annotations.read_only_hint is True
                assert tool.model_dump(by_alias=True)["_meta"] == {"from": "lower"}
                # The IDEs' answers are read, not written to.
                assert first["outputSchema"] == _OUT_A and second["outputSchema"] == _OUT_B
                print(f"  {P} title, description, inputSchema, annotations and _meta: the first definition's, as they came\n")


# ── T108: an outputSchema left out does not come back from the file ─────────
async def test_t108_output_schema_left_out_stays_out_of_the_file():
    print("T108: an outputSchema left out is neither written to tools.json nor read back from it")
    with tempfile.TemporaryDirectory() as tmp:
        tools_file = Path(tmp) / "tools.json"  # what cache_config() names
        lists = {9961: [_tooled("lookup", _OUT_A), _tooled("kept", _OUT_A)], 9962: [_tooled("lookup")]}
        with settings_from(cache_config(tmp), **NO_ENV):
            with ides_on(_TWO_PORTS, lists) as listing:
                tools = {tool.name: tool for tool in await listing()}
                assert tools["lookup"].output_schema is None
                assert tools["kept"].output_schema == _OUT_A
                written = {t["name"]: t for t in json.loads(tools_file.read_text(encoding="utf-8"))["tools"]}
                assert "outputSchema" not in written["lookup"], written["lookup"]
                assert written["kept"]["outputSchema"] == _OUT_A
                print(f"  {P} the client's list and the file agree: left out is left out, kept is kept")
            # With no IDE answering, the file is all there is: it gives back the same list.
            no_ide_answers()
            reset()
            tools = {tool.name: tool for tool in await server.handle_list_tools()}
            assert tools["lookup"].output_schema is None, tools["lookup"].output_schema
            assert tools["kept"].output_schema == _OUT_A
            assert server._listed_output_schemas == {"lookup": None, "kept": _schema_key(_OUT_A)}
            print(f"  {P} read back from the file alone, the left-out outputSchema does not reappear\n")


# ── T109: a call routed past an outputSchema conflict succeeds over the real protocol ──
async def test_t109_output_schema_conflict_does_not_break_a_routed_call():
    print("T109: over a real ClientSession, a call to a tool with a conflicted outputSchema succeeds")
    with tempfile.TemporaryDirectory() as tmp:
        svc = service_project(tmp)
        # What the IDE with the project open gives: text only, then a structured
        # content of its own that the other IDE's schema would not accept.
        for tool_b, reply_b in (
            (_tooled("lookup"), {"content": [{"type": "text", "text": "plain text"}]}),
            (
                _tooled("lookup", _OUT_B),
                {"content": [{"type": "text", "text": '{"b": 1}'}], "structuredContent": {"b": 1}},
            ),
        ):
            reset()
            lower = StartableIde(9961, _fake_path("other"), tools=[_tooled("lookup", _OUT_A)], opens=False)
            upper = StartableIde(9962, svc, tools=[tool_b], reply=reply_b)
            serving(lower, upper)
            lower.running = upper.running = True
            with settings_from(cache_config(tmp), **NO_ENV), port_range(9961, 2):
                async with create_client_server_memory_streams() as (client_streams, server_streams):
                    client_read, client_write = client_streams
                    server_read, server_write = server_streams
                    run_task = asyncio.ensure_future(
                        server.server.run(
                            server_read,
                            server_write,
                            cli._initialization_options(),
                            raise_exceptions=True,
                        )
                    )
                    try:
                        async with ClientSession(client_read, client_write) as session:
                            await asyncio.wait_for(session.initialize(), 10)
                            tools = await asyncio.wait_for(session.list_tools(), 10)
                            (tool,) = tools.tools
                            assert tool.name == "lookup" and tool.output_schema is None, tool
                            # Were the lower IDE's schema kept, the SDK would hold the upper
                            # IDE's answer to it: "has an output schema but did not return
                            # structured content", or content that does not conform.
                            result = await asyncio.wait_for(
                                session.call_tool("lookup", {"projectPath": str(svc)}), 30
                            )
                            assert result.is_error is False, result
                            forwarded = [
                                (url, rpc["params"]["name"])
                                for ide in (lower, upper)
                                for url, rpc in ide.requests
                                if rpc["method"] == "tools/call" and rpc["params"]["name"] == "lookup"
                            ]
                            assert forwarded == [("http://127.0.0.1:9962/stream", "lookup")], forwarded
                    finally:
                        # The client is gone, so the server loop has nothing left to read.
                        await asyncio.wait_for(run_task, 10)
            print(f"  {P} routed past the conflict to the IDE with the project: the call succeeds")
    print()


# ── T110: a fresh round with every definition agreeing restores the outputSchema ──
async def test_t110_fresh_round_with_agreeing_definitions_restores_output_schema():
    print("T110: a fresh round in which every IDE gives the same outputSchema offers it again")
    with tempfile.TemporaryDirectory() as tmp:
        tools_file = Path(tmp) / "tools.json"
        lists = {}
        with settings_from(cache_config(tmp), **NO_ENV):
            with ides_on(_TWO_PORTS, lists) as listing:
                lists.update({9961: [_tooled("lookup", _OUT_A)], 9962: [_tooled("lookup")]})
                (tool,) = await listing()
                assert tool.output_schema is None
                lists.update({9961: [_tooled("lookup", _OUT_A)], 9962: [_tooled("lookup", dict(_OUT_A))]})
                (tool,) = await listing()
                assert tool.output_schema == _OUT_A, tool.output_schema
                assert server._listed_output_schemas == {"lookup": _schema_key(_OUT_A)}
                written = {t["name"]: t for t in json.loads(tools_file.read_text(encoding="utf-8"))["tools"]}
                assert written["lookup"]["outputSchema"] == _OUT_A
                print(f"  {P} every IDE now says the same: offered again, and written to the file")
                lists.update({9961: [_tooled("lookup", _OUT_A)], 9962: [_tooled("lookup", _OUT_B)]})
                (tool,) = await listing()
                assert tool.output_schema is None, "and left out again when they differ once more"
                print(f"  {P} and left out again when they differ once more\n")


# ── T111: a changed outputSchema alone is announced, the names being the same ──
async def test_t111_changed_output_schema_alone_is_announced():
    print("T111: a tool list whose names are as they were but whose outputSchema changed is announced")
    with tempfile.TemporaryDirectory() as tmp:
        svc = service_project(tmp)
        root = Path(tmp) / "config"
        recent_config(root, "GoLand2026.3", [(svc, 10)])
        ide_config(root, "WebStorm2026.3", enableMcpServer="true")
        # The IDE that is running names an outputSchema; the one the router starts for
        # the project offers the same tool without one, which leaves it out of the list.
        webstorm = StartableIde(64542, _fake_path("other"), tools=[_tooled("lookup", _OUT_A)], opens=False)
        goland = StartableIde(64422, svc, tools=[_tooled("lookup")])
        session = _Session()
        with open_settings(root, tmp), patch.object(autoopen, "_launch_ide", goland.start):
            reset()
            serving(webstorm, goland)
            webstorm.running = True
            (tool,) = await server.handle_list_tools()
            assert tool.output_schema == _OUT_A, "only the running IDE is asked"
            assert server._listed_tools == {"lookup"}
            print(f"  {P} at first the running IDE's definition, outputSchema and all, is what the client has")

            result = await server.handle_call_tool("lookup", {"projectPath": str(svc)}, session=session)
            assert result.is_error is False, result
            assert goland.launches == [("GoLand", svc)], goland.launches
            assert session.told == [], "the notice goes out in the background, not before the result"
            await finish_background()
            assert server._listed_tools == {"lookup"}, "the names are as they were"
            assert server._listed_output_schemas == {"lookup": None}, server._listed_output_schemas
            assert session.told == ["tools/list_changed"], session.told
            print(f"  {P} the started IDE leaves the outputSchema out: the client is told all the same")

            # Told again when a fresh round restores it, the names still the same.
            goland.tools = [_tooled("lookup", _OUT_A)]
            await server._announce_tools_if_changed(session)
            assert server._listed_output_schemas == {"lookup": _schema_key(_OUT_A)}
            assert session.told == ["tools/list_changed"] * 2, session.told
            print(f"  {P} and told again when a fresh round restores it, the names still the same")
            # Nothing changes after that: nothing is told either.
            await server._announce_tools_if_changed(session)
            assert session.told == ["tools/list_changed"] * 2, session.told
            print(f"  {P} a list that is as it was, names and outputSchema alike, is not announced again\n")


# ── T112: an IDE that stays silent does not undo a confirmed outputSchema conflict ──
async def test_t112_silent_ide_keeps_the_output_schema_conflict():
    print("T112: an IDE that stays silent does not undo a confirmed outputSchema conflict")
    with tempfile.TemporaryDirectory() as tmp:
        tools_file = Path(tmp) / "tools.json"  # what cache_config() names

        def written(name):
            """The outputSchema the file holds for ``name``; None where it holds none."""
            entries = {t["name"]: t for t in json.loads(tools_file.read_text(encoding="utf-8"))["tools"]}
            return entries[name].get("outputSchema")

        lists = {}
        with settings_from(cache_config(tmp), **NO_ENV):
            with ides_on(_TWO_PORTS, lists) as listing:
                # A complete round: one IDE names an outputSchema, the other gives none.
                lists.update({9961: [_tooled("lookup", _OUT_A)], 9962: [_tooled("lookup")]})
                (tool,) = await listing()
                assert tool.output_schema is None and written("lookup") is None
                assert server._output_schema_conflicts == {"lookup"}
                print(f"  {P} a complete round confirms the conflict: left out of the list and of the file")

                # The IDE without the schema is there but silent. It may be the one whose
                # definition conflicted, so what was confirmed stands: nothing is restored.
                lists[9962] = "silent"
                (tool,) = await listing()
                assert tool.output_schema is None, "restored over an IDE that stayed silent"
                assert written("lookup") is None
                assert server._output_schema_conflicts == {"lookup"}
                print(f"  {P} the IDE without the schema falls silent: still left out, list and file alike")

                # Neither answers, or the listing fails: the record is not touched either.
                lists[9961] = "silent"
                (tool,) = await listing()
                assert tool.output_schema is None
                assert server._output_schema_conflicts == {"lookup"}
                with patch.object(ports, "_candidate_urls", side_effect=OSError("no candidates")):
                    with pytest.raises(OSError):
                        await listing()
                assert server._output_schema_conflicts == {"lookup"}
                print(f"  {P} no IDE answering, or a failed listing: the record of the conflict stays")

                # Another router process writes lookup with _OUT_A back into the shared
                # cache. Offline cache fallback must still omit the conflicted schema.
                cache._store_tools_cache(
                    {
                        "lookup": types.Tool(
                            name="lookup",
                            description="",
                            inputSchema={"type": "object"},
                            outputSchema=_OUT_A,
                        )
                    },
                    complete=True,
                )
                lists.update({9961: "silent", 9962: "silent"})
                (tool,) = await listing()
                assert tool.name == "lookup" and tool.output_schema is None
                assert server._output_schema_conflicts == {"lookup"}
                print(f"  {P} shared cache rewritten with schema, all IDEs silent: conflict still omitted")

                # Partial refresh where the responding IDE omits lookup and the other is
                # silent pulls lookup from the rewritten shared cache; still omitted.
                cache._store_tools_cache(
                    {
                        "lookup": types.Tool(
                            name="lookup",
                            description="",
                            inputSchema={"type": "object"},
                            outputSchema=_OUT_A,
                        )
                    },
                    complete=True,
                )
                lists.update({9961: [_tooled("other")], 9962: "silent"})
                returned = {t.name: t for t in await listing()}
                assert returned["lookup"].output_schema is None
                assert server._output_schema_conflicts == {"lookup"}
                print(f"  {P} shared cache rewritten with schema, partial refresh pulls it: still omitted")

                # Every IDE answers again, and they agree: the schema is back, the record is clear.
                lists.update({9961: [_tooled("lookup", _OUT_A)], 9962: [_tooled("lookup", dict(_OUT_A))]})
                (tool,) = await listing()
                assert tool.output_schema == _OUT_A and written("lookup") == _OUT_A
                assert server._output_schema_conflicts == set()
                print(f"  {P} a complete round with every IDE agreeing restores it, list and file alike\n")
