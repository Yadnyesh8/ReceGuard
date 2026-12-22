"""What may leave the laptop, and what the server accepts from anyone who sends."""

from __future__ import annotations

import asyncio
import base64
import gzip
import io
import os
import stat
import tarfile
import time
from pathlib import Path

import pytest
from test_mcp import _App, _settings

from raceguard.cloud.workspace_manager import MAX_PER_CLIENT, WorkspaceManager
from raceguard.errors import WorkspaceError
from raceguard.sync.client import CloudClient
from raceguard.sync.packager import MB, Limits, manifest_hash, manifest_of, pack, snapshot, unpack


def _write(root: Path, *paths: str) -> None:
    for path in paths:
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(path)


def _tar(*members: tarfile.TarInfo | tuple[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for member in members:
            if isinstance(member, tarfile.TarInfo):
                archive.addfile(member)
            else:
                info = tarfile.TarInfo(member[0])
                info.size = len(member[1])
                archive.addfile(info, io.BytesIO(member[1]))
    return buffer.getvalue()


def _special(kind: bytes, target: str = "") -> tarfile.TarInfo:
    info = tarfile.TarInfo("app/link.py")
    info.type, info.linkname = kind, target
    return info


def _header_bomb() -> bytes:
    """60 MB hidden in a long-name record, which is no file and has no file size."""
    record = tarfile.TarInfo("././@LongLink")
    record.type, record.size = tarfile.GNUTYPE_LONGNAME, 60 * MB
    return gzip.compress(record.tobuf(tarfile.GNU_FORMAT) + b"a" * 60 * MB)


# -- packaging ------------------------------------------------------------


def test_gitignore_decides_what_is_sent(tmp_path: Path):
    _write(tmp_path, "main.py", "notes.log", "keep.log", "data/big.csv", "pkg/a.tmp", "pkg/b.py")
    (tmp_path / ".gitignore").write_text("*.log\n!keep.log\n/data/\n")
    (tmp_path / "pkg" / ".gitignore").write_text("*.tmp\n")
    files = snapshot(tmp_path, Limits()).files
    assert list(files) == [".gitignore", "keep.log", "main.py", "pkg/.gitignore", "pkg/b.py"]


def test_a_gitignore_above_the_project_still_applies(tmp_path: Path):
    _write(tmp_path, ".git/HEAD", "services/api/main.py", "services/api/secrets.txt")
    (tmp_path / ".gitignore").write_text("secrets.txt\n")
    assert list(snapshot(tmp_path / "services" / "api", Limits()).files) == ["main.py"]


@pytest.mark.parametrize(
    "path",
    [
        ".env",
        ".env.production",
        "config/.ENV",
        ".git/config",
        "certs/server.key",
        "certs/server.pem",
        "id_rsa",
        "id_rsa.pub",
        ".aws/credentials",
        "gcp/service-account-prod.json",
        "terraform.tfstate",
        "app.sqlite3",
        "local.db",
        ".venv/lib/x.py",
        "web/node_modules/x/index.js",
        "pkg/__pycache__/m.cpython-313.pyc",
        "build/lib/m.py",
    ],
)
def test_secrets_and_build_output_never_leave_even_when_gitignore_allows_them(
    tmp_path: Path, path: str
):
    _write(tmp_path, "main.py", path)
    (tmp_path / ".gitignore").write_text(f"!{path}\n!*\n")
    assert list(snapshot(tmp_path, Limits()).files) == [".gitignore", "main.py"]


def test_a_symlink_is_reported_and_not_followed(tmp_path: Path):
    outside = tmp_path / "outside"
    _write(outside, "secret.txt")
    project = tmp_path / "project"
    _write(project, "main.py")
    (project / "file.txt").symlink_to(outside / "secret.txt")
    (project / "folder").symlink_to(outside)
    shot = snapshot(project, Limits())
    assert list(shot.files) == ["main.py"]
    assert {(s.path, s.reason) for s in shot.skipped} == {
        ("file.txt", "symlink"),
        ("folder", "symlink"),
    }


@pytest.mark.parametrize(
    "limits", [Limits(max_file_bytes=3), Limits(max_total_bytes=10), Limits(max_files=1)]
)
def test_a_project_over_a_limit_is_refused_before_it_is_sent(tmp_path: Path, limits: Limits):
    _write(tmp_path, "main.py", "other.py")
    with pytest.raises(WorkspaceError) as caught:
        snapshot(tmp_path, limits)
    assert (caught.value.code, caught.value.status) == ("limit_exceeded", 413)


def test_the_manifest_and_the_archive_depend_only_on_the_contents(tmp_path: Path):
    one, two = tmp_path / "one", tmp_path / "two"
    _write(one, "a.py", "b/c.py")
    _write(two, "b/c.py", "a.py")
    os.utime(two / "a.py", (1, 1))
    first, second = snapshot(one, Limits()), snapshot(two, Limits())
    assert manifest_hash(first.manifest) == manifest_hash(second.manifest)
    assert pack(first.files) == pack(second.files)
    assert unpack(io.BytesIO(pack(first.files)), Limits()) == first.files
    (two / "a.py").write_text("changed")
    assert manifest_hash(snapshot(two, Limits()).manifest) != manifest_hash(first.manifest)


def test_a_key_is_not_sent_over_plain_http_to_another_machine(tmp_path: Path):
    _write(tmp_path, "main.py")
    with pytest.raises(WorkspaceError) as caught:
        asyncio.run(CloudClient("http://cloud.example.com", "k").sync(tmp_path))
    assert caught.value.code == "insecure_url"


def test_an_unreachable_server_is_named(tmp_path: Path):
    _write(tmp_path, "main.py")
    with pytest.raises(WorkspaceError) as caught:
        asyncio.run(CloudClient("http://127.0.0.1:9", "k", backoff_s=0).sync(tmp_path))
    assert caught.value.code == "cloud_unreachable"


# -- the HTTP boundary ----------------------------------------------------


def _hosted(tmp_path: Path, **overrides):
    return _settings(
        **{"tokens": ["secret", "other"], "workspace_dir": tmp_path / "cloud", **overrides}
    )


async def _send(app: _App, bundle: bytes, *, token: str | None = "secret", to: str = "upload"):
    return await app.client.request(
        "POST" if to == "upload" else "PATCH",
        f"/v1/workspaces/{to}",
        files={"bundle": ("w.tar.gz", bundle, "application/gzip")},
        headers={"Authorization": f"Bearer {token}"} if token else {},
    )


GOOD = pack({"main.py": b"x = 1\n"})


@pytest.mark.parametrize(
    "bundle,status,code",
    [
        (_tar(("../../escape.py", b"x")), 400, "unsafe_path"),
        (_tar(("app/../../escape.py", b"x")), 400, "unsafe_path"),
        (_tar(("/tmp/escape.py", b"x")), 400, "unsafe_path"),
        (_tar(("C:\\escape.py", b"x")), 400, "unsafe_path"),
        (_tar(_special(tarfile.SYMTYPE, "/etc/passwd")), 400, "unsafe_member"),
        (_tar(_special(tarfile.LNKTYPE, "main.py")), 400, "unsafe_member"),
        (_tar(_special(tarfile.FIFOTYPE)), 400, "unsafe_member"),
        (_tar(_special(tarfile.CHRTYPE)), 400, "unsafe_member"),
        (_tar(("a", b"x"), ("a/b", b"x")), 400, "invalid_archive"),
        (_tar(("a", b"x"), ("a", b"y")), 400, "invalid_archive"),
        (b"not a tar.gz", 400, "invalid_archive"),
        (GOOD[:-12], 400, "invalid_archive"),
        (_tar((".env", b"KEY=1")), 400, "empty_workspace"),
        (_tar(("big.py", b"0" * (2 * MB + 1))), 413, "limit_exceeded"),
        (_tar(*((f"{i}.py", b"") for i in range(2001))), 413, "limit_exceeded"),
        (_tar(*((f"{i}.py", b"0" * 2 * MB) for i in range(13))), 413, "limit_exceeded"),
        (_header_bomb(), 413, "limit_exceeded"),
    ],
)
def test_a_hostile_archive_is_refused_and_leaves_nothing(tmp_path, bundle, status, code):
    async def go():
        async with _App(_hosted(tmp_path)) as app:
            answer = await _send(app, bundle)
            assert (answer.status_code, answer.json()["code"]) == (status, code)
            assert [p for p in tmp_path.rglob("*") if p.name != "cloud"] == []

    asyncio.run(go())


def test_the_body_is_capped_before_it_is_parsed(tmp_path: Path):
    async def go():
        async with _App(_hosted(tmp_path)) as app:
            assert (await _send(app, os.urandom(27 * MB))).status_code == 413

    asyncio.run(go())


def test_every_workspace_route_needs_a_key_even_in_anonymous_mode(tmp_path: Path):
    async def go():
        for settings in (
            _hosted(tmp_path),
            _hosted(tmp_path, tokens=[], allow_anonymous=True),
        ):
            async with _App(settings) as app:
                for token in (None, "nope"):
                    assert (await _send(app, GOOD, token=token)).status_code == 401
                    assert (await _send(app, GOOD, token=token, to="ws_x/files")).status_code == 401
                assert (await app.client.delete("/v1/workspaces/ws_x")).status_code == 401
                assert (app.runtime.workspaces is None) == (not settings.tokens)
        assert not (tmp_path / "cloud").exists()

    asyncio.run(go())


def test_a_workspace_is_private_to_the_client_that_uploaded_it(tmp_path: Path):
    async def go():
        async with _App(_hosted(tmp_path)) as app:
            created = await _send(app, GOOD)
            assert created.status_code == 201
            body = created.json()
            assert {"workspace_id", "file_count", "manifest_hash", "expires_at"} <= set(body)
            assert body["manifest"] == manifest_of({"main.py": b"x = 1\n"})
            assert body["manifest_hash"] == manifest_hash(body["manifest"])
            url = f"/v1/workspaces/{body['workspace_id']}"
            stranger = {"Authorization": "Bearer other"}
            assert (await app.client.delete(url, headers=stranger)).status_code == 404
            theirs = await _send(app, GOOD, token="other", to=f"{body['workspace_id']}/files")
            assert theirs.status_code == 404

            [directory] = (tmp_path / "cloud").iterdir()
            assert stat.S_IMODE((tmp_path / "cloud").stat().st_mode) == 0o700
            assert (directory / "src" / "main.py").read_bytes() == b"x = 1\n"
            mine = {"Authorization": "Bearer secret"}
            assert (await app.client.delete(url, headers=mine)).status_code == 204
            assert not directory.exists()

    asyncio.run(go())


def test_the_tools_take_code_inline_or_as_an_archive_and_keep_no_copy(tmp_path: Path):
    source = Path(__file__).parent / "fixtures" / "seats" / "main.py"
    archive = base64.b64encode(pack({"main.py": source.read_bytes()})).decode()

    async def go():
        async with _App(_hosted(tmp_path)) as app:

            async def call(name: str, **arguments) -> dict:
                answer = await app.rpc("tools/call", {"name": name, "arguments": arguments})
                return answer.json()["result"]["structuredContent"]["result"]

            inline = [{"path": "main.py", "content": source.read_text()}]
            for sent in ({"files": inline}, {"archive_base64": archive}):
                scan = await call("analyze_handler", **sent)
                assert scan["candidates"][0]["file_path"] == "main.py", scan
            assert list((tmp_path / "cloud").iterdir()) == []

            escape = [{"path": "../x.py", "content": ""}]
            assert (await call("analyze_handler", files=escape))["code"] == "unsafe_path"
            assert (await call("analyze_handler", archive_base64="?"))["code"] == "invalid_archive"
            assert (await call("analyze_handler", workspace_id="ws_x"))["code"] == (
                "workspace_not_found"
            )

            made = await call("upload_workspace", files=inline)
            assert "manifest" not in made
            outside = await call(
                "analyze_handler", workspace_id=made["workspace_id"], path="/etc/hosts"
            )
            assert "error" in outside
            edit = [{"path": "main.py", "content": "x = 1\n"}]
            await call("update_workspace_files", workspace_id=made["workspace_id"], files=edit)
            after = await call("analyze_handler", workspace_id=made["workspace_id"])
            assert after["candidates"] == []

    asyncio.run(go())


# -- the manager ----------------------------------------------------------


def _manager(tmp_path: Path, **overrides) -> WorkspaceManager:
    return WorkspaceManager(tmp_path / "ws", **{"ttl_s": 60, "limits": Limits(), **overrides})


def test_a_patch_changes_only_what_it_names_and_a_stale_one_is_refused(tmp_path: Path):
    manager = _manager(tmp_path)
    made = manager.create("me", {"a.py": b"1", "pkg/b.py": b"2", "c.py": b"3"})
    src = tmp_path / "ws" / made.workspace_id / "src"
    changed = manager.update(
        made.workspace_id,
        "me",
        {"a.py": b"new", ".env": b"KEY=1"},
        ["pkg/b.py"],
        base_manifest_hash=made.manifest_hash,
    )
    assert sorted(p.name for p in src.iterdir()) == ["a.py", "c.py"]
    assert changed.manifest_hash == manifest_hash(manifest_of({"a.py": b"new", "c.py": b"3"}))
    assert [s.path for s in changed.skipped] == [".env"]
    with pytest.raises(WorkspaceError) as caught:
        manager.update(
            made.workspace_id, "me", {"a.py": b"x"}, [], base_manifest_hash=made.manifest_hash
        )
    assert caught.value.code == "manifest_conflict"
    for files, deleted in (({"../x": b""}, []), ({}, ["../../x"])):
        with pytest.raises(WorkspaceError) as caught:
            manager.update(made.workspace_id, "me", files, deleted)
        assert caught.value.code == "unsafe_path"
    assert (src / "a.py").read_bytes() == b"new"


def test_patches_cannot_add_up_past_the_limit(tmp_path: Path):
    manager = _manager(tmp_path, limits=Limits(max_total_bytes=10))
    made = manager.create("me", {"a.py": b"0" * 6})
    with pytest.raises(WorkspaceError) as caught:
        manager.update(made.workspace_id, "me", {"b.py": b"0" * 6}, [])
    assert caught.value.status == 413


def test_an_idle_workspace_expires_and_one_in_use_does_not(tmp_path: Path):
    manager = _manager(tmp_path, ttl_s=0.2)
    idle = manager.create("me", {"a.py": b"1"}).workspace_id
    busy = manager.create("me", {"a.py": b"1"}).workspace_id
    crashed = tmp_path / "ws" / "ws_left_by_a_crash"
    crashed.mkdir()
    unrelated = tmp_path / "ws" / "notes"
    unrelated.mkdir()
    with manager.open(busy, "me") as src:
        with pytest.raises(WorkspaceError) as caught:
            manager.update(busy, "me", {"a.py": b"2"}, [])
        assert caught.value.code == "workspace_busy"
        time.sleep(0.3)
        with pytest.raises(WorkspaceError):
            manager.update(idle, "me", {}, [])
        assert manager.sweep() == 2
        assert src.exists() and unrelated.exists() and not crashed.exists()
    manager.update(busy, "me", {}, [])
    manager.close()
    assert [p.name for p in (tmp_path / "ws").iterdir()] == ["notes"]


def test_one_client_cannot_fill_the_disk_or_push_out_another(tmp_path: Path):
    manager = _manager(tmp_path)
    other = manager.create("other", {"a.py": b"1"}).workspace_id
    ids = [manager.create("me", {"a.py": b"1"}).workspace_id for _ in range(MAX_PER_CLIENT + 1)]
    kept = {p.name for p in (tmp_path / "ws").iterdir()}
    assert kept == {other, *ids[1:]}
