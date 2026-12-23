"""One tool call on a stranger's code, in a process this server can afford to lose.

The scanner only reads code, but a file can be written to keep it busy for hours
or fill the memory. The child has a time limit, a memory limit and an empty
environment, so a raceguard.yaml full of ``${VAR}`` finds nothing to repeat back.
"""

from __future__ import annotations

import asyncio
import json
import multiprocessing
import os
import sys
import threading
from pathlib import Path
from typing import Any

from ..errors import WorkspaceError

WALL_S = 60
CPU_S = 30
MEMORY = 256 * 1024 * 1024

# ponytail: one scan at a time, sized for a 512 MB instance. Make it a setting if
# a public server ever runs on something larger.
_turn = threading.Semaphore(1)


def _context() -> Any:
    if os.name != "posix":
        return multiprocessing.get_context("spawn")
    # A fork of a process that has the scanner loaded and no threads.
    context = multiprocessing.get_context("forkserver")
    context.set_forkserver_preload(["raceguard.mcp.isolate_warm"])
    return context


def warm() -> None:
    """Start loading at startup rather than on the first visitor's call."""
    if os.name == "posix":
        from multiprocessing import forkserver

        _context()
        forkserver.ensure_running()


def run(src: Path, tool: str, arguments: dict[str, Any], *, wall_s: float = WALL_S) -> dict:
    """The structured result of ``tool`` with ``src`` as the project."""
    if not _turn.acquire(timeout=wall_s):
        raise WorkspaceError("the server is busy", code="server_busy", status=503, retry_after_s=30)
    try:
        context = _context()
        receiver, sender = context.Pipe(duplex=False)
        child = context.Process(target=_child, args=(sender, str(src), tool, arguments))
        child.start()
        sender.close()
        try:
            answer = receiver.recv_bytes() if receiver.poll(wall_s) else b""
        except EOFError:
            answer = b""
        finally:
            child.kill()
            child.join()
            receiver.close()
    finally:
        _turn.release()
    if not answer:
        raise WorkspaceError(
            "this code took too long or too much memory to check",
            code="too_expensive",
            status=413,
            hint="send only the handlers in question and the modules they call",
        )
    return json.loads(answer)


def _child(sender: Any, src: str, tool: str, arguments: dict[str, Any]) -> None:
    os.environ.clear()
    if sys.platform == "linux":
        import resource

        resource.setrlimit(resource.RLIMIT_CPU, (CPU_S, CPU_S))
        resource.setrlimit(resource.RLIMIT_DATA, (MEMORY, MEMORY))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    from .isolate_warm import server
    from .sandbox import Sandbox, current_sandbox

    current_sandbox.set(Sandbox(Path(src), uploaded=True))
    result = asyncio.run(server.call_tool(tool, arguments))
    sender.send_bytes(json.dumps(result.structured_content).encode())
