"""Imported once by the process isolate.py forks from, so a call pays only for its scan."""

from .. import hygiene, patch, scanner, synth  # noqa: F401 - the tools import these when called
from .server import build
from .settings import MCPSettings

# Which project it reads is decided per call, by current_sandbox.
server = build(MCPSettings(verify_enabled=False))[0]
