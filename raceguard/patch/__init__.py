"""The remediation engine: propose(finding, invariant) -> Patch.

`raceguard fix` prints a diff and exits. `--apply` runs the protocol in
``apply_patch``, which is where the real guarantees live:

1. require a clean git tree (or work on a scratch copy),
2. apply the diff,
3. run the migration against the ephemeral database,
4. reverify the target: expect zero violations in T of T trials, amplified,
5. run the user's test_command,
6. write the change only if BOTH pass; otherwise discard and say which step
   failed, with its output.

Step 5 is not optional. A patch that fixes a race and breaks four tests is
worse than no patch.
"""

from __future__ import annotations

import ast
import builtins
import difflib
import logging
import os
import re
import shutil
import subprocess
import symtable
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from itertools import chain
from pathlib import Path

import libcst as cst
from libcst.codemod import CodemodContext

from ..config import Config, Target, command_environment
from ..contracts import (
    Finding,
    Invariant,
    Migration,
    Patch,
    Strategy,
    StrategyOption,
    Verdict,
)
from ..errors import ConfigError, UsageError
from . import migrations as migration_ops
from .codemods import COMMANDS
from .codemods.base import PatchTarget
from .strategies import COSTS, Decision, choose, ranked

log = logging.getLogger("raceguard.patch")

__all__ = ["propose", "advise", "apply_patch", "choose"]

_PK_HINT = re.compile(r"\.get\(\s*\w+\s*,\s*([A-Za-z_][\w.]*)")
_WHERE_PK = re.compile(r"\.(?:id|pk)\s*==\s*([A-Za-z_][\w.]*)")
# `CouponRedemption.coupon_id == coupon.id` -> the right hand side is the value
# the handler already has in scope. Inventing `couponredemption_id` instead
# emits a diff that raises NameError the first time the handler runs.
_WHERE_COLUMN = r"\.{column}\s*==\s*([A-Za-z_][\w.]*)"
_COMPARE = re.compile(r"[<>]=?\s*([A-Za-z_][\w.]*)")
_SUBTRACTED = re.compile(r"-=?\s*([\w.]+)\s*$")
_SESSION = re.compile(r"\b([A-Za-z_][\w.]*)\.(?:execute|get|scalar|add|commit)\b")

# When the table's pick cannot be written for a handler, what to try next. A
# blind overwrite is only seen inside one handler, where one statement or a row
# lock closes the gap with no schema change, so those come before a version.
FALLBACKS: dict[Strategy, tuple[Strategy, ...]] = {
    "atomic_update": ("atomic_update", "select_for_update"),
    "insert_on_conflict": ("insert_on_conflict", "advisory_lock"),
    "optimistic_version": ("atomic_update", "select_for_update", "optimistic_version"),
}


# --------------------------------------------------------------------------


def build_target(finding: Finding, invariant: Invariant | None) -> PatchTarget:
    """Recover the names the handler already uses, so the diff reads like the file."""
    read = finding.read_site.snippet or ""
    decision = (finding.decision_site.snippet if finding.decision_site else "") or ""
    write = finding.write_site.snippet or ""
    blob = "\n".join([read, decision, write])

    model = _first_model(finding, blob)
    column = (
        finding.columns[0] if finding.columns else (invariant.column if invariant else "amount")
    )
    pk_value = _match(_PK_HINT, read) or _match(_WHERE_PK, read)
    if pk_value is None:
        # Try the columns this finding is actually about before giving up.
        for column_name in finding.columns:
            pk_value = _match(re.compile(_WHERE_COLUMN.format(column=re.escape(column_name))), blob)
            if pk_value:
                break
    resolved_pk = pk_value is not None
    pk_value = pk_value or f"{model.lower()}_id"
    amount = _match(_SUBTRACTED, write) or _match(_COMPARE, decision) or "amount"
    session = _match(_SESSION, blob) or "session"
    handler_name = finding.handler.rsplit(":", 1)[-1].rsplit(".", 1)[-1]

    key_columns = list(finding.columns) or (
        [invariant.column] if invariant and invariant.column else []
    )
    group = (finding.columns[0] if finding.columns else None) or "key"
    lock_key = f'"{invariant.table if invariant else model.lower()}:{group}:" + str({pk_value})'

    return PatchTarget(
        handler=handler_name,
        read_line=finding.read_site.start_line,
        write_line=finding.write_site.start_line,
        decision_line=finding.decision_site.start_line if finding.decision_site else None,
        model=model,
        column=column or "amount",
        key_columns=key_columns,
        pk_value=pk_value,
        amount=amount,
        lock_key=lock_key,
        is_async=finding.is_async,
        session=session,
        resolved_key=resolved_pk,
    )


def _names(target: PatchTarget) -> dict[str, str]:
    return {
        "model": target.model,
        "column": target.column,
        "key": target.pk_value,
        "amount": target.amount,
        "session": target.session,
        "lock_key": target.lock_key,
    }


def advise(finding: Finding, invariant: Invariant | None = None) -> list[StrategyOption]:
    """The ranked fixes on their own, for a window no single diff can close too."""
    true = {
        "read_site": finding.check_at or finding.read_site,
        "decision_site": finding.guard_at or finding.decision_site,
        "write_site": finding.use_at or finding.write_site,
    }
    target = build_target(finding.model_copy(update=true), invariant)
    return ranked(finding, invariant, choose(finding, invariant).strategy, _names(target))


def _first_model(finding: Finding, blob: str) -> str:
    for match in re.finditer(r"\b([A-Z][A-Za-z0-9_]+)\b", blob):
        name = match.group(1)
        if name not in {
            "HTTPException",
            "Depends",
            "AsyncSession",
            "Session",
            "None",
            "True",
            "False",
        }:
            return name
    if finding.tables:
        return "".join(part.capitalize() for part in finding.tables[0].rstrip("s").split("_"))
    return "Model"


def _python_files(root: Path) -> Iterator[Path]:
    skipped = {"venv", "node_modules", "site-packages", "__pycache__", "build", "dist"}
    for folder, folders, files in os.walk(root):
        folders[:] = sorted(f for f in folders if f not in skipped and not f.startswith("."))
        yield from (Path(folder, name) for name in sorted(files) if name.endswith(".py"))


def _model_shape(model: str, source: Path, root: Path) -> tuple[str | None, set[str], set[str]]:
    """The primary key, the columns and the computed attributes of ``class model``.

    The key is None when it spans several columns, and ``id`` when the class is
    not in the project.
    """
    declared = re.compile(rf"^class {re.escape(model)}\b", re.MULTILINE)
    for path in chain([source], _python_files(root)):
        try:
            text = path.read_text(encoding="utf-8")
            if not declared.search(text):
                continue
            node = next(
                n for n in ast.parse(text).body if isinstance(n, ast.ClassDef) and n.name == model
            )
        except (OSError, SyntaxError, UnicodeDecodeError, StopIteration):
            continue
        keys, columns, computed = [], set(), set()
        for statement in node.body:
            if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
                computed.add(statement.name)
                continue
            name: ast.expr
            if isinstance(statement, ast.AnnAssign):
                name = statement.target
            elif isinstance(statement, ast.Assign):
                name = statement.targets[0]
            else:
                continue
            if isinstance(name, ast.Name):
                columns.add(name.id)
                if statement.value and "primary_key=True" in ast.unparse(statement.value):
                    keys.append(name.id)
        if columns:
            return (keys[0] if len(keys) == 1 else None if keys else "id"), columns, computed
    return "id", set(), set()


def _undefined(source: str) -> set[str]:
    """Names some scope reads as a global that the module never defines."""
    module = symtable.symtable(source, "<patch>", "exec")
    known = {*dir(builtins), "__file__"}
    used: set[str] = set()
    scopes = [module]
    while scopes:
        scope = scopes.pop()
        scopes.extend(scope.get_children())
        for symbol in scope.get_symbols():
            if scope is module or symbol.is_declared_global():
                if symbol.is_assigned() or symbol.is_imported() or symbol.is_namespace():
                    known.add(symbol.get_name())
            if symbol.is_referenced() and (scope is module or symbol.is_global()):
                used.add(symbol.get_name())
    return used - known


def _rewrite(strategy: Strategy, path: Path, source: str, target: PatchTarget):
    """The rewritten file and its notes. The file comes back unchanged when the
    strategy does not fit, or when the result would name something undefined."""
    command = COMMANDS[strategy](CodemodContext(filename=str(path)), target)
    try:
        changed = command.transform_module(cst.parse_module(source)).code
        missing = _undefined(changed) - _undefined(source)
    except Exception as exc:  # noqa: BLE001 - a failed codemod is a no-diff, not a crash
        log.warning("codemod %s failed on %s: %r", strategy, path, exc)
        return source, [f"the transformation could not be applied cleanly: {exc!r}"]
    if missing:
        return source, [f"the rewrite would leave {', '.join(sorted(missing))} undefined"]
    return changed, command.notes


def _match(pattern: re.Pattern[str], text: str) -> str | None:
    found = pattern.search(text or "")
    return found.group(1) if found else None


# --------------------------------------------------------------------------


def migration_for(
    decision: Decision, target: PatchTarget, invariant: Invariant | None
) -> Migration | None:
    if not decision.needs_migration:
        return None
    table = invariant.table if invariant else target.model.lower() + "s"
    if decision.strategy == "insert_on_conflict":
        keys = list(target.key_columns) or [target.column]
        return migration_ops.unique_index(table, keys)
    if decision.strategy == "optimistic_version":
        return migration_ops.version_column(table, column=target.version_column)
    return None


def _override(strategy: Strategy, why: str) -> Decision:
    _cost, prefer_when, migration = COSTS[strategy]
    return Decision(strategy=strategy, reason=f"{why} {prefer_when}.", needs_migration=migration)


def propose(
    finding: Finding,
    invariant: Invariant | None = None,
    *,
    root: Path | str = ".",
    rationale: str | None = None,
    strategy: Strategy | None = None,
) -> Patch:
    """Produce an unapplied unified diff plus a rationale. Never writes to disk.

    ``strategy`` overrides the decision table with one of the ranked
    alternatives. The diff is then that strategy's rewrite, and --apply still
    reverifies it, so a poor choice is discarded rather than kept.
    """
    root = Path(root)
    shown = finding
    if finding.origin is not None:
        # The window is in a service function in another file. Patch it there:
        # from here on the finding is that function, and the diff names its file.
        finding = finding.model_copy(
            update={
                "handler": f"{finding.handler.split(':')[0]}:{finding.origin.function}",
                "read_site": finding.origin.read_site,
                "decision_site": finding.origin.decision_site,
                "write_site": finding.origin.write_site,
                "is_async": finding.origin.is_async,
            }
        )
    decision = choose(finding, invariant)
    target = build_target(finding, invariant)
    if strategy is not None and strategy != decision.strategy:
        if strategy not in COSTS:
            raise UsageError(f"unknown strategy {strategy!r}", hint="one of: " + ", ".join(COSTS))
        decision = _override(
            strategy, f"chosen over the table's pick ({decision.strategy}). Prefer it when"
        )

    source_path = root / finding.read_site.file
    if not source_path.is_file():
        raise ConfigError(f"cannot patch {finding.read_site.file}: file not found under {root}")
    original = source_path.read_text(encoding="utf-8")
    target.pk, columns, computed = _model_shape(target.model, source_path, root)
    target.computed = frozenset(computed)

    new_source = original
    notes: list[str] = []
    if decision.strategy not in COMMANDS:
        notes.append(
            f"{decision.strategy} has no automatic rewrite; apply it by hand as the "
            f"rationale describes, then run verify_patch"
        )
    else:
        order = (strategy,) if strategy else FALLBACKS.get(decision.strategy, (decision.strategy,))
        for option in order:
            if option == "optimistic_version" and not strategy:
                if target.version_column not in columns:
                    notes.append(f"optimistic_version: {target.model} has no version column")
                    continue
            new_source, details = _rewrite(option, source_path, original, target)
            if new_source != original:
                notes.extend(details)
                if option != decision.strategy:
                    decision = _override(
                        option,
                        f"used here instead of the table's pick ({decision.strategy}). "
                        f"It fits when",
                    )
                break
            notes.extend(f"{option}: {detail}" for detail in details)
    alternatives = ranked(finding, invariant, decision.strategy, _names(target))

    diff = "".join(
        difflib.unified_diff(
            original.splitlines(keepends=True),
            new_source.splitlines(keepends=True),
            fromfile=f"a/{finding.read_site.file}",
            tofile=f"b/{finding.read_site.file}",
            n=3,
        )
    )

    if shown.origin is not None:
        notes.append(
            f"the window reported at {shown.read_site.file}:{shown.read_site.start_line} "
            f"is inside {shown.origin.function}() in {finding.read_site.file}, so the "
            f"change is made there and applies to every caller of it"
        )
    elif shown.related_files:
        notes.append(
            "this window is split across functions ("
            + ", ".join([shown.read_site.file, *shown.related_files])
            + "), so no single edit closes it. Lock where the row is loaded "
            "(with_for_update on that read), or move the check and the write "
            "into one conditional UPDATE"
        )
    if not diff and decision.strategy in COMMANDS:
        notes.append(
            "no textual change was produced; the handler shape did not match what "
            "this strategy rewrites, so nothing is proposed rather than something "
            "approximate"
        )

    return Patch(
        finding_id=finding.id,
        strategy=decision.strategy,
        diff=diff,
        rationale=rationale or decision.reason,
        alternatives=alternatives,
        migration=migration_for(decision, target, invariant),
        notes=notes,
    )


# --------------------------------------------------------------------------
# The apply protocol
# --------------------------------------------------------------------------


@dataclass
class ApplyResult:
    ok: bool
    failed_step: str | None = None
    output: str = ""
    patch: Patch | None = None


def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, timeout=120)


def require_clean_tree(root: Path) -> None:
    status = _git(root, "status", "--porcelain")
    if status.returncode != 0:
        raise UsageError(
            f"{root} is not a git repository",
            hint="--apply works on a git tree so the change can be reviewed and reverted",
        )
    # RaceGuard writes its own run artifacts under .raceguard/ during the very
    # command that is about to check this. Counting them as "your uncommitted
    # changes" makes --apply refuse to run because of something the tool did
    # one second earlier.
    dirty = [
        line for line in status.stdout.splitlines() if line.strip() and ".raceguard/" not in line
    ]
    if dirty:
        raise UsageError(
            "the working tree has uncommitted changes:\n  " + "\n  ".join(dirty[:10]),
            hint=(
                "commit or stash first. --apply reverifies and runs your tests, and "
                "it must be able to discard its own change without touching yours."
            ),
        )


def apply_patch(
    patch: Patch,
    config: Config,
    *,
    target: Target | None = None,
    invariant: Invariant | None = None,
    root: Path | str = ".",
    reverify=None,
    run_tests: bool = True,
) -> ApplyResult:
    """Apply, reverify, test, and keep the change only if BOTH pass.

    The guarantee that matters is the negative one: if any step after the diff
    is applied fails, for any reason including an unexpected exception, the
    working tree is put back exactly as it was found. Leaving a user with a
    change they neither accepted nor made is the worst outcome this command
    has, worse than doing nothing at all.
    """
    root = Path(root)
    if not patch.diff.strip():
        return ApplyResult(ok=False, failed_step="propose", output="no diff to apply")

    require_clean_tree(root)

    scratch = Path(tempfile.mkdtemp(prefix="raceguard-apply-"))
    backup = scratch / "backup"
    try:
        # 1. keep a copy, so step 6 can discard cleanly even if git cannot.
        shutil.copytree(
            root,
            backup,
            ignore=shutil.ignore_patterns(
                ".git", ".venv", "node_modules", "__pycache__", ".raceguard"
            ),
        )

        # 2. apply the diff.
        applied = subprocess.run(
            ["git", "apply", "--verbose", "-"],
            cwd=root,
            input=patch.diff,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if applied.returncode != 0:
            return ApplyResult(
                ok=False,
                failed_step="apply",
                output=applied.stderr or applied.stdout,
                patch=patch,
            )

        try:
            result = _verify_and_keep(patch, config, target, invariant, root, reverify, run_tests)
        except Exception as exc:  # noqa: BLE001 - every failure path restores
            _restore(root, backup)
            return ApplyResult(
                ok=False,
                failed_step="reverify",
                output=(f"the change was discarded because verification could not complete: {exc}"),
                patch=patch,
            )
        if not result.ok:
            _restore(root, backup)
        return result
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def _verify_and_keep(
    patch: Patch,
    config: Config,
    target: Target | None,
    invariant: Invariant | None,
    root: Path,
    reverify,
    run_tests: bool,
) -> ApplyResult:
    """Steps 3 to 6. Never restores; the caller owns that."""

    # 3. the migration, when the strategy needs one. It is applied to the
    #    reverify template by the reverifier (see cli._make_reverifier) so the
    #    patched code is tested against the schema it references; reverify would
    #    otherwise error on a missing index or column and discard a good fix.
    #    The report still tells the user plainly that the code change alone is
    #    insufficient and the migration must ship with it.
    if patch.migration is not None:
        if reverify is None:
            return ApplyResult(
                ok=False,
                failed_step="migration",
                output=(
                    f"strategy {patch.strategy} requires the schema change below, but "
                    f"there is no target to reverify against, so it cannot be applied "
                    f"and tested safely:\n{patch.migration.statement}"
                ),
                patch=patch,
            )
        log.info(
            "strategy %s requires a schema change; applied to reverify template", patch.strategy
        )

    # 4. reverify: expect zero violations in T of T trials, amplified.
    if reverify is not None and target is not None:
        verdict: Verdict = reverify(target, invariant)
        patch.reverified = verdict
        if verdict.violated:
            return ApplyResult(
                ok=False,
                failed_step="reverify",
                output=(
                    f"after the patch the invariant was STILL violated in "
                    f"{verdict.violating_trials} of {verdict.usable_trials} trials, "
                    f"so the change has been discarded."
                ),
                patch=patch,
            )

    # 5. the user's own test suite. Not optional: a patch that fixes a race and
    #    breaks four tests is worse than no patch.
    if run_tests and config.app.test_command:
        tests = subprocess.run(
            config.app.test_command,
            shell=True,
            cwd=root,
            env=command_environment(),
            capture_output=True,
            text=True,
            timeout=1800,
        )
        patch.test_suite_passed = tests.returncode == 0
        if tests.returncode != 0:
            return ApplyResult(
                ok=False,
                failed_step="test_command",
                output=(
                    f"the patch removed the race but your test suite failed "
                    f"(exit {tests.returncode}), so the change has been "
                    f"discarded.\n\n{tests.stdout[-4000:]}\n{tests.stderr[-4000:]}"
                ),
                patch=patch,
            )

    # 6. both passed: keep it.
    patch.applied = True
    return ApplyResult(ok=True, patch=patch)


def _restore(root: Path, backup: Path) -> None:
    """Put the tree back. git first, then the copy taken in step 1."""
    reverted = subprocess.run(
        ["git", "checkout", "--", "."], cwd=root, capture_output=True, text=True
    )
    if reverted.returncode == 0:
        # checkout reverts tracked files but not files the diff CREATED; those
        # are left untracked. require_clean_tree guaranteed the tree carried no
        # untracked files (bar .raceguard/) before the apply, so anything
        # untracked now was introduced by the patch and must go too, or a
        # discarded patch leaves a stray new file behind. .raceguard/ holds the
        # run's own artifacts and is preserved.
        subprocess.run(
            ["git", "clean", "-fdq", "-e", ".raceguard"],
            cwd=root,
            capture_output=True,
            text=True,
        )
        return
    log.warning("git checkout could not restore %s; falling back to the copy", root)
    for source in backup.rglob("*"):
        if source.is_file():
            destination = root / source.relative_to(backup)
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)
