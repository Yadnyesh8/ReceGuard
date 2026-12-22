"""Send a project to a RaceGuard server, then keep it in step with small patches.

The first ``sync`` uploads everything. Later ones hash the project again and send
only what differs from the manifest recorded in ``.raceguard/workspace.json``.
When the server no longer has that version, because it expired or restarted, the
next sync falls back to a full upload.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, Field, ValidationError

from ..contracts import Timings
from ..errors import WorkspaceError
from .packager import Limits, Skipped, manifest_hash, pack, snapshot

STATE_FILE = Path(".raceguard") / "workspace.json"
RETRY_STATUSES = {429, 502, 503, 504}
ATTEMPTS = 4
SYNC_TIMEOUT = httpx.Timeout(60, connect=10)
# verify_patch boots the app several times; a server that is up may take minutes.
CALL_TIMEOUT = httpx.Timeout(900, connect=10)


class SyncReport(BaseModel):
    workspace_id: str
    action: Literal["uploaded", "patched", "unchanged"]
    file_count: int
    manifest_hash: str
    expires_at: str
    sent: list[str] = Field(default_factory=list)
    deleted: list[str] = Field(default_factory=list)
    skipped: list[Skipped] = Field(default_factory=list)
    timings: Timings = Field(default_factory=Timings)


class _State(BaseModel):
    url: str
    workspace_id: str = Field(pattern=r"^[\w-]+$")  # it goes into a request path
    manifest: dict[str, str]


class CloudClient:
    def __init__(
        self,
        url: str,
        api_key: str,
        *,
        limits: Limits | None = None,
        backoff_s: float = 0.5,
    ) -> None:
        self.url = url.rstrip("/")
        self.limits = limits or Limits()
        self.backoff_s = backoff_s
        self._api_key = api_key
        self._states: dict[Path, _State] = {}
        self._lock = asyncio.Lock()

    async def sync(self, root: Path) -> SyncReport:
        """Make the server's copy of ``root`` match the local one."""
        root = root.resolve()
        async with self._lock:
            started = time.perf_counter()
            snap = await asyncio.to_thread(snapshot, root, self.limits)
            manifest = snap.manifest
            state = self._load(root)
            sent, deleted = sorted(snap.files), []
            info: dict[str, Any] | None = None
            action: Literal["uploaded", "patched", "unchanged"] = "uploaded"
            if state is not None:
                changed = [p for p, digest in manifest.items() if state.manifest.get(p) != digest]
                removed = sorted(state.manifest.keys() - manifest.keys())
                try:
                    info = await self._send(
                        "PATCH",
                        f"/v1/workspaces/{state.workspace_id}/files",
                        {p: snap.files[p] for p in changed},
                        {
                            "deleted": json.dumps(removed),
                            "base_manifest_hash": manifest_hash(state.manifest),
                        },
                    )
                except WorkspaceError as exc:
                    if exc.code not in {"workspace_not_found", "manifest_conflict"}:
                        raise
                else:
                    sent, deleted = changed, removed
                    action = "patched" if changed or removed else "unchanged"
            if info is None:
                info = await self._send("POST", "/v1/workspaces/upload", snap.files, {})
            if info.get("manifest_hash") != manifest_hash(manifest):
                self._forget(root)
                raise WorkspaceError(
                    "the server's copy does not match the files that were sent",
                    code="integrity_mismatch",
                    status=502,
                    hint="run it again to upload from scratch",
                )
            self._save(
                root,
                _State(url=self.url, workspace_id=info["workspace_id"], manifest=manifest),
            )
            took = round((time.perf_counter() - started) * 1000, 1)
            return SyncReport(
                **{k: info[k] for k in ("workspace_id", "file_count", "manifest_hash")},
                expires_at=info["expires_at"],
                action=action,
                sent=sent,
                deleted=deleted,
                skipped=snap.skipped,
                timings=Timings(upload_ms=took)
                if action == "uploaded"
                else Timings(delta_sync_ms=took),
            )

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """One MCP tool call on the server; its structured content."""
        response = await self._request(
            "POST",
            "/mcp",
            timeout=CALL_TIMEOUT,
            # A verification that timed out may still be running and was budgeted.
            resend=False,
            headers={"Accept": "application/json, text/event-stream"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            },
        )
        body = _json(response)
        result = body.get("result") or {}
        structured = result.get("structuredContent")
        if result.get("isError") or not isinstance(structured, dict):
            text = " ".join(c.get("text", "") for c in result.get("content", []))
            reason = text or (body.get("error") or {}).get("message") or "no structured result"
            raise WorkspaceError(f"{name} failed on the server: {reason}", code="cloud_tool_error")
        return structured

    async def delete(self, root: Path) -> None:
        """Remove the server's copy of ``root`` now instead of at its TTL."""
        root = root.resolve()
        state = self._load(root)
        if state is not None:
            await self._request("DELETE", f"/v1/workspaces/{state.workspace_id}")
            self._forget(root)

    async def _send(
        self, method: str, path: str, files: dict[str, bytes], fields: dict[str, str]
    ) -> dict[str, Any]:
        bundle = await asyncio.to_thread(pack, files)
        response = await self._request(
            method,
            path,
            data=fields,
            files={"bundle": ("workspace.tar.gz", bundle, "application/gzip")},
        )
        return _json(response)

    async def _request(
        self,
        method: str,
        path: str,
        *,
        timeout: httpx.Timeout = SYNC_TIMEOUT,
        resend: bool = True,
        headers: dict[str, str] | None = None,
        **kwargs: Any,
    ) -> httpx.Response:
        self._check_configured()
        headers = {**(headers or {}), "Authorization": f"Bearer {self._api_key}"}
        failure: WorkspaceError
        async with httpx.AsyncClient(base_url=self.url, timeout=timeout) as http:
            for attempt in range(ATTEMPTS):
                try:
                    response = await http.request(method, path, headers=headers, **kwargs)
                except httpx.HTTPError as exc:
                    timed_out = isinstance(exc, httpx.TimeoutException)
                    failure = WorkspaceError(
                        f"{'timed out talking to' if timed_out else 'cannot reach'} "
                        f"{self.url}: {type(exc).__name__}",
                        code="cloud_timeout" if timed_out else "cloud_unreachable",
                        status=504 if timed_out else 503,
                        hint="check CLOUD_API_URL and that the server is up",
                        retry_after_s=30,
                    )
                    again = resend or isinstance(exc, httpx.ConnectError | httpx.ConnectTimeout)
                else:
                    if response.is_success:
                        return response
                    failure = _failure(response)
                    again = failure.code == "workspace_busy" or (
                        response.status_code in RETRY_STATUSES
                        and (resend or response.status_code in {429, 503})
                    )
                if not again:
                    break
                if attempt < ATTEMPTS - 1:
                    await asyncio.sleep(self.backoff_s * 2**attempt)
        raise failure

    def _check_configured(self) -> None:
        parts = urlsplit(self.url)
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            raise WorkspaceError(
                f"CLOUD_API_URL={self.url!r} is not a URL",
                code="not_configured",
                hint="set it to the server's address, e.g. https://raceguard.example.com",
            )
        if parts.scheme == "http" and parts.hostname not in {"localhost", "127.0.0.1", "::1"}:
            raise WorkspaceError(
                "refusing to send source code and the API key over plain http",
                code="insecure_url",
                hint="use an https:// CLOUD_API_URL",
            )
        if not self._api_key:
            raise WorkspaceError(
                "CLOUD_API_KEY is not set", code="auth_failed", status=401, hint="export it"
            )

    # -- what the server had last ----------------------------------------

    def _load(self, root: Path) -> _State | None:
        state = self._states.get(root)
        if state is None:
            try:
                state = _State.model_validate_json((root / STATE_FILE).read_text("utf-8"))
            except (OSError, ValidationError):
                return None
        return state if state.url == self.url else None

    def _save(self, root: Path, state: _State) -> None:
        self._states[root] = state
        try:
            (root / STATE_FILE).parent.mkdir(exist_ok=True)
            (root / STATE_FILE).write_text(state.model_dump_json(), "utf-8")
        except OSError:
            pass  # a read-only checkout still gets deltas for this process's lifetime

    def _forget(self, root: Path) -> None:
        self._states.pop(root, None)
        try:
            (root / STATE_FILE).unlink(missing_ok=True)
        except OSError:
            pass


def _json(response: httpx.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise WorkspaceError(
            f"{response.request.url} did not answer with JSON",
            code="bad_response",
            status=502,
            hint="CLOUD_API_URL must be the server's root address, without /mcp",
        )
    return body


def _failure(response: httpx.Response) -> WorkspaceError:
    status = response.status_code
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict) and body.get("code"):
        return WorkspaceError(
            str(body.get("error")),
            code=str(body["code"]),
            status=status,
            hint=body.get("hint"),
            retry_after_s=body.get("retry_after_s"),
        )
    known = {
        401: ("auth_failed", "the server rejected CLOUD_API_KEY", "check the key on both sides"),
        403: ("auth_failed", "the server refused this key", None),
        404: ("not_supported", "the server has no workspace API", "check CLOUD_API_URL"),
        413: ("payload_too_large", "the upload is over the server's size limit", "raise MAX_UPLOAD_MB there, or ignore more files"),
    }  # fmt: skip
    code, message, hint = known.get(status, ("cloud_error", f"the server answered {status}", None))
    return WorkspaceError(message, code=code, status=status, hint=hint)
