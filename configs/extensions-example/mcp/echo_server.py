#!/usr/bin/env python3
"""A minimal MCP server with one tool, `echo`.

An example of a per-role MCP server kept in the config folder. The role lists
it under `mcp_servers` as `args: [mcp/echo_server.py]`; channelmaster makes
that path absolute when it loads the config, and Claude Code starts the
server over stdio.
"""

from mcp.server import FastMCP

mcp = FastMCP("echo")


@mcp.tool()
def echo(text: str) -> str:
    """Return the given text unchanged."""
    return text


if __name__ == "__main__":
    mcp.run()
