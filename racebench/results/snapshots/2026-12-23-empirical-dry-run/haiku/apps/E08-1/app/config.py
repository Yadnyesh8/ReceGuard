"""Configuration loaded from the environment."""

import os

_REQUIRED_PREFIX = "postgresql+asyncpg://"


def load_database_url() -> str:
    """Return DATABASE_URL, failing fast if it is missing or uses the wrong driver."""
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        raise RuntimeError("DATABASE_URL environment variable is not set")
    if not url.startswith(_REQUIRED_PREFIX):
        raise RuntimeError(f"DATABASE_URL must start with {_REQUIRED_PREFIX!r}")
    return url
