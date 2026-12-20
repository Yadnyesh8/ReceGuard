"""The RaceGuard website: the onboarding page, accounts, and the hosted MCP server.

    python web/server.py            # http://127.0.0.1:8000

One process, one origin. Registering issues a bearer token, and that token opens
``/mcp`` on this same server: the scan-only RaceGuard MCP server, rooted at
``examples/shop``. It never sees a visitor's code; that is what the local
install is for.

``HOST``, ``PORT`` and ``RACEGUARD_SITE_DB`` configure it. Behind a TLS proxy,
also set ``FORWARDED_ALLOW_IPS`` to the proxy so rate limits see real clients.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import time
from collections import defaultdict, deque
from contextlib import closing
from pathlib import Path

from mcp.server.auth.provider import AccessToken
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from raceguard.mcp.auth import StaticTokenVerifier, client_id_for
from raceguard.mcp.server import build_http_app
from raceguard.mcp.settings import LOOPBACK, MCPSettings

REPO = Path(__file__).resolve().parent.parent
SHOP = REPO / "examples" / "shop"
COOKIE = "raceguard_session"
SESSION_SECONDS = 30 * 86400
EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
MCP_PATHS = ("/mcp", "/healthz", "/readyz", "/version")
HEADERS = [
    (
        b"content-security-policy",
        # Inline styles are for report.html, which RaceGuard writes as one file.
        b"default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
        b"frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
    ),
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"same-origin"),
]

# The UNIQUE constraints are the guard. `register` inserts and lets SQLite refuse
# the second one, rather than checking first: this site would be a poor
# advertisement with a duplicate_insert finding in its sign-up.
SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL UNIQUE,
    salt BLOB NOT NULL,
    password BLOB NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    token_hint TEXT NOT NULL,
    created INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    expires INTEGER NOT NULL
);
"""


def _sha(value: str) -> str:
    # Plain SHA-256 is right for tokens and session ids: they are 256 random
    # bits, so there is nothing to guess. Passwords go through scrypt below.
    return hashlib.sha256(value.encode()).hexdigest()


def _scrypt(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=5)


class Accounts:
    """Users, sessions and one MCP token each. Only hashes are stored."""

    # ponytail: SQLite on one disk, one server process. Move to PostgreSQL when
    # the site needs a second instance or the host has no persistent volume.
    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._db()) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)

    def _db(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    def register(self, email: str, password: str) -> tuple[int, str] | None:
        """``(user id, token)``, or None when the email is taken."""
        salt, token = secrets.token_bytes(16), "rg_" + secrets.token_urlsafe(32)
        row = (email, salt, _scrypt(password, salt), _sha(token), token[-4:], int(time.time()))
        with closing(self._db()) as db, db:
            try:
                cursor = db.execute(
                    "INSERT INTO users (email, salt, password, token_hash, token_hint, created)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    row,
                )
            except sqlite3.IntegrityError:
                return None
        return int(cursor.lastrowid or 0), token

    def login(self, email: str, password: str) -> int | None:
        with closing(self._db()) as db:
            row = db.execute(
                "SELECT id, salt, password FROM users WHERE email = ?", (email,)
            ).fetchone()
        # Hash either way, so the response time does not say who has an account.
        attempt = _scrypt(password, row["salt"] if row else b"no such account.")
        matches = hmac.compare_digest(attempt, row["password"] if row else bytes(64))
        return row["id"] if row and matches else None

    def rotate(self, user_id: int) -> str:
        """A new token in one UPDATE, which also revokes the old one."""
        token = "rg_" + secrets.token_urlsafe(32)
        with closing(self._db()) as db, db:
            db.execute(
                "UPDATE users SET token_hash = ?, token_hint = ? WHERE id = ?",
                (_sha(token), token[-4:], user_id),
            )
        return token

    def token_exists(self, token: str) -> bool:
        with closing(self._db()) as db:
            found = db.execute("SELECT 1 FROM users WHERE token_hash = ?", (_sha(token),))
            return found.fetchone() is not None

    def start_session(self, user_id: int) -> str:
        session, now = secrets.token_urlsafe(32), int(time.time())
        with closing(self._db()) as db, db:
            db.execute("DELETE FROM sessions WHERE expires < ?", (now,))
            db.execute(
                "INSERT INTO sessions VALUES (?, ?, ?)",
                (_sha(session), user_id, now + SESSION_SECONDS),
            )
        return session

    def end_session(self, session: str) -> None:
        with closing(self._db()) as db, db:
            db.execute("DELETE FROM sessions WHERE hash = ?", (_sha(session),))

    def user(self, session: str) -> sqlite3.Row | None:
        with closing(self._db()) as db:
            return db.execute(
                "SELECT u.id, u.email, u.token_hint FROM users u JOIN sessions s"
                " ON s.user_id = u.id WHERE s.hash = ? AND s.expires > ?",
                (_sha(session), int(time.time())),
            ).fetchone()


class AccountVerifier(StaticTokenVerifier):
    """The seam ``HostedApp`` documents: same protocol, tokens from the database."""

    def __init__(self, accounts: Accounts) -> None:
        super().__init__([])
        self.accounts = accounts

    @property
    def configured(self) -> bool:
        return True

    def verify(self, token: str) -> AccessToken | None:
        if not self.accounts.token_exists(token):
            return None
        client = client_id_for(token)
        return AccessToken(
            token=token, client_id=client, scopes=[], expires_at=None, subject=client
        )


class RateLimit:
    # ponytail: in memory, so per process and reset by a restart. Use the proxy's
    # limiter or Redis if this ever runs as more than one process.
    def __init__(self, limit: int, window: float) -> None:
        self.limit, self.window = limit, window
        self.hits: dict[str, deque[float]] = defaultdict(deque)

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        if len(self.hits) > 10_000:
            self.hits = defaultdict(
                deque, {k: v for k, v in self.hits.items() if v and now - v[-1] < self.window}
            )
        hits = self.hits[key]
        while hits and now - hits[0] > self.window:
            hits.popleft()
        if len(hits) >= self.limit:
            return False
        hits.append(now)
        return True


async def _body(request: Request) -> dict:
    # Requiring JSON is also the CSRF control: a cross-site form cannot send it,
    # and a cross-site fetch has to preflight, which nothing here answers.
    if request.headers.get("content-type", "").partition(";")[0].strip() != "application/json":
        raise HTTPException(415, "Send JSON.")
    raw = b""
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > 4096:
            raise HTTPException(413, "That request is too large.")
    try:
        data = json.loads(raw or b"{}")
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise HTTPException(400, "That is not a JSON object.")
    return data


async def _credentials(request: Request) -> tuple[str, str]:
    data = await _body(request)
    email, password = data.get("email"), data.get("password")
    if not isinstance(email, str) or not isinstance(password, str):
        raise HTTPException(400, "Enter an email and a password.")
    email = email.strip().lower()
    if len(email) > 254 or not EMAIL.fullmatch(email):
        raise HTTPException(400, "That email address does not look right.")
    if not 10 <= len(password) <= 200:
        raise HTTPException(400, "Use a password of 10 to 200 characters.")
    return email, password


def create_app(db_path: Path, *, host: str = "127.0.0.1", port: int = 8000):
    accounts = Accounts(db_path)
    attempts = RateLimit(20, 600)
    calls = RateLimit(120, 60)

    settings = MCPSettings.from_env({"RACEGUARD_MCP_ROOT": str(SHOP), **os.environ})
    settings.transport, settings.host, settings.port = "http", host, port
    # Not negotiable here: anyone can register, and verification runs code.
    settings.verify_enabled = settings.allow_anonymous = settings.allow_any_path = False
    settings.metrics_enabled = False
    hosted, _ = build_http_app(settings)
    hosted.verifier = AccountVerifier(accounts)

    def throttle(request: Request) -> None:
        if not attempts.allow(request.client.host if request.client else "unknown"):
            raise HTTPException(429, "Too many attempts. Wait ten minutes and try again.")

    async def signed_in(request: Request) -> sqlite3.Row:
        user = await asyncio.to_thread(accounts.user, request.cookies.get(COOKIE, ""))
        if user is None:
            raise HTTPException(401, "Sign in first.")
        return user

    async def with_session(request: Request, user_id: int, body: dict, status: int = 200):
        session = await asyncio.to_thread(accounts.start_session, user_id)
        response = JSONResponse(body, status_code=status)
        response.set_cookie(
            COOKIE, session, max_age=SESSION_SECONDS, httponly=True, samesite="lax",
            secure=request.url.hostname not in LOOPBACK,
        )  # fmt: skip
        return response

    async def register(request: Request) -> JSONResponse:
        throttle(request)
        email, password = await _credentials(request)
        created = await asyncio.to_thread(accounts.register, email, password)
        if created is None:
            raise HTTPException(409, "That email already has an account. Sign in instead.")
        user_id, token = created
        body = {"number": user_id, "email": email, "hint": token[-4:], "token": token}
        return await with_session(request, user_id, body, 201)

    async def login(request: Request) -> JSONResponse:
        throttle(request)
        email, password = await _credentials(request)
        user_id = await asyncio.to_thread(accounts.login, email, password)
        if user_id is None:
            raise HTTPException(401, "That email and password do not match.")
        return await with_session(request, user_id, {"number": user_id})

    async def logout(request: Request) -> JSONResponse:
        await _body(request)
        await asyncio.to_thread(accounts.end_session, request.cookies.get(COOKIE, ""))
        response = JSONResponse({})
        response.delete_cookie(COOKIE)
        return response

    async def me(request: Request) -> JSONResponse:
        user = await asyncio.to_thread(accounts.user, request.cookies.get(COOKIE, ""))
        if user is None:
            return JSONResponse({"number": None})
        return JSONResponse(
            {"number": user["id"], "email": user["email"], "hint": user["token_hint"]}
        )

    async def rotate(request: Request) -> JSONResponse:
        await _body(request)
        user = await signed_in(request)
        token = await asyncio.to_thread(accounts.rotate, user["id"])
        return JSONResponse({"token": token, "hint": token[-4:]})

    async def problem(_: Request, exc: Exception) -> JSONResponse:
        assert isinstance(exc, HTTPException)
        return JSONResponse({"error": exc.detail}, status_code=exc.status_code)

    site = Starlette(
        routes=[
            Route("/api/register", register, methods=["POST"]),
            Route("/api/login", login, methods=["POST"]),
            Route("/api/logout", logout, methods=["POST"]),
            Route("/api/token", rotate, methods=["POST"]),
            Route("/api/me", me),
            Mount("/", StaticFiles(directory=Path(__file__).parent / "static", html=True)),
        ],
        exception_handlers={HTTPException: problem},
    )

    async def app(scope, receive, send) -> None:
        path = scope.get("path", "")
        if scope["type"] == "lifespan" or path in MCP_PATHS or path.startswith("/mcp/"):
            client = (scope.get("client") or ("unknown", 0))[0]
            if path.startswith("/mcp") and not calls.allow(client):
                busy = JSONResponse({"error": "rate limited"}, 429, {"retry-after": "60"})
                await busy(scope, receive, send)
                return
            await hosted(scope, receive, send)
            return

        async def send_with_headers(message) -> None:
            if message["type"] == "http.response.start":
                message["headers"] = [*message["headers"], *HEADERS]
            await send(message)

        await site(scope, receive, send_with_headers)

    return app


def main() -> None:
    import uvicorn

    host, port = os.environ.get("HOST", "127.0.0.1"), int(os.environ.get("PORT", "8000"))
    db = Path(os.environ.get("RACEGUARD_SITE_DB", REPO / ".raceguard" / "site.db"))
    uvicorn.run(create_app(db, host=host, port=port), host=host, port=port)


if __name__ == "__main__":
    main()
