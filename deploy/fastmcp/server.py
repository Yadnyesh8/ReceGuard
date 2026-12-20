"""Entrypoint for FastMCP Gateway: ``deploy/fastmcp/server.py:mcp``.

The gateway wants a FastMCP object and RaceGuard is built on the official SDK,
so this proxies one to the other. Scan only: no Docker there, so no verify.
Auth is the gateway's job; keep its Authentication setting on.
"""

import os
from pathlib import Path

from fastmcp.server import create_proxy

from raceguard.mcp.server import build
from raceguard.mcp.settings import MCPSettings

SHOP = Path(__file__).resolve().parents[2] / "examples" / "shop"

settings = MCPSettings.from_env({"RACEGUARD_MCP_ROOT": str(SHOP), **os.environ})
settings.verify_enabled = False
settings.validate()

mcp = create_proxy(build(settings)[0], name="raceguard")
