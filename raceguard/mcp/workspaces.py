"""Run a tool against code that is not on this server's disk.

``cloud_tools`` returns the decorator the tools register with. What it does depends
on which end of the wire this process is:

* stdio with CLOUD_API_URL set: sync the local project to the server, call the same
  tool there with the workspace id, and hand back its answer.
* http: accept ``workspace_id``, ``files`` or ``archive_base64``, and run the tool
  with the sandbox pointed at that snapshot instead of the project root.
* public http: the same, but code is required, and the call runs in its own process.
* otherwise: register the tool unchanged.
"""

from __future__ import annotations

import base64
import binascii
import functools
import inspect
import io
import json
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Annotated, Any

from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import BaseModel, Field

from ..cloud.workspace_manager import WorkspaceInfo, WorkspaceManager
from ..errors import RaceGuardError, WorkspaceError
from ..sync.client import CloudClient, SyncReport
from ..sync.packager import InlineFile, Limits, from_inline, unpack
from . import isolate
from .budget import current_client
from .runtime import Runtime
from .sandbox import Sandbox, SandboxViolation, current_sandbox

# Stands in for the snapshot's directory in results; the client puts its own back.
ROOT_LABEL = "<workspace>"

PUBLIC_TOOLS = {"analyze_handler", "check_hygiene", "get_finding", "suggest_fix"}
PUBLIC_NOTE = """

        This server cannot see your files. Pass the route files and the modules
        they call in `files`, or a workspace_id from upload_workspace.
        """
PUBLIC_UPLOAD = """CHEAP: stores a copy of some files here and returns its workspace_id.

Send the route files and the modules they call, with paths relative to the
project root, then pass the id to the other tools instead of the files. The copy
is deleted after a period without use; `expires_at` says when. Leave out .env
files, keys and anything else secret.
"""

WorkspaceId = Annotated[
    str | None, Field(description="An uploaded workspace, from upload_workspace or the CLI.")
]
Files = Annotated[
    list[InlineFile] | None,
    Field(description="Or the code itself, for this call only: a few files with their contents."),
]
Archive = Annotated[
    str | None, Field(description="Or a base64 tar.gz of the project, for this call only.")
]


class ToolError(BaseModel):
    """A refusal an agent can act on, rather than an exception it cannot."""

    error: str
    hint: str | None = None
    retryable: bool = False
    retry_after_s: int | None = None
    code: str | None = None  # stable, for packaging, upload and workspace failures


def cloud_tools(mcp: Any, runtime: Runtime) -> Callable[[ToolAnnotations], Callable]:
    if runtime.workspaces is not None:
        _register_upload_tools(mcp, runtime.workspaces, public=runtime.settings.public)

    def tool(annotations: ToolAnnotations) -> Callable:
        def register(fn: Callable) -> Callable:
            wrapped = fn
            if runtime.settings.public and fn.__name__ not in PUBLIC_TOOLS:
                return fn
            if runtime.cloud is not None:
                wrapped = _forwarded(fn, runtime.project, runtime.cloud)
            elif runtime.workspaces is not None:
                wrapped = _in_workspace(fn, runtime.workspaces, public=runtime.settings.public)
            mcp.tool(annotations=annotations)(wrapped)
            return fn

        return register

    return tool


def write_predictions(destination: Path, predictions: dict) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(predictions, indent=2) + "\n", encoding="utf-8")


def _failure(returns: Any, exc: RaceGuardError) -> BaseModel:
    """``exc`` in the shape the tool already uses for its own refusals."""
    code = getattr(exc, "code", "server_misconfigured")
    retry = getattr(exc, "retry_after_s", None)
    if isinstance(returns, type) and issubclass(returns, BaseModel):
        return returns(**{"error": exc.render(), "code": code, "retry_after_s": retry})
    return ToolError(
        error=exc.message,
        hint=exc.hint,
        code=code,
        retry_after_s=retry,
        retryable=retry is not None,
    )


# -- the server -----------------------------------------------------------


def _decode(files: list[InlineFile] | None, archive: str | None, limits: Limits):
    if (files is None) == (archive is None):
        raise WorkspaceError("pass exactly one of files and archive_base64", code="invalid_request")
    if files is not None:
        return from_inline(files, limits)
    try:
        data = base64.b64decode(archive or "", validate=True)
    except binascii.Error as exc:
        raise WorkspaceError(
            f"archive_base64 is not base64: {exc}", code="invalid_archive"
        ) from exc
    return unpack(io.BytesIO(data), limits)


def _in_workspace(fn: Callable, workspaces: WorkspaceManager, *, public: bool) -> Callable:
    signature = inspect.signature(fn, eval_str=True)

    @functools.wraps(fn)
    def call(
        workspace_id: str | None = None,
        files: list[InlineFile] | None = None,
        archive_base64: str | None = None,
        **kwargs: Any,
    ) -> Any:
        nothing_sent = workspace_id is None and files is None and archive_base64 is None
        if nothing_sent and not public:
            return fn(**kwargs)
        owner = current_client.get()
        one_shot = None
        try:
            if nothing_sent:
                raise WorkspaceError(
                    "no code was sent, and this server cannot see your files",
                    code="no_code",
                    hint="pass the route files and the modules they call in `files`",
                )
            if workspace_id is None:
                contents = _decode(files, archive_base64, workspaces.limits)
                workspace_id = one_shot = workspaces.create(owner, contents).workspace_id
            elif files is not None or archive_base64 is not None:
                raise WorkspaceError(
                    "pass workspace_id or the code, not both",
                    code="invalid_request",
                    hint="use update_workspace_files to change an uploaded workspace",
                )
            with workspaces.open(workspace_id, owner) as src:
                if public:
                    answer = isolate.run(src, fn.__name__, kwargs)
                    return _structured(_relabelled(answer, str(src)))
                sandbox = Sandbox(src, uploaded=True)
                token = current_sandbox.set(sandbox)
                try:
                    return _relabelled(fn(**kwargs), str(sandbox.root))
                finally:
                    current_sandbox.reset(token)
        except RaceGuardError as exc:
            return _failure(signature.return_annotation, exc)
        finally:
            if one_shot is not None:
                with suppress(WorkspaceError):
                    workspaces.delete(one_shot, owner)

    if public:
        call.__doc__ = (fn.__doc__ or "").rstrip() + PUBLIC_NOTE
    source = {"workspace_id": WorkspaceId, "files": Files, "archive_base64": Archive}
    call.__signature__ = signature.replace(  # type: ignore[attr-defined]
        parameters=[
            *signature.parameters.values(),
            *(
                inspect.Parameter(
                    name, inspect.Parameter.POSITIONAL_OR_KEYWORD, default=None, annotation=kind
                )
                for name, kind in source.items()
            ),
        ]
    )
    return call


def _structured(answer: dict[str, Any]) -> CallToolResult:
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(answer, indent=2))],
        structured_content=answer,
    )


def _relabelled(result: Any, root: str) -> Any:
    if isinstance(result, BaseModel):
        text = result.model_dump_json().replace(root, ROOT_LABEL)
        return type(result).model_validate_json(text)
    return json.loads(json.dumps(result, ensure_ascii=False).replace(root, ROOT_LABEL))


def _register_upload_tools(mcp: Any, workspaces: WorkspaceManager, *, public: bool) -> None:
    writes = ToolAnnotations(
        read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False
    )

    @mcp.tool(annotations=writes, description=PUBLIC_UPLOAD if public else None)
    def upload_workspace(
        files: Files = None, archive_base64: Archive = None
    ) -> WorkspaceInfo | ToolError:
        """CHEAP: stores a copy of a project here and returns its workspace_id.

        Pass that id to every other tool. For a whole repository prefer the CLI,
        `raceguard upload-workspace <repo_path>`, which filters out secrets and
        ignored files before anything leaves the machine. The copy is deleted
        after a period without use; `expires_at` says when.
        """
        try:
            contents = _decode(files, archive_base64, workspaces.limits)
            return workspaces.create(current_client.get(), contents)
        except RaceGuardError as exc:
            return _failure(None, exc)  # type: ignore[return-value]

    @mcp.tool(annotations=writes)
    def update_workspace_files(
        workspace_id: str,
        files: list[InlineFile] | None = None,
        deleted: list[str] | None = None,
    ) -> WorkspaceInfo | ToolError:
        """CHEAP: sends only the files an edit changed, before verify_patch.

        `files` are added or replaced whole; `deleted` are paths to remove.
        """
        try:
            return workspaces.update(
                workspace_id,
                current_client.get(),
                from_inline(files or [], workspaces.limits),
                deleted or [],
            )
        except RaceGuardError as exc:
            return _failure(None, exc)  # type: ignore[return-value]


# -- the client -----------------------------------------------------------


def _forwarded(fn: Callable, project: Sandbox, cloud: CloudClient) -> Callable:
    signature = inspect.signature(fn, eval_str=True)
    path_key = next((k for k in ("path", "config_path") if k in signature.parameters), "")

    @functools.wraps(fn)
    async def call(**kwargs: Any) -> Any:
        try:
            local = project.resolve(kwargs.get(path_key))
            root = project.anchor(local)
            out = project.resolve(root / kwargs["out"]) if "out" in kwargs else None
            report = await cloud.sync(root)
            arguments = {k: v for k, v in kwargs.items() if v is not None and k != "out"}
            if path_key in arguments:
                arguments[path_key] = local.relative_to(root).as_posix()
            arguments["workspace_id"] = report.workspace_id
            answer = await cloud.call_tool(fn.__name__, arguments)
            label = json.dumps(str(root), ensure_ascii=False)[1:-1]
            answer = json.loads(json.dumps(answer, ensure_ascii=False).replace(ROOT_LABEL, label))
            result = answer["result"] if set(answer) == {"result"} else answer
            if out is not None and not result.get("error"):
                write_predictions(out, result["predictions"])
                result["path"] = str(out)
        except SandboxViolation as exc:
            hint = "restart with --project-root to change it"
            refusal = WorkspaceError(str(exc), code="unsafe_path", hint=hint)
            return _failure(signature.return_annotation, refusal)
        except OSError as exc:
            return _failure(
                signature.return_annotation, WorkspaceError(str(exc), code="local_file_error")
            )
        except RaceGuardError as exc:
            return _failure(signature.return_annotation, exc)
        result["sync"] = _summary(report)
        if result.get("timings"):
            result["timings"] |= report.timings.model_dump(exclude_none=True)
        return _structured(answer)

    call.__signature__ = signature  # type: ignore[attr-defined]
    return call


def _summary(report: SyncReport) -> dict[str, Any]:
    return {
        "workspace_id": report.workspace_id,
        "action": report.action,
        "files_sent": len(report.sent),
        "files_deleted": len(report.deleted),
        "expires_at": report.expires_at,
        **report.timings.model_dump(exclude_none=True),
        # Not sent, so not scanned: a finding in one of these cannot show up.
        "not_uploaded": [f"{s.path} ({s.reason})" for s in report.skipped],
    }
