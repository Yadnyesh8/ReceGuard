"""Uploaded code on the server: one private directory per workspace, short lived.

``{base}/{workspace_id}/src`` is the uploaded snapshot and nothing here or in the
harness writes to it except an upload or a patch: verification copies it first,
and the scanner's cache lives beside it. A workspace belongs to the client that
uploaded it, and anyone else gets the same 404 as for an id that never existed.
"""

from __future__ import annotations

import logging
import os
import secrets
import shutil
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

from pydantic import BaseModel, Field

from ..errors import ConfigError, WorkspaceError
from ..sync.packager import (
    Limits,
    Skipped,
    clean_path,
    hard_excluded,
    manifest_hash,
    manifest_of,
)

log = logging.getLogger("raceguard.cloud")

PREFIX = "ws_"
MAX_PER_CLIENT = 10
PUBLIC_WORKSPACES = 200  # shared by everyone on a public server, where there are no clients


class WorkspaceInfo(BaseModel):
    workspace_id: str
    file_count: int
    manifest_hash: str
    expires_at: datetime
    skipped: list[Skipped] = Field(default_factory=list)
    # path -> SHA-256. The upload route sends it; a tool result leaves it out,
    # since an agent has no use for two thousand hashes in its context.
    manifest: dict[str, str] = Field(default_factory=dict, exclude=True)


@dataclass
class _Workspace:
    id: str
    owner: str
    manifest: dict[str, str] = field(default_factory=dict)
    sizes: dict[str, int] = field(default_factory=dict)
    used_at: float = field(default_factory=time.time)
    pins: int = 0


# ponytail: one process, one registry, one lock held across file writes. Move the
# registry to a database and lock per workspace before running several replicas.
class WorkspaceManager:
    def __init__(
        self, base: Path, *, ttl_s: int, limits: Limits, max_per_client: int = MAX_PER_CLIENT
    ) -> None:
        self.base, self.ttl_s, self.limits = base, ttl_s, limits
        self.max_per_client = max_per_client
        self._workspaces: dict[str, _Workspace] = {}
        self._lock = threading.RLock()

    def _prepare_base(self) -> None:
        self.base.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = self.base.lstat()
        # /tmp is shared: someone else may have created this name first.
        if self.base.is_symlink() or (hasattr(os, "geteuid") and info.st_uid != os.geteuid()):
            raise ConfigError(
                f"workspace storage {self.base} is a symlink or belongs to another user",
                hint="set WORKSPACE_STORAGE_DIR to a directory this server owns",
            )
        self.base = self.base.resolve()

    def create(self, owner: str, files: dict[str, bytes]) -> WorkspaceInfo:
        with self._lock:
            self._prepare_base()
            workspace = _Workspace(id=PREFIX + secrets.token_urlsafe(18), owner=owner)
            skipped = self._apply(workspace, files, [])
            if not workspace.manifest:
                shutil.rmtree(self.base / workspace.id, ignore_errors=True)
                raise WorkspaceError("the workspace has no files", code="empty_workspace")
            self._workspaces[workspace.id] = workspace
            mine = [w for w in self._workspaces.values() if w.owner == owner]
            idle = sorted((w for w in mine if not w.pins), key=lambda w: w.used_at)
            for stale in idle[: max(0, len(mine) - self.max_per_client)]:
                self._remove(stale)
            return self._info(workspace, skipped)

    def update(
        self,
        workspace_id: str,
        owner: str,
        files: dict[str, bytes],
        deleted: list[str],
        *,
        base_manifest_hash: str | None = None,
    ) -> WorkspaceInfo:
        """Apply a delta. An empty one only refreshes the TTL."""
        with self._lock:
            workspace = self._get(workspace_id, owner)
            if base_manifest_hash and base_manifest_hash != manifest_hash(workspace.manifest):
                raise WorkspaceError(
                    f"workspace {workspace_id} is not at the version this patch was made from",
                    code="manifest_conflict",
                    status=409,
                    hint="upload the full workspace again",
                )
            skipped: list[Skipped] = []
            if files or deleted:
                if workspace.pins:
                    raise WorkspaceError(
                        f"workspace {workspace_id} is being scanned or verified",
                        code="workspace_busy",
                        status=409,
                        retry_after_s=5,
                    )
                skipped = self._apply(workspace, files, deleted)
            return self._info(workspace, skipped)

    @contextmanager
    def open(self, workspace_id: str, owner: str) -> Iterator[Path]:
        """The snapshot directory, held in place until the caller is done with it."""
        with self._lock:
            workspace = self._get(workspace_id, owner)
            workspace.pins += 1
        try:
            yield self.base / workspace.id / "src"
        finally:
            with self._lock:
                workspace.pins -= 1
                workspace.used_at = time.time()

    def delete(self, workspace_id: str, owner: str) -> None:
        with self._lock:
            workspace = self._get(workspace_id, owner)
            if workspace.pins:
                raise WorkspaceError(
                    f"workspace {workspace_id} is being scanned or verified",
                    code="workspace_busy",
                    status=409,
                    retry_after_s=5,
                )
            self._remove(workspace)

    def sweep(self) -> int:
        """Remove expired workspaces, and directories a crashed server left behind."""
        with self._lock:
            expired = [w for w in self._workspaces.values() if self._expired(w)]
            for workspace in expired:
                self._remove(workspace)
            orphans = [
                path
                for path in self.base.glob(f"{PREFIX}*")
                if path.name not in self._workspaces
                and time.time() - path.lstat().st_mtime > self.ttl_s
            ]
            for path in orphans:
                shutil.rmtree(path, ignore_errors=True)
        if expired or orphans:
            log.info("removed %d expired workspace(s)", len(expired) + len(orphans))
        return len(expired) + len(orphans)

    def close(self) -> None:
        with self._lock:
            for workspace in list(self._workspaces.values()):
                self._remove(workspace)

    def _expired(self, workspace: _Workspace) -> bool:
        return not workspace.pins and time.time() - workspace.used_at > self.ttl_s

    def _get(self, workspace_id: str, owner: str) -> _Workspace:
        workspace = self._workspaces.get(workspace_id)
        if workspace is None or workspace.owner != owner or self._expired(workspace):
            raise WorkspaceError(
                f"no workspace {workspace_id!r}: it expired, was deleted, or is not yours",
                code="workspace_not_found",
                status=404,
                hint="upload it again",
            )
        workspace.used_at = time.time()
        return workspace

    def _info(self, workspace: _Workspace, skipped: list[Skipped]) -> WorkspaceInfo:
        return WorkspaceInfo(
            workspace_id=workspace.id,
            file_count=len(workspace.manifest),
            manifest_hash=manifest_hash(workspace.manifest),
            expires_at=datetime.fromtimestamp(workspace.used_at + self.ttl_s, UTC),
            skipped=skipped,
            manifest=dict(sorted(workspace.manifest.items())),
        )

    def _remove(self, workspace: _Workspace) -> None:
        self._workspaces.pop(workspace.id, None)
        shutil.rmtree(self.base / workspace.id, ignore_errors=True)

    def _apply(
        self, workspace: _Workspace, files: dict[str, bytes], deleted: list[str]
    ) -> list[Skipped]:
        """Check the whole result first, so a refused patch changes nothing."""
        # A sender that skips its own filter still does not get a key stored here.
        files = {clean_path(path): data for path, data in files.items()}
        skipped = [Skipped(path=p, reason="excluded") for p in files if hard_excluded(p)]
        files = {p: data for p, data in files.items() if not hard_excluded(p)}
        gone = [p for p in map(clean_path, deleted) if p in workspace.manifest and p not in files]

        sizes = {p: size for p, size in workspace.sizes.items() if p not in gone}
        sizes |= {p: len(data) for p, data in files.items()}
        total = 0
        for count, (path, size) in enumerate(sizes.items(), start=1):
            total += size
            self.limits.check(path, size, count=count, total=total)
            if any(str(parent) in sizes for parent in PurePosixPath(path).parents):
                raise WorkspaceError(
                    f"{path!r} is inside a path that is also a file", code="invalid_archive"
                )

        src = self.base / workspace.id / "src"
        try:
            src.mkdir(mode=0o700, parents=True, exist_ok=True)
            for path in gone:
                (src / path).unlink(missing_ok=True)
                for parent in (src / path).parents:
                    if parent == src or any(parent.iterdir()):
                        break
                    parent.rmdir()
            for path, data in files.items():
                target = src / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
        except OSError as exc:
            # Half applied is worse than gone: a 404 makes the client upload again.
            self._remove(workspace)
            raise WorkspaceError(
                f"could not store the workspace: {exc.strerror or exc}",
                code="storage_failed",
                status=507,
            ) from exc
        workspace.manifest = {
            p: digest for p, digest in workspace.manifest.items() if p not in gone
        } | manifest_of(files)
        workspace.sizes = sizes
        return skipped
