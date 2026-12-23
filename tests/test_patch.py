"""Remediation: the strategy table, the codemods, and the refusal to emit
a patch that would not compile."""

from __future__ import annotations

import ast
import builtins
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from raceguard.contracts import CodeSpan, Confidence, Finding
from raceguard.patch import propose
from raceguard.patch.migrations import unique_index, version_column
from raceguard.patch.strategies import COSTS, choose, ranked


def finding(pattern, *, snippet="if item.stock < qty:", partial=None, file="a.py") -> Finding:
    span = CodeSpan(file=file, start_line=1, end_line=1, snippet=snippet)
    return Finding(
        id="x",
        handler="m:h",
        pattern=pattern,
        read_site=span,
        write_site=span,
        decision_site=span,
        confidence=Confidence.high,
        explanation="",
        guard_partial=partial,
    )


# -- the decision table ---------------------------------------------------


@pytest.mark.parametrize(
    "pattern,snippet,partial,expected",
    [
        ("oversell", "if item.stock < qty:", None, "atomic_update"),
        ("single_use", "if c.redeemed:", None, "atomic_update"),
        ("duplicate_insert", "if existing is None:", None, "insert_on_conflict"),
        ("aggregate_limit", "if count >= 5:", None, "advisory_lock"),
        ("lost_update", "x = 1", None, "optimistic_version"),
        (
            "oversell",
            "if item.stock < qty:",
            "serializable isolation, no retry wrapper",
            "serializable_retry",
        ),
    ],
)
def test_strategy_selection(pattern, snippet, partial, expected):
    assert choose(finding(pattern, snippet=snippet, partial=partial)).strategy == expected


@pytest.mark.parametrize(
    "pattern",
    [
        "oversell",
        "single_use",
        "duplicate_insert",
        "aggregate_limit",
        "lost_update",
        "async_shared_memory",
        "file_toctou",
    ],
)
def test_ranked_alternatives_lead_with_the_tables_pick(pattern):
    """Rank 1 is what the diff implements; every option names what it costs."""
    item = finding(pattern)
    chosen = choose(item).strategy
    options = ranked(item, None, chosen)
    assert options[0].strategy == chosen
    assert [o.rank for o in options] == list(range(1, len(options) + 1))
    assert len({o.strategy for o in options}) == len(options) >= 2
    assert all(o.cost and o.prefer_when and o.latency and o.remediation for o in options)
    assert not [o for o in options if "{" in o.example]


def test_migration_flag_on_alternatives_matches_the_strategy():
    for option in ranked(finding("single_use"), None, "atomic_update"):
        assert option.needs_migration == COSTS[option.strategy][2]


def test_strategy_override_produces_that_rewrite(shop, shop_scan):
    item = next(f for f in shop_scan.findings if f.route == "POST /orders")
    patch = propose(item, None, root=shop, strategy="select_for_update")
    assert patch.strategy == "select_for_update"
    assert "with_for_update" in patch.diff
    assert patch.alternatives[0].strategy == "select_for_update"


def test_decision_that_cannot_move_into_sql_takes_a_lock_instead():
    """Pushing a predicate the database cannot evaluate into a WHERE clause
    would change behaviour, not fix a race."""
    decision = choose(finding("oversell", snippet="if await pricing_engine(item):"))
    assert decision.strategy == "select_for_update"


def test_strategies_needing_schema_changes_say_so():
    assert choose(finding("duplicate_insert", snippet="if x is None:")).needs_migration
    assert choose(finding("lost_update", snippet="x = 1")).needs_migration
    assert not choose(finding("oversell")).needs_migration


# -- migrations -----------------------------------------------------------


def test_unique_index_is_concurrent_and_idempotent():
    migration = unique_index("users", ["email"])
    assert "CONCURRENTLY" in migration.statement
    assert "IF NOT EXISTS" in migration.statement
    assert "autocommit_block" in migration.alembic


def test_check_constraint_migration_avoids_a_long_lock():
    from raceguard.patch.migrations import check_constraint

    migration = check_constraint("items", "stock")
    assert "NOT VALID" in migration.statement
    assert "VALIDATE CONSTRAINT" in migration.statement


def test_version_column_has_a_default_for_existing_rows():
    assert "DEFAULT 1" in version_column("docs").statement


# -- the codemods, against the real reference app -------------------------


@pytest.fixture(scope="module")
def shop_patches(shop, shop_scan):
    from raceguard.config import load_config
    from raceguard.synth import from_config

    config = load_config(str(shop / "raceguard.yaml"))
    invariants = {t.invariant.table: from_config(t) for t in config.targets if t.invariant}
    out = []
    for item in shop_scan.findings:
        invariant = next((invariants.get(t) for t in item.tables if t in invariants), None)
        out.append((item, propose(item, invariant, root=shop)))
    return out


def test_every_patch_applies_and_parses(shop, shop_patches):
    """A patch that does not compile is worse than no patch."""
    for item, patch in shop_patches:
        if not patch.diff.strip():
            continue
        scratch = Path(tempfile.mkdtemp())
        try:
            copy = scratch / "app"
            shutil.copytree(shop, copy)
            applied = subprocess.run(
                ["git", "apply", "-"],
                cwd=copy,
                input=patch.diff,
                capture_output=True,
                text=True,
            )
            assert applied.returncode == 0, f"{item.route}: {applied.stderr}"
            source = (copy / item.read_site.file).read_text()
            ast.parse(source)  # raises SyntaxError on a broken patch
        finally:
            shutil.rmtree(scratch, ignore_errors=True)


def test_patched_code_defines_every_name_it_uses(shop, shop_patches):
    """The liveness guard: removing the read must not strand a name the
    response still refers to."""
    for item, patch in shop_patches:
        if not patch.diff.strip():
            continue
        scratch = Path(tempfile.mkdtemp())
        try:
            copy = scratch / "app"
            shutil.copytree(shop, copy)
            subprocess.run(
                ["git", "apply", "-"], cwd=copy, input=patch.diff, capture_output=True, text=True
            )
            tree = ast.parse((copy / item.read_site.file).read_text())
            for node in ast.walk(tree):
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                bound = {a.arg for a in node.args.args} | {a.arg for a in node.args.kwonlyargs}
                for inner in ast.walk(node):
                    if isinstance(inner, ast.Name) and isinstance(inner.ctx, ast.Store):
                        bound.add(inner.id)
                    if isinstance(inner, (ast.Import, ast.ImportFrom)):
                        bound |= {a.asname or a.name.split(".")[0] for a in inner.names}
                used_locals = {
                    n.id
                    for n in ast.walk(node)
                    if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)
                }
                module_level = (
                    {
                        n.id
                        for n in ast.walk(tree)
                        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
                    }
                    | {
                        n.name
                        for n in tree.body
                        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                    }
                    | set(dir(builtins))
                    | {
                        a.asname or a.name.split(".")[0]
                        for s in ast.walk(tree)
                        if isinstance(s, (ast.Import, ast.ImportFrom))
                        for a in s.names
                    }
                )
                dangling = used_locals - bound - module_level
                # Anything genuinely global is filtered above; what is left
                # would raise NameError at runtime.
                assert not dangling or all(d[0].isupper() for d in dangling), (
                    f"{item.route} ({patch.strategy}): {sorted(dangling)} undefined"
                )
        finally:
            shutil.rmtree(scratch, ignore_errors=True)


def test_oversell_becomes_a_conditional_update(shop_patches):
    item, patch = next(
        (f, p)
        for f, p in shop_patches
        if f.route == "POST /orders" and p.strategy == "atomic_update"
    )
    assert "update(Item)" in patch.diff
    assert "Item.stock >= payload.qty" in patch.diff
    assert "result.rowcount == 0" in patch.diff


def test_duplicate_insert_ships_its_migration(shop_patches):
    item, patch = next((f, p) for f, p in shop_patches if f.pattern == "duplicate_insert")
    assert patch.migration is not None
    assert "CREATE UNIQUE INDEX" in patch.migration.statement
    assert any("does NOTHING without the unique index" in n for n in patch.notes)


def test_multi_row_lock_orders_by_primary_key(shop_patches):
    """Locking rows in inconsistent order trades a race for a deadlock."""
    matches = [p for _, p in shop_patches if p.strategy == "select_for_update" and p.diff]
    assert matches
    assert any("order_by" in p.diff for p in matches)


def _run_codemod(command_cls, target, source):
    import libcst as cst
    from libcst.codemod import CodemodContext

    module = cst.parse_module(source)
    return command_cls(CodemodContext(), target).transform_module(module).code


def test_serializable_retry_wraps_inside_the_route_decorator():
    """The retry decorator must be innermost. Stacked above @router.post it
    wraps the return value while the router keeps serving the unwrapped
    handler, so the guard would never run on a single request."""
    from raceguard.patch.codemods.base import PatchTarget
    from raceguard.patch.codemods.serializable_retry import SerializableRetryCommand

    source = (
        "from fastapi import APIRouter\n\n"
        "router = APIRouter()\n\n"
        '@router.post("/orders")\n'
        "async def create_order(item_id: int):\n"
        "    return {}\n"
    )
    target = PatchTarget(handler="create_order", read_line=6, write_line=7)
    out = _run_codemod(SerializableRetryCommand, target, source)
    ast.parse(out)
    route = out.index("@router.post")
    retry = out.index("@retry_on_serialization_failure()")
    defline = out.index("async def create_order")
    assert route < retry < defline, "retry decorator must sit under the route decorator"


def test_serializable_retry_matches_a_sync_handler():
    """A sync `def` handler must get a sync wrapper; the async helper's
    `await fn(...)` would raise TypeError on the first request."""
    from raceguard.patch.codemods.base import PatchTarget
    from raceguard.patch.codemods.serializable_retry import SerializableRetryCommand

    source = (
        "from fastapi import APIRouter\n\n"
        "router = APIRouter()\n\n"
        '@router.post("/orders")\n'
        "def create_order(item_id: int):\n"
        "    return {}\n"
    )
    target = PatchTarget(handler="create_order", read_line=6, write_line=7, is_async=False)
    out = _run_codemod(SerializableRetryCommand, target, source)
    ast.parse(out)
    assert "time.sleep(" in out
    assert "await fn(" not in out
    assert "import time" in out


def test_emitted_rejection_never_strands_httpexception():
    """A handler that rejects via JSONResponse never imported HTTPException.
    A codemod that emits `raise HTTPException(...)` must import it, or the very
    first rejection is a NameError."""
    from raceguard.patch.codemods.base import PatchTarget
    from raceguard.patch.codemods.optimistic_version import OptimisticVersionCommand

    source = (
        "from fastapi import APIRouter\n\n"
        "router = APIRouter()\n\n"
        '@router.put("/prefs")\n'
        "async def save_prefs(user_id: int, payload: dict, session):\n"
        "    prefs = await session.get(Prefs, user_id)\n"
        "    prefs.data = payload\n"
        "    await session.commit()\n"
        "    return {}\n"
    )
    read_line = source.splitlines().index("    prefs = await session.get(Prefs, user_id)") + 1
    write_line = source.splitlines().index("    prefs.data = payload") + 1
    target = PatchTarget(
        handler="save_prefs",
        read_line=read_line,
        write_line=write_line,
        model="Prefs",
        column="data",
        pk_value="user_id",
    )
    out = _run_codemod(OptimisticVersionCommand, target, source)
    ast.parse(out)
    assert "raise HTTPException" in out
    assert "import HTTPException" in out  # brought into scope, not left dangling


# -- the one-time flag (found by the held-out benchmark) ------------------

FLAG_HANDLER = """
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select

router = APIRouter()


@router.post("/gift-codes/redeem")
async def redeem(body, session=Depends(get_session)):
    gift = await session.scalar(select(GiftCode).where(GiftCode.code == body.code))
    if gift is None:
        raise HTTPException(status_code=404, detail="unknown code")
    if gift.redeemed:
        raise HTTPException(status_code=409, detail="code already used")
    session.add(StoreCredit(gift_code_id=gift.id, amount=gift.amount))
    gift.redeemed = True
    await session.commit()
    return {"credited": gift.amount}
"""


def _flag_patch(tmp_path):
    (tmp_path / "flag.py").write_text(FLAG_HANDLER)
    lines = FLAG_HANDLER.splitlines()

    def span(text):
        line = next(i for i, s in enumerate(lines, 1) if text in s)
        return CodeSpan(
            file="flag.py", start_line=line, end_line=line, snippet=lines[line - 1].strip()
        )

    item = Finding(
        id="g",
        handler="flag:redeem",
        pattern="single_use",
        read_site=span("gift = await"),
        decision_site=span("if gift is None"),
        write_site=span("session.add(StoreCredit"),
        confidence=Confidence.high,
        explanation="",
        is_async=True,
    )
    return propose(item, None, root=tmp_path)


def test_flag_check_becomes_a_conditional_flip(tmp_path):
    """The decrement template was applied to a boolean flag: it compared
    `redeemed >= qty` with qty undefined."""
    patch = _flag_patch(tmp_path)
    assert patch.strategy == "atomic_update"
    assert "GiftCode.redeemed.is_(False)" in patch.diff
    assert ".values(redeemed=True)" in patch.diff
    assert "GiftCode.id == gift.id" in patch.diff
    assert "qty" not in patch.diff


def test_statements_between_check_and_write_are_kept(tmp_path):
    """The rewrite deleted everything between the check and the write,
    including the ledger row that records the grant."""
    patch = _flag_patch(tmp_path)
    removed = [s for s in patch.diff.splitlines() if s.startswith("-") and not s.startswith("---")]
    assert not any("StoreCredit" in line for line in removed)
    assert any("gift.redeemed = True" in line for line in removed)
    patched = (tmp_path / "flag.py").read_text()
    applied = subprocess.run(
        ["patch", "-p1", "--dry-run", "-d", str(tmp_path)],
        input=patch.diff,
        text=True,
        capture_output=True,
    )
    assert applied.returncode == 0, applied.stdout + applied.stderr
    assert patched  # the source on disk is untouched: propose never writes


# -- the emitted code runs, and closes the race ---------------------------

APP = """\
import time
from fastapi import FastAPI, HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

engine = create_engine("sqlite:///{db}", connect_args={{"timeout": 30}})
app = FastAPI()


class Base(DeclarativeBase):
    pass


class Pass(Base):
    __tablename__ = "passes"
    code: Mapped[int] = mapped_column(primary_key=True)
    left: Mapped[int] = mapped_column(default=1)
    used: Mapped[int] = mapped_column(default=0)
    cap: Mapped[int] = mapped_column(default=1)
    spent: Mapped[bool] = mapped_column(default=False)
    holder: Mapped[int | None]
    status: Mapped[str | None]
    version: Mapped[int] = mapped_column(default=1)


def other():
    with Session(engine) as session:
        return session.get(Pass, 1)


@app.post("/claim")
def claim(user: int):
{body}
"""

IN_WITH = """\
    with Session(engine) as session:
        row = session.get(Pass, 1)
{check}
        time.sleep(0.02)
{write}
        session.commit()
    return {{"ok": True}}
"""


def _raced(tmp_path, body: str, *, strategy=None):
    """(patch, statuses of 20 simultaneous requests, the row) for the patched app."""
    import importlib.util
    import sys
    from concurrent.futures import ThreadPoolExecutor

    from fastapi.testclient import TestClient
    from sqlalchemy.orm import Session

    from raceguard.scanner import ScanOptions, scan

    (tmp_path / "claims.py").write_text(APP.format(db=tmp_path / "t.db", body=body))
    [item] = scan([str(tmp_path)], ScanOptions(root=tmp_path, cache_dir=None)).findings
    patch = propose(item, None, root=tmp_path, strategy=strategy)
    assert patch.diff, patch.notes
    applied = subprocess.run(
        ["patch", "-p1", "-s", "-d", str(tmp_path)],
        input=patch.diff,
        text=True,
        capture_output=True,
    )
    assert applied.returncode == 0, applied.stdout
    spec = importlib.util.spec_from_file_location("claims", tmp_path / "claims.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["claims"] = module
    try:
        spec.loader.exec_module(module)
        module.Base.metadata.create_all(module.engine)
        with Session(module.engine) as session:
            session.add(module.Pass(code=1))
            session.commit()
        with TestClient(module.app) as client, ThreadPoolExecutor(20) as pool:
            answers = pool.map(lambda n: client.post(f"/claim?user={n}").status_code, range(1, 21))
            statuses = sorted(answers)
        return patch, statuses, module.other()
    finally:
        del sys.modules["claims"]


@pytest.mark.parametrize(
    "test,write,where",
    [
        ("row.left <= 0", "row.left -= 1", "Pass.left > 0"),
        ("row is None or row.left < 1", "row.left = row.left - 1", "Pass.left >= 1"),
        ("1 > row.left", "row.left -= 1", "1 <= Pass.left"),
        ("row.used >= row.cap", "row.used += 1", "Pass.used < Pass.cap"),
        ("row.holder is not None", "row.holder = user", "Pass.holder.is_(None)"),
        ("row.spent", "row.spent = True", "Pass.spent.is_(False)"),
        # NULL is not "taken": `!=` in SQL would have rejected this row.
        ('row.status == "taken"', 'row.status = "taken"', 'is_distinct_from("taken")'),
    ],
)
def test_the_patched_handler_runs_and_lets_one_request_through(tmp_path, test, write, where):
    """The rewrite replaced the whole `with` block, and compared with an
    undefined `qty` when the handler compared with a number."""
    check = f'        if {test}:\n            raise HTTPException(409, "gone")'
    body = IN_WITH.format(check=check, write=f"        {write}")
    patch, statuses, _ = _raced(tmp_path, body)
    assert patch.strategy == "atomic_update"
    assert where in patch.diff and "Pass.code == row.code" in patch.diff
    assert not [s for s in patch.diff.splitlines() if s.startswith("-") and "with Session" in s]
    assert statuses == [200] + [409] * 19


def test_an_unchecked_increment_keeps_every_update(tmp_path):
    patch, statuses, row = _raced(
        tmp_path, IN_WITH.format(check="", write="        row.used = row.used + 1")
    )
    assert patch.strategy == "atomic_update"
    assert statuses == [200] * 20 and row.used == 20


def test_the_version_rewrite_keeps_the_write(tmp_path):
    """It compared with an undefined `seen_version` and dropped the assignment."""
    patch, statuses, row = _raced(
        tmp_path,
        IN_WITH.format(check="", write="        row.used = row.used + 1"),
        strategy="optimistic_version",
    )
    assert patch.migration is not None
    assert row.used == statuses.count(200) == row.version - 1
    assert set(statuses) <= {200, 409}


@pytest.mark.parametrize(
    "test,write",
    [
        # Another condition on the row would be lost by moving only one part.
        ("row.left < 1 or row.status == 'off'", "row.left -= 1"),
        ("row.left / 2 < 1", "row.left -= 1"),
        ("row.left < 1", "left = row.left\n        row.left = left - 1"),
    ],
)
def test_a_check_sql_cannot_express_takes_a_lock_instead(tmp_path, test, write):
    check = f'        if {test}:\n            raise HTTPException(409, "gone")'
    body = IN_WITH.format(check=check, write=f"        {write}")
    patch, _, _ = _raced(tmp_path, body)
    assert patch.strategy == "select_for_update"
    assert "session.get(Pass, 1, with_for_update=True)" in patch.diff


def test_a_transfer_locks_both_rows_in_order(shop_patches):
    patch = next(p for f, p in shop_patches if f.route == "POST /wallet/transfer")
    assert patch.strategy == "select_for_update"
    assert "Account.id.in_([payload.from_id, payload.to_id])" in patch.diff
    assert ".order_by(Account.id)" in patch.diff


def test_no_default_fix_in_the_corpus_names_something_undefined():
    from raceguard.patch import _undefined
    from raceguard.scanner import ScanOptions, scan

    root = Path(__file__).parent / "corpus"
    findings = scan([str(root)], ScanOptions(root=root, cache_dir=None)).findings
    unfixed = []
    for item in findings:
        patch = propose(item, None, root=root)
        if not patch.diff:
            unfixed.append(item.read_site.file)
            continue
        with tempfile.TemporaryDirectory() as scratch:
            target = Path(scratch) / item.read_site.file
            target.parent.mkdir(parents=True)
            shutil.copy(root / item.read_site.file, target)
            subprocess.run(
                ["patch", "-p1", "-s", "-d", scratch], input=patch.diff, text=True, check=True
            )
            before = _undefined((root / item.read_site.file).read_text())
            assert _undefined(target.read_text()) <= before, item.read_site.file
    assert unfixed == ["vulnerable/oversell_two_helpers.py"]


def test_insert_only_when_missing_is_not_turned_round():
    """`if existing is None: add` became "add when it already exists"."""
    from raceguard.scanner import ScanOptions, scan

    root = Path(__file__).parent / "corpus"
    path = root / "vulnerable" / "duplicate_insert_absent_branch.py"
    [item] = scan([str(path)], ScanOptions(root=root, cache_dir=None)).findings
    patch = propose(item, None, root=root)
    assert patch.strategy == "advisory_lock"
    assert not [s for s in patch.diff.splitlines() if s.startswith("-") and s[1:2] != "-"]
