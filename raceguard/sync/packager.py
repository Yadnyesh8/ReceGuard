"""Turn a project directory into a snapshot that is safe to send, and read one back.

Three filters run in this order, and only the last can be overridden by the
project: symlinks are never followed, ``HARD_EXCLUDE`` always applies, and
``.gitignore`` decides the rest. A ``!.env`` line therefore cannot leak a secret.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import re
import stat
import tarfile
import zlib
from collections.abc import Iterable, Mapping
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
from typing import BinaryIO, Literal

from pathspec import GitIgnoreSpec
from pydantic import BaseModel, Field

from ..errors import WorkspaceError

MB = 1024 * 1024
# Header, padding and pax records around each tar member, bounded by clean_path.
TAR_OVERHEAD = 4096

HARD_EXCLUDE_DIRS = frozenset(
    ".git .hg .svn .env .venv venv node_modules __pycache__ .pytest_cache .mypy_cache .ruff_cache "
    ".tox .nox dist build .raceguard .aws .azure .gcloud .ssh .gnupg .kube .docker".split()
)
HARD_EXCLUDE_FILES = tuple(
    "*.pyc *.db *.sqlite* .env .env.* .envrc *.pem *.key *.p12 *.pfx *.jks *.keystore *.ppk "
    "id_rsa* id_dsa* id_ecdsa* id_ed25519* credentials credentials.json credentials.csv "
    "application_default_credentials.json service-account*.json service_account*.json "
    "client_secret*.json kubeconfig .netrc _netrc .pgpass .npmrc .pypirc .git-credentials "
    ".vault-token .htpasswd *.tfstate *.tfstate.* *.tfvars".split()
)

SkipReason = Literal["excluded", "symlink", "special", "unreadable", "unsafe_name"]


class Limits(BaseModel):
    max_total_bytes: int = 25 * MB
    max_file_bytes: int = 2 * MB
    max_files: int = 2000

    def check(self, path: str, size: int, *, count: int, total: int) -> None:
        """Refuse ``path`` if it, or the running count and total including it, is too much."""
        if size > self.max_file_bytes:
            problem = (
                f"{path} is {size / MB:.1f} MB, over the {self.max_file_bytes / MB:g} MB file limit"
            )
        elif count > self.max_files:
            problem = f"more than {self.max_files} files"
        elif total > self.max_total_bytes:
            problem = f"more than {self.max_total_bytes / MB:g} MB uncompressed (reached at {path})"
        else:
            return
        raise WorkspaceError(
            f"the workspace is too large: {problem}",
            code="limit_exceeded",
            status=413,
            hint="ignore data and build output in .gitignore, or point at a smaller directory",
        )


class Skipped(BaseModel):
    path: str
    reason: SkipReason


class InlineFile(BaseModel):
    path: str = Field(description="POSIX path relative to the project root")
    content: str


class Snapshot(BaseModel):
    files: dict[str, bytes]
    skipped: list[Skipped] = Field(default_factory=list)

    @property
    def manifest(self) -> dict[str, str]:
        return manifest_of(self.files)


def manifest_of(files: Mapping[str, bytes]) -> dict[str, str]:
    return {path: hashlib.sha256(files[path]).hexdigest() for path in sorted(files)}


def manifest_hash(manifest: Mapping[str, str]) -> str:
    return hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()


def clean_path(name: str) -> str:
    """The canonical relative POSIX form of ``name``, or a 400."""
    path = PurePosixPath(name)
    try:
        lengths = [len(part.encode()) for part in path.parts]
    except UnicodeEncodeError:
        lengths = [256]
    if (
        not path.parts
        or path.is_absolute()
        or ".." in path.parts
        or re.search(r"[\\\x00-\x1f\x7f]|^[A-Za-z]:", name)
        or max(lengths) > 255
        or sum(lengths) > 1024
    ):
        raise WorkspaceError(f"unsafe path {name!r}", code="unsafe_path")
    return str(path)


def hard_excluded(path: str) -> bool:
    """A trailing slash marks a directory: ``build/`` is excluded, a file ``build`` is not."""
    *directories, name = path.lower().split("/")
    return not HARD_EXCLUDE_DIRS.isdisjoint(directories) or any(
        fnmatchcase(name, pattern) for pattern in HARD_EXCLUDE_FILES
    )


def _ignore_file(directory: Path) -> list[tuple[Path, GitIgnoreSpec]]:
    try:
        lines = (directory / ".gitignore").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return [(directory, GitIgnoreSpec.from_lines(lines.splitlines()))]


def _inherited_ignores(root: Path) -> list[tuple[Path, GitIgnoreSpec]]:
    """The .gitignore files above ``root``, up to the repository it belongs to."""
    if (root / ".git").exists():
        return []
    specs: list[tuple[Path, GitIgnoreSpec]] = []
    for parent in root.parents:
        specs = _ignore_file(parent) + specs
        if (parent / ".git").exists():
            return specs
    return []


def _ignored(path: Path, specs: list[tuple[Path, GitIgnoreSpec]], *, directory: bool) -> bool:
    for base, spec in reversed(specs):
        relative = path.relative_to(base).as_posix() + ("/" if directory else "")
        verdict = spec.check_file(relative).include
        if verdict is not None:
            return verdict
    return False


def snapshot(root: Path, limits: Limits) -> Snapshot:
    root = root.resolve()
    if not root.is_dir():
        raise WorkspaceError(f"{root} is not a directory", code="not_a_directory")
    files: dict[str, bytes] = {}
    skipped: list[Skipped] = []

    def skip(relative: str, reason: SkipReason) -> None:
        printable = relative.encode("utf-8", "backslashreplace").decode()
        skipped.append(Skipped(path=printable, reason=reason))

    total = 0
    pending = [(root, _inherited_ignores(root))]
    while pending:
        directory, inherited = pending.pop()
        specs = inherited + _ignore_file(directory)
        try:
            entries = list(os.scandir(directory))
        except OSError:
            skip(directory.relative_to(root).as_posix(), "unreadable")
            continue
        for entry in entries:
            path = Path(entry.path)
            relative = path.relative_to(root).as_posix()
            is_dir = entry.is_dir(follow_symlinks=False)
            if hard_excluded(relative + "/" if is_dir else relative):
                # Caches and virtualenvs are noise. A source package that happens
                # to be called build/ or dist/ is something to say out loud.
                if not is_dir or entry.name.lower() in {"build", "dist"}:
                    skip(relative, "excluded")
                continue
            if _ignored(path, specs, directory=is_dir):
                continue
            if entry.is_symlink():
                skip(relative, "symlink")
                continue
            if is_dir:
                pending.append((path, specs))
                continue
            try:
                clean_path(relative)
            except WorkspaceError:
                skip(relative, "unsafe_name")
                continue
            try:
                info = entry.stat(follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode):
                    skip(relative, "special")
                    continue
                total += info.st_size
                limits.check(relative, info.st_size, count=len(files) + 1, total=total)
                files[relative] = path.read_bytes()
            except OSError:
                skip(relative, "unreadable")
    if not files:
        raise WorkspaceError(
            f"nothing to upload under {root}",
            code="empty_workspace",
            hint="every file is excluded or ignored by .gitignore",
        )
    return Snapshot(
        files=dict(sorted(files.items())), skipped=sorted(skipped, key=lambda s: s.path)
    )


# ponytail: every file ships as 0644, so a reset hook must be `sh reset.sh`, not
# `./reset.sh`. Add the exec bit to the manifest if that ever matters.
def pack(files: Mapping[str, bytes]) -> bytes:
    """A tar.gz whose bytes depend only on the paths and contents."""
    buffer = io.BytesIO()
    with (
        gzip.GzipFile(filename="", fileobj=buffer, mode="wb", mtime=0) as compressed,
        tarfile.open(fileobj=compressed, mode="w", format=tarfile.PAX_FORMAT) as archive,
    ):
        for path in sorted(files):
            member = tarfile.TarInfo(path)
            member.size = len(files[path])
            archive.addfile(member, io.BytesIO(files[path]))
    return buffer.getvalue()


class _Capped(io.RawIOBase):
    """Stops a decompression bomb, wherever in the archive it hides."""

    def __init__(self, raw: BinaryIO | gzip.GzipFile, limit: int) -> None:
        self.raw, self.left, self.limit = raw, limit, limit

    def read(self, size: int = -1) -> bytes:
        data = self.raw.read(self.left + 1 if size < 0 else min(size, self.left + 1))
        self.left -= len(data)
        if self.left < 0:
            raise WorkspaceError(
                f"the archive expands past {self.limit / MB:.0f} MB",
                code="limit_exceeded",
                status=413,
            )
        return data


def unpack(archive: BinaryIO, limits: Limits) -> dict[str, bytes]:
    """Every regular file in a tar.gz, in memory. Nothing is written, so a
    rejected archive leaves no trace, and ``limits`` bounds the memory."""
    files: dict[str, bytes] = {}
    total = 0
    ceiling = limits.max_total_bytes + (limits.max_files + 8) * TAR_OVERHEAD
    try:
        with (
            gzip.GzipFile(fileobj=archive, mode="rb") as raw,
            tarfile.open(fileobj=_Capped(raw, ceiling), mode="r|") as tar,
        ):
            for member in tar:
                if member.isdir():
                    if member.name.strip("./"):
                        clean_path(member.name)
                    continue
                if not member.isreg() or member.issparse():
                    raise WorkspaceError(
                        f"{member.name!r} is a link or special file", code="unsafe_member"
                    )
                path = clean_path(member.name)
                if path in files:
                    raise WorkspaceError(f"{path!r} appears twice", code="invalid_archive")
                total += member.size
                limits.check(path, member.size, count=len(files) + 1, total=total)
                stream = tar.extractfile(member)
                assert stream is not None
                files[path] = stream.read()
    except (tarfile.TarError, OSError, EOFError, zlib.error, ValueError) as exc:
        raise WorkspaceError(f"not a readable tar.gz: {exc}", code="invalid_archive") from exc
    return files


def from_inline(files: Iterable[InlineFile], limits: Limits) -> dict[str, bytes]:
    result: dict[str, bytes] = {}
    total = 0
    for file in files:
        path, data = clean_path(file.path), file.content.encode()
        if path in result:
            raise WorkspaceError(f"{path!r} appears twice", code="invalid_archive")
        total += len(data)
        limits.check(path, len(data), count=len(result) + 1, total=total)
        result[path] = data
    return result
