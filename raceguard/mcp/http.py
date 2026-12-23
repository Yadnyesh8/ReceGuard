"""The hosted surface: ``/mcp`` behind bearer auth, plus the endpoints a load
balancer and an operator need, unauthenticated so a probe can reach them.

Auth is a small ASGI layer in front of the SDK's Starlette app rather than the
SDK's OAuth machinery: static tokens need no issuer, no metadata endpoint and
no discovery document, and an operator who wants those plugs a different
``TokenVerifier`` into the same seam. The layer also intercepts lifespan
shutdown so in-flight verifications drain before the process goes away.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from typing import Any

from mcp.server.transport_security import RequestBodyLimitMiddleware
from starlette.datastructures import UploadFile
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response

from .. import __version__ as TOOL_VERSION
from ..cloud.workspace_manager import WorkspaceInfo, WorkspaceManager
from ..errors import RaceGuardError, WorkspaceError
from ..sync.packager import MB, unpack
from .auth import StaticTokenVerifier
from .budget import current_client, current_scopes
from .runtime import Runtime
from .tools import docker_needed, docker_reachable

log = logging.getLogger("raceguard.mcp.http")

Scope = dict[str, Any]
Receive = Callable[[], Awaitable[dict[str, Any]]]
Send = Callable[[dict[str, Any]], Awaitable[None]]


def register_routes(mcp, runtime: Runtime) -> None:
    """Health, readiness, metrics and version, via the SDK's unauthenticated
    ``custom_route`` so they live on the same app and share its lifespan."""
    settings = runtime.settings
    ready_cache: dict[str, Any] = {"at": 0.0, "docker": None}

    @mcp.custom_route("/healthz", methods=["GET"], include_in_schema=False)
    async def healthz(_: Request) -> Response:
        return JSONResponse({"status": "ok"})

    @mcp.custom_route("/readyz", methods=["GET"], include_in_schema=False)
    async def readyz(_: Request) -> Response:
        problems: list[str] = []
        try:
            import libcst  # noqa: F401
        except ImportError as exc:
            problems.append(f"scanner unavailable: {exc}")
        if settings.verify_enabled and docker_needed():
            now = time.monotonic()
            if ready_cache["docker"] is None or now - ready_cache["at"] > 30:
                ready_cache["docker"] = await asyncio.to_thread(docker_reachable)
                ready_cache["at"] = now
            if not ready_cache["docker"]:
                problems.append("docker unreachable; verify_handler would fail")
        if not settings.project_root.is_dir():
            problems.append(f"project root {settings.project_root} missing")
        body = {"status": "ready" if not problems else "not ready", "problems": problems}
        return JSONResponse(body, status_code=200 if not problems else 503)

    @mcp.custom_route("/version", methods=["GET"], include_in_schema=False)
    async def version(_: Request) -> Response:
        import mcp as sdk

        return JSONResponse(
            {
                "raceguard": TOOL_VERSION,
                "mcp_sdk": getattr(sdk, "__version__", "unknown"),
                "transport": "streamable-http",
                "verify_enabled": settings.verify_enabled,
            }
        )

    if settings.metrics_enabled:

        @mcp.custom_route("/metrics", methods=["GET"], include_in_schema=False)
        async def metrics(_: Request) -> Response:
            text = runtime.metrics.render(
                in_flight=runtime.budget.in_flight, refusals=runtime.budget.refusals
            )
            return PlainTextResponse(text, media_type="text/plain; version=0.0.4")

    if runtime.workspaces is not None:
        _register_workspace_routes(mcp, runtime.workspaces)


def _register_workspace_routes(mcp, workspaces: WorkspaceManager) -> None:
    """``/v1/workspaces``. HostedApp has already required a token and capped the
    body; the owner of a workspace is the client that token identifies."""

    def answered(handler):
        async def endpoint(request: Request) -> Response:
            try:
                return await handler(request)
            except WorkspaceError as exc:
                body = {"error": exc.message, "hint": exc.hint, "code": exc.code}
                return JSONResponse(
                    {**body, "retry_after_s": exc.retry_after_s}, status_code=exc.status
                )
            except RaceGuardError as exc:
                log.error("workspace storage: %s", exc.render())
                return JSONResponse(
                    {"error": "workspace storage is misconfigured", "code": "server_misconfigured"},
                    status_code=500,
                )

        return endpoint

    async def bundle_and_fields(request: Request) -> tuple[dict[str, bytes], dict[str, str]]:
        async with request.form(max_files=1, max_fields=4, max_part_size=4 * MB) as form:
            fields = {k: v for k, v in form.items() if isinstance(v, str)}
            bundle = form.get("bundle")
            if not isinstance(bundle, UploadFile):
                raise WorkspaceError(
                    "no file field named 'bundle'",
                    code="invalid_request",
                    hint="send the tar.gz as multipart/form-data",
                )
            files = await asyncio.to_thread(unpack, bundle.file, workspaces.limits)
        return files, fields

    def described(info: WorkspaceInfo, status: int = 200, **more) -> Response:
        return JSONResponse({**info.model_dump(mode="json"), **more}, status_code=status)

    @mcp.custom_route("/v1/workspaces/upload", methods=["POST"], include_in_schema=False)
    @answered
    async def upload(request: Request) -> Response:
        files, _ = await bundle_and_fields(request)
        info = await asyncio.to_thread(workspaces.create, current_client.get(), files)
        return described(info, 201, manifest=info.manifest)

    @mcp.custom_route(
        "/v1/workspaces/{workspace_id}/files", methods=["PATCH"], include_in_schema=False
    )
    @answered
    async def patch(request: Request) -> Response:
        files, fields = await bundle_and_fields(request)
        try:
            deleted = json.loads(fields.get("deleted") or "[]")
        except ValueError:
            deleted = None
        if not isinstance(deleted, list) or not all(isinstance(p, str) for p in deleted):
            raise WorkspaceError("'deleted' is not a JSON list of paths", code="invalid_request")
        info = await asyncio.to_thread(
            workspaces.update,
            request.path_params["workspace_id"],
            current_client.get(),
            files,
            deleted,
            base_manifest_hash=fields.get("base_manifest_hash"),
        )
        return described(info)

    @mcp.custom_route("/v1/workspaces/{workspace_id}", methods=["DELETE"], include_in_schema=False)
    @answered
    async def delete(request: Request) -> Response:
        await asyncio.to_thread(
            workspaces.delete, request.path_params["workspace_id"], current_client.get()
        )
        return Response(status_code=204)


PUBLIC_CALLS_PER_MINUTE = 60


class HostedApp:
    """ASGI wrapper: bearer auth and body limits on the paths that carry code,
    workspace cleanup while running, drain on shutdown."""

    def __init__(
        self,
        app: Callable[..., Awaitable[None]],
        runtime: Runtime,
        verifier: StaticTokenVerifier,
        *,
        protected_path: str = "/mcp",
    ) -> None:
        self.app = app
        self.runtime = runtime
        self.verifier = verifier
        self.protected_path = protected_path
        self.minute = 0
        self.calls: Counter[str] = Counter()
        self.uploads = RequestBodyLimitMiddleware(app, runtime.settings.limits.max_total_bytes + MB)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            sweeper = asyncio.create_task(self._sweep())
            try:
                await self.app(scope, self._draining_receive(receive), send)
            finally:
                sweeper.cancel()
            return
        path = scope.get("path", "")
        uploading = path.startswith("/v1/")
        if scope["type"] == "http" and (uploading or path.startswith(self.protected_path)):
            identity = self._identify(scope, anonymous=not uploading)
            if identity is None:
                await _unauthorized(send)
                return
            if self.runtime.settings.public and not self._within_rate(scope):
                busy = JSONResponse({"error": "rate limited"}, 429, {"retry-after": "60"})
                await busy(scope, receive, send)  # type: ignore[arg-type]
                return
            client, scopes = identity
            client_token = current_client.set(client)
            scopes_token = current_scopes.set(scopes)
            try:
                if uploading:
                    await self.uploads(scope, receive, send)  # type: ignore[arg-type]
                else:
                    await self.app(scope, receive, send)
            finally:
                current_scopes.reset(scopes_token)
                current_client.reset(client_token)
            return
        await self.app(scope, receive, send)

    def _within_rate(self, scope: Scope) -> bool:
        address = (scope.get("client") or ("unknown", 0))[0]
        if os.environ.get("RENDER"):
            # Cloudflare sets this in front of Render and replaces a visitor's own.
            # Anywhere else it could be forged, so there only the connection counts.
            sent = dict(scope.get("headers", [])).get(b"cf-connecting-ip", b"")
            address = sent.decode("latin-1") or address
        minute = int(time.time() // 60)
        if minute != self.minute:
            self.minute, self.calls = minute, Counter()
        self.calls[address] += 1
        return self.calls[address] <= PUBLIC_CALLS_PER_MINUTE

    async def _sweep(self) -> None:
        workspaces = self.runtime.workspaces
        if workspaces is None:
            return
        while True:
            await asyncio.sleep(min(60, workspaces.ttl_s / 2))
            try:
                await asyncio.to_thread(workspaces.sweep)
            except Exception:  # noqa: BLE001 - one bad pass must not end cleanup for good
                log.exception("workspace cleanup failed")

    def _identify(
        self, scope: Scope, *, anonymous: bool = True
    ) -> tuple[str, frozenset[str]] | None:
        """``anonymous=False`` on uploads: a multipart POST needs no preflight, so
        on an open loopback server any web page could send one."""
        # First, because the proxy this mode exists for forwards the header it
        # authenticated, and that token means nothing to an empty verifier.
        if anonymous and self.runtime.settings.allow_anonymous and not self.verifier.configured:
            if self.runtime.settings.public:
                # No accounts and changing addresses: the unguessable id is the key.
                return "public", frozenset()
            client = scope.get("client") or ("anon", 0)
            return f"anon_{client[0]}", frozenset()
        header = b""
        for name, value in scope.get("headers", []):
            if name == b"authorization":
                header = value
                break
        scheme, _, credential = header.decode("latin-1").partition(" ")
        if scheme.lower() == "bearer" and credential.strip():
            access = self.verifier.verify(credential.strip())
            if access is not None:
                return access.subject or access.client_id, frozenset(access.scopes)
        return None

    def _draining_receive(self, receive: Receive) -> Receive:
        async def wrapped() -> dict[str, Any]:
            message = await receive()
            if message.get("type") == "lifespan.shutdown":
                budget = self.runtime.budget
                budget.close()
                grace = self.runtime.settings.shutdown_grace_s
                if budget.in_flight:
                    log.info(
                        "shutdown: draining %d verification(s) for up to %ss",
                        budget.in_flight,
                        grace,
                    )
                    drained = await asyncio.to_thread(budget.drain, grace)
                    if not drained:
                        log.warning(
                            "shutdown: %d verification(s) still running after %ss",
                            budget.in_flight,
                            grace,
                        )
                # Before shutdown is acknowledged: uvicorn does not wait for
                # anything the lifespan task does after that.
                if self.runtime.workspaces is not None:
                    await asyncio.to_thread(self.runtime.workspaces.close)
            return message

        return wrapped


async def _unauthorized(send: Send) -> None:
    body = json.dumps(
        {"error": "unauthorized", "hint": "send `Authorization: Bearer <token>`"}
    ).encode()
    await send(
        {
            "type": "http.response.start",
            "status": 401,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
                (b"www-authenticate", b'Bearer realm="raceguard"'),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})
