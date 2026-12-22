"""
JetBrains MCP Router — routes MCP tool calls to the correct JetBrains IDE.

Exposes a single MCP server over stdio. On each tool call it:
  1. Resolves the project path (from ``projectPath`` arg → env var → CWD)
  2. Looks up a file-based cache for the IDE URL that owns that project
  3. On cache miss, concurrently probes candidate ports and calls
     ``get_repositories`` on each responding IDE to find the right one
  4. Forwards the call to the correct IDE's ``/stream`` endpoint (MCP
     Streamable HTTP), injecting the resolved ``projectPath`` into the args

Environment variables
---------------------
JBMCP_PORT_START       First port to probe  (default: 64342)
JBMCP_PORT_COUNT       Number of ports, at least 1  (default: 10)
JBMCP_HOST             IDE host             (default: 127.0.0.1)
JBMCP_CACHE            Cache file path      (default: ~/.jetbrains-mcp-router/cache.json)
JBMCP_DEFAULT_PROJECT  Fallback project when no projectPath in args and CWD unknown
JBMCP_CONNECT_TIMEOUT  HTTP connect timeout in seconds (default: 1.5)
JBMCP_READ_TIMEOUT     HTTP read timeout in seconds; 0/none disables it (default: 60)
JBMCP_WRITE_TIMEOUT    HTTP write timeout in seconds (default: 10)
JBMCP_POOL_TIMEOUT     HTTP pool timeout in seconds (default: 5)
JBMCP_TIMEOUT_GRACE    Extra seconds added when deriving router timeout from tool timeout
                         (default: 5)
JBMCP_PROBE_TIMEOUT    Read timeout in seconds for a single routing probe (get_repositories)
                         and for tools/list; 0/none disables it, and tools/list then uses
                         JBMCP_READ_TIMEOUT (default: 10)
JBMCP_PROBE_BUDGET     Seconds to keep retrying probes that time out or fail; 0/none retries
                         without limit (default: 60)
JBMCP_DEBUG            Set to 1 to include DEBUG messages on stderr
JBMCP_LOG_FILE         Log file path (default: ~/.jetbrains-mcp-router/router.log);
                         set to empty string to disable file logging
JBMCP_CONFIG           Config file path    (default: ~/.jetbrains-mcp-router/config.json)
JBMCP_DENY_TOOLS       Tool names to keep from the client, comma-separated (default: none)
JBMCP_AUTO_DISCOVER_PORTS  1/true/yes/on: take the ports to probe from the running IDEs'
                            discovery files and the installed IDEs' configuration
                            instead of scanning the port range (default: on)
JBMCP_JETBRAINS_CONFIG_DIR  Directory that holds the IDEs' configuration, for port
                            auto-discovery (default: the platform's JetBrains directory)
JBMCP_AUTO_OPEN            1/true/yes/on: start an IDE for a project that it opened
                            before but does not have open now; needs openCommands in
                            the config file (default: off)
JBMCP_OPEN_TIMEOUT         Seconds to wait for a started IDE to open the project
                            (default: 150)
JBMCP_OPEN_SETTLE_SECONDS  Extra seconds to let a started IDE load the project after it
                            opened it; 0/none does not wait (default: 5)
JBMCP_TOOLS_CACHE          File that keeps the last tool list, for when no IDE is running
                            (default: ~/.jetbrains-mcp-router/tools.json)

Config file
-----------
Every setting above can also be given in the JSON config file, under a different name
(see _apply_settings). A set environment variable always wins over the file, and a setting
that is in neither falls back to the built-in default, so without a file the router
behaves exactly as if only environment variables existed. The file alone also takes
``openCommands``, the commands that start the IDEs, and ``ideForProject``, which choose
the IDE for a project; both are objects, which an environment variable cannot hold.
"""

import importlib.metadata

try:
    # Read once, at import time: every module that names a version takes it from here.
    __version__ = importlib.metadata.version("jetbrains-mcp-router")
except importlib.metadata.PackageNotFoundError:
    # Running straight from the source tree with no distribution installed.
    __version__ = "unknown"
