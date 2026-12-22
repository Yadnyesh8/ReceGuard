"""Windows traced across files, and what does and does not close them.

Every guard is tested with its near miss: code that looks protected and is not.
Suppressing the near miss would hide a real race, which is the worse mistake.
"""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from raceguard.contracts import CandidateFinding, Confidence, ScanResult
from raceguard.scanner import ScanOptions, scan

MODELS = """
from sqlalchemy import ForeignKey, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

class Base(DeclarativeBase): ...

class Item(Base):
    __tablename__ = "items"
    id: Mapped[int] = mapped_column(primary_key=True)
    stock: Mapped[int]
    version: Mapped[int]
    status: Mapped[str]

    @property
    def sellable(self) -> bool:
        return self.status == "on_sale"

class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str]

class Member(Base):
    __tablename__ = "members"
    id: Mapped[int] = mapped_column(primary_key=True)
    handle: Mapped[str] = mapped_column(unique=True)
"""

HEAD = """
import asyncio
from pathlib import Path
from fastapi import APIRouter, HTTPException
from sqlalchemy import select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from starlette.concurrency import run_in_threadpool
from app.models import Item, Member, User
router = APIRouter()
LOCK = asyncio.Lock()
OTHER_LOCK = asyncio.Lock()
GATE = asyncio.Semaphore(10)
CACHE: dict[str, int] = {}
COUNT = 0
DIR = Path("/srv/slots")
"""


def project(root: Path, **modules: str) -> ScanResult:
    package = root / "app"
    package.mkdir()
    for name, body in {"__init__": "", "models": MODELS, **modules}.items():
        (package / f"{name}.py").write_text(textwrap.dedent(body))
    result = scan([str(root)], ScanOptions(min_confidence=Confidence.low, root=root))
    assert not result.errors, result.errors
    return result


def handler(root: Path, body: str, *, args: str = "session, item_id: int, qty: int") -> ScanResult:
    route = f'\n@router.post("/x")\nasync def act({args}):\n'
    return project(root, routes=HEAD + route + textwrap.indent(textwrap.dedent(body), "    "))


def line_of(root: Path, module: str, needle: str) -> int:
    lines = (root / "app" / f"{module}.py").read_text().splitlines()
    (hit,) = [n for n, line in enumerate(lines, 1) if needle in line]
    return hit


# -- where the window is ----------------------------------------------------

REPO = """
import asyncio
from sqlalchemy import select
from app.models import Item

CACHE: dict[str, int] = {}

async def get_item(session, item_id):
    return await session.scalar(select(Item).where(Item.id == item_id))

async def set_stock(session, item, value):
    item.stock = value
    await session.commit()

async def peek(key):
    return CACHE.get(key, 0)

async def store(key, value):
    CACHE[key] = value

def is_free(path):
    return not path.exists()

def claim(path, who):
    path.write_text(who)
"""

SERVICE = """
import asyncio
from fastapi import HTTPException
from app import repo

async def buy(session, item_id, qty):
    item = await repo.get_item(session, item_id)
    if item.stock < qty:
        raise HTTPException(409)
    await repo.set_stock(session, item, item.stock - qty)

async def bump(key):
    seen = await repo.peek(key)
    await asyncio.sleep(0)
    await repo.store(key, seen + 1)

def take(path, who):
    if not repo.is_free(path):
        raise HTTPException(409)
    repo.claim(path, who)
"""

ROUTES = """
from pathlib import Path
from fastapi import APIRouter
from app import service
router = APIRouter()

@router.post("/items/{item_id}/buy")
async def buy(item_id: int, qty: int, session):
    await service.buy(session, item_id, qty)

@router.put("/counters/{key}")
async def count(key: str):
    await service.bump(key)

@router.patch("/slots/{name}")
def slot(name: str):
    service.take(Path("/srv") / name, "me")
"""


def test_window_inside_one_handler(tmp_path):
    result = handler(
        tmp_path,
        """
        item = await session.get(Item, item_id)
        if item.stock < qty:
            raise HTTPException(409)
        item.stock -= qty
        await session.commit()
        """,
    )
    (finding,) = result.findings
    c = CandidateFinding.of(finding)
    assert c.finding_id == finding.id
    assert (c.route, c.http_method, c.function_name) == ("/x", "POST", "act")
    assert c.file_path == c.check_file == c.guard_file == c.use_file == "app/routes.py"
    assert c.check_line == line_of(tmp_path, "routes", "session.get(")
    assert c.guard_line == line_of(tmp_path, "routes", "if item.stock")
    assert c.use_line == line_of(tmp_path, "routes", "item.stock -=")
    assert c.call_chain == ["app/routes.py:act"]
    assert c.bug_class == "db_toctou"
    assert finding.confidence is Confidence.high


@pytest.mark.parametrize(
    ("route", "method", "bug_class", "resource", "check", "guard", "use", "names"),
    [
        (
            "/items/{item_id}/buy",
            "POST",
            "db_toctou",
            "items.stock",
            ("repo", "select(Item)"),
            ("service", "if item.stock"),
            ("repo", "item.stock = value"),
            ["buy", "buy", "get_item", "set_stock"],
        ),
        (
            "/counters/{key}",
            "PUT",
            "async_shared_memory",
            "memory:CACHE",
            ("repo", "CACHE.get("),
            None,
            ("repo", "CACHE[key] ="),
            ["count", "bump", "peek", "store"],
        ),
        (
            "/slots/{name}",
            "PATCH",
            "file_toctou",
            "file:path",
            ("repo", "path.exists()"),
            ("service", "if not repo.is_free"),
            ("repo", "path.write_text"),
            ["slot", "take", "is_free", "claim"],
        ),
    ],
)
def test_window_split_over_router_service_and_repo(
    tmp_path, route, method, bug_class, resource, check, guard, use, names
):
    result = project(tmp_path, repo=REPO, service=SERVICE, routes=ROUTES)
    (finding,) = [f for f in result.findings if f.route == f"{method} {route}"]
    c = CandidateFinding.of(finding)

    def at(place):
        return place and (f"app/{place[0]}.py", line_of(tmp_path, *place))

    assert (c.route, c.http_method, c.bug_class) == (route, method, bug_class)
    assert c.shared_resource == resource
    assert (c.check_file, c.check_line) == at(check)
    assert (c.guard_file and (c.guard_file, c.guard_line)) == at(guard)
    assert (c.use_file, c.use_line) == at(use)
    files = ["routes", "service", "repo", "repo"]
    assert c.call_chain == [f"app/{f}.py:{n}" for f, n in zip(files, names, strict=True)]
    # Still reported in the route file, where a suppression comment belongs.
    assert finding.read_site.file == "app/routes.py"
    assert finding.confidence is Confidence.medium


# -- the six controls, each beside its near miss ------------------------------

CHECKED_BUY = """
item = await session.{read}
if item.stock < qty:
    raise HTTPException(409)
{write}
await session.commit()
"""
PLAIN = "get(Item, item_id)"
CAS = (
    "result = await session.execute(update(Item)"
    ".where(Item.id == item_id, Item.version == item.version)"
    ".values(stock=item.stock - qty, version=item.version + 1))"
)
SIGNUP = """
existing = await session.scalar(select({model}).where({model}.{key} == value))
if existing is not None:
    raise HTTPException(409)
session.add({model}({key}=value))
try:
    await session.commit()
except IntegrityError:
    raise HTTPException(409)
"""


def buy(read: str = PLAIN, write: str = "item.stock -= qty") -> str:
    return CHECKED_BUY.format(read=read, write=write)


def under(lock: str, body: str) -> str:
    return f"async with {lock}:\n" + textwrap.indent(body, "    ")


SAFE = {
    "row lock": (
        "with_for_update",
        buy("scalar(select(Item).where(Item.id == item_id).with_for_update())"),
    ),
    "row lock on get": ("with_for_update", buy("get(Item, item_id, with_for_update=True)")),
    "raw row lock": (
        "raw_for_update",
        'await session.execute(text("SELECT 1 FROM items WHERE id = :i FOR UPDATE"))\n' + buy(),
    ),
    "conditional update": (
        "atomic_expression",
        """
        result = await session.execute(
            update(Item).where(Item.id == item_id, Item.stock >= qty)
            .values(stock=Item.stock - qty)
        )
        if result.rowcount == 0:
            raise HTTPException(409)
        await session.commit()
        """,
    ),
    "conditional update behind an early check": (
        "atomic_expression",
        buy(
            write="await session.execute(update(Item)"
            ".where(Item.id == item_id, Item.stock >= qty).values(stock=Item.stock - qty))"
        ),
    ),
    "raw conditional update": (
        "atomic_expression",
        'await session.execute(text("UPDATE items SET stock = stock - :q'
        ' WHERE id = :i AND stock >= :q"))\nawait session.commit()\n',
    ),
    "lock over check and use": ("lock", under("LOCK", buy())),
    "version with rowcount": (
        "version_check",
        buy(write=f"{CAS}\nif result.rowcount == 0:\n    raise HTTPException(409)"),
    ),
    "unique constraint": ("unique_constraint", SIGNUP.format(model="Member", key="handle")),
    "on conflict": (
        "on_conflict",
        "await session.execute(pg_insert(Member).values(handle=value)"
        ".on_conflict_do_nothing())\nawait session.commit()\n",
    ),
    "serializable": (
        "serializable",
        'await session.connection(execution_options={"isolation_level": "SERIALIZABLE"})\n' + buy(),
    ),
    "set transaction serializable": (
        "serializable",
        'await session.execute(text("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE"))\n' + buy(),
    ),
}

UNSAFE = {
    "row lock taken after the check": buy(
        write="await session.execute(select(Item).where(Item.id == item_id).with_for_update())\n"
        "item.stock -= qty"
    ),
    "row lock on another table": (
        "await session.scalar(select(User).where(User.id == 1).with_for_update())\n" + buy()
    ),
    "atomic update that repeats no condition": buy(
        write="await session.execute(update(Item).where(Item.id == item_id)"
        ".values(stock=Item.stock - qty))"
    ),
    "update from a stale value": buy(
        write="await session.execute(update(Item).where(Item.id == item_id)"
        ".values(stock=item.stock - qty))"
    ),
    "version without rowcount": buy(write=CAS),
    "lock released before commit": (
        under("LOCK", "\n".join(buy().strip().splitlines()[:-1])) + "\nawait session.commit()\n"
    ),
    "lock made per request": "mine = asyncio.Lock()\n" + under("mine", buy()),
    "semaphore that admits ten": under("GATE", buy()),
    "two different locks": (
        "async with LOCK:\n"
        "    item = await session.get(Item, item_id)\n"
        "if item.stock < qty:\n"
        "    raise HTTPException(409)\n"
        "async with OTHER_LOCK:\n"
        "    item.stock -= qty\n"
        "    await session.commit()\n"
    ),
    "integrity error with no constraint": SIGNUP.format(model="User", key="email"),
    "repeatable read on a rule across rows": (
        'await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})\n'
        + SIGNUP.format(model="User", key="email").split("try:")[0]
        + "await session.commit()\n"
    ),
}
ARGS = "session, item_id: int, qty: int, value: str"


@pytest.mark.parametrize("name", SAFE)
def test_safe_control_is_suppressed_and_counted(tmp_path, name):
    guard, body = SAFE[name]
    result = handler(tmp_path, body, args=ARGS)
    assert not result.findings, [f.explanation for f in result.findings]
    assert result.guarded, "a suppressed control has to leave a record"
    assert {f.guard_found for f in result.guarded} == {guard}
    assert result.guarded_by == {guard: [f.id for f in result.guarded]}
    assert all(f.suppressed and f.suppression_reason for f in result.guarded)


@pytest.mark.parametrize("name", UNSAFE)
def test_near_miss_is_still_reported(tmp_path, name):
    result = handler(tmp_path, UNSAFE[name], args=ARGS)
    assert result.findings, [(f.guard_found, f.explanation) for f in result.guarded]


def test_guard_in_the_repository_covers_the_whole_chain(tmp_path):
    locked = REPO.replace("Item.id == item_id)", "Item.id == item_id).with_for_update()")
    result = project(tmp_path, repo=locked, service=SERVICE, routes=ROUTES)
    assert "POST /items/{item_id}/buy" not in {f.route for f in result.findings}
    (record,) = [f for f in result.guarded if f.pattern == "oversell"]
    assert record.guard_found == "with_for_update"
    assert record.call_chain[-2:] == ["app/repo.py:get_item", "app/repo.py:set_stock"]


def test_lock_in_the_service_covers_helpers_it_calls(tmp_path):
    head, _, tail = SERVICE.partition("    item = await repo.get_item")
    span, _, rest = ("    item = await repo.get_item" + tail).partition("\nasync def bump")
    service = (
        head.replace("from app import repo", "from app import repo\nLOCK = asyncio.Lock()")
        + "    async with LOCK:\n"
        + textwrap.indent(span, "    ")
        + "\nasync def bump"
        + rest
    )
    result = project(tmp_path, repo=REPO, service=service, routes=ROUTES)
    assert "POST /items/{item_id}/buy" not in {f.route for f in result.findings}
    assert "lock" in result.guarded_by


def test_a_guard_clears_only_the_window_it_covers(tmp_path):
    result = handler(
        tmp_path,
        SAFE["row lock"][1].replace("await session.commit()", "")
        + SIGNUP.format(model="User", key="email"),
        args=ARGS,
    )
    assert [f.pattern for f in result.findings] == ["duplicate_insert"]
    assert [f.pattern for f in result.guarded] == ["oversell"]


def test_one_serializable_handler_does_not_clear_its_neighbour(tmp_path):
    neighbour = '\n@router.post("/y")\nasync def other(session, item_id: int, qty: int):\n'
    routes = HEAD + '\n@router.post("/x")\nasync def act(session, item_id: int, qty: int):\n'
    routes += textwrap.indent(SAFE["serializable"][1], "    ")
    routes += neighbour + textwrap.indent(buy(), "    ")
    result = project(tmp_path, routes=routes)
    assert [f.route for f in result.findings] == ["POST /y"]
    (record,) = result.guarded
    assert (record.route, record.guard_partial) == (
        "POST /x",
        "serializable isolation, no retry wrapper",
    )


def test_unique_index_that_only_a_migration_declares(tmp_path):
    result = project(
        tmp_path,
        migration="from alembic import op\n\ndef upgrade():\n"
        '    op.create_unique_constraint("uq_email", "users", ["email"])\n',
        routes=HEAD
        + '\n@router.post("/x")\nasync def act(session, value: str):\n'
        + textwrap.indent(SIGNUP.format(model="User", key="email"), "    "),
    )
    assert not result.findings
    assert list(result.guarded_by) == ["unique_constraint"]


# -- memory and files ---------------------------------------------------------


@pytest.mark.parametrize(
    ("body", "resource"),
    [
        ("global COUNT\nseen = COUNT\nawait asyncio.sleep(0)\nCOUNT = seen + 1\n", "memory:COUNT"),
        (
            "if len(CACHE) >= 5:\n    raise HTTPException(409)\n"
            "await asyncio.sleep(0)\nCACHE[value] = 1\n",
            "memory:CACHE",
        ),
        (
            "seen = CACHE[value]\ntotal = seen + qty\nawait asyncio.sleep(0)\nCACHE[value] = total\n",
            "memory:CACHE",
        ),
        (
            "if (DIR / value).exists():\n    raise HTTPException(409)\n"
            "await asyncio.sleep(0)\n(DIR / value).write_text('x')\n",
            "file:DIR / value",
        ),
        (
            "path = DIR / value\nif path.exists():\n    raise HTTPException(409)\n"
            "await run_in_threadpool(path.write_text, 'x')\n",
            "file:path",
        ),
    ],
)
def test_shared_state_spellings(tmp_path, body, resource):
    (finding,) = handler(tmp_path, body, args=ARGS).findings
    assert finding.columns == [resource]


def test_awaiting_a_helper_that_never_yields_is_not_a_window(tmp_path):
    service = SERVICE.replace("    await asyncio.sleep(0)\n", "")
    result = project(tmp_path, repo=REPO, service=service, routes=ROUTES)
    assert "async_shared_memory" not in {f.pattern for f in result.findings}
    assert "no_await" in result.guarded_by


def test_state_held_by_a_module_level_service_object(tmp_path):
    routes = """
    import asyncio
    from fastapi import APIRouter
    router = APIRouter()

    class Counter:
        def __init__(self):
            self.hits = {}
        async def bump(self, key):
            seen = self.hits.get(key, 0)
            await asyncio.sleep(0)
            self.hits[key] = seen + 1

    counter = Counter()

    @router.post("/shared")
    async def shared(key: str):
        await counter.bump(key)

    @router.post("/private")
    async def private(key: str):
        mine = Counter()
        await mine.bump(key)
    """
    result = project(tmp_path, routes=routes)
    assert [(f.route, f.columns) for f in result.findings] == [
        ("POST /shared", ["memory:counter.hits"])
    ]


# -- races that look handled, each beside the version that is -----------------

LOCKS = """
import asyncio
from collections import defaultdict
from contextlib import asynccontextmanager
_locks = defaultdict(asyncio.Lock)

@asynccontextmanager
async def only_one(key):
    async with _locks[key]:
        yield

@asynccontextmanager
async def nobody(key):
    mine = asyncio.Lock()
    async with mine:
        yield
"""
SELL = "item.stock -= qty\nawait session.commit()\n"
CHECK = "if item.stock < qty:\n    raise HTTPException(409)\n"
ROW = "select(Item).where(Item.id == item_id)"
UPDATE = "await session.execute(update(Item).where(Item.id == item_id).values(stock=left - qty))\n"
LOCKED = f"await session.execute({ROW}.with_for_update())\n"
KEYED = "async with {lock}:\n" + textwrap.indent(
    f"item = await session.get_one(Item, item_id)\n{CHECK}{SELL}", "    "
)
CREATE = """
path = DIR / value
{check}
def create():
    with path.open("{mode}") as handle:
        handle.write("x")
await asyncio.to_thread(create)
"""

# name -> (racy version, safe version, the guard that makes it safe)
PAIRS = {
    "get_one is a read": (
        f"item = await session.get_one(Item, item_id)\n{CHECK}{SELL}",
        f"item = await session.get_one(Item, item_id, with_for_update=True)\n{CHECK}{SELL}",
        "with_for_update",
    ),
    "a read compared without being named": (
        "if (await session.scalar(select(Item.stock).where(Item.id == item_id))) < qty:\n"
        "    raise HTTPException(409)\n"
        "await session.execute(update(Item).where(Item.id == item_id)"
        ".values(stock=Item.stock - qty))\nawait session.commit()\n",
        "if (await session.scalar(select(Item.stock).where(Item.id == item_id))) < qty:\n"
        "    raise HTTPException(409)\n"
        "await session.execute(update(Item).where(Item.id == item_id, Item.stock >= qty)"
        ".values(stock=Item.stock - qty))\nawait session.commit()\n",
        "atomic_expression",
    ),
    "a lock taken after the read": (
        f"left = await session.scalar(select(Item.stock).where(Item.id == item_id))\n{LOCKED}"
        f"if left < qty:\n    raise HTTPException(409)\n{UPDATE}await session.commit()\n",
        f"{LOCKED}left = await session.scalar(select(Item.stock).where(Item.id == item_id))\n"
        f"if left < qty:\n    raise HTTPException(409)\n{UPDATE}await session.commit()\n",
        "with_for_update",
    ),
    "a locked row read again in place": (
        f"item = await session.get(Item, item_id)\n{LOCKED}{CHECK}{SELL}",
        f"item = await session.get(Item, item_id)\n"
        f"await session.refresh(item, with_for_update=True)\n{CHECK}{SELL}",
        "with_for_update",
    ),
    "a commit that lets go of the lock": (
        f"item = (await session.execute({ROW}.with_for_update())).scalar_one()\n"
        f"await session.commit()\n{CHECK}{SELL}",
        f"item = (await session.execute({ROW}.with_for_update())).scalar_one()\n"
        f"if value == 'skip':\n    await session.commit()\n    return None\n{CHECK}{SELL}",
        "with_for_update",
    ),
    "a lock on another key": (
        KEYED.format(lock='only_one(f"buyer:{value}")'),
        KEYED.format(lock='only_one(f"item:{item_id}")'),
        "lock",
    ),
    "a lock helper that makes its own lock": (
        KEYED.format(lock="nobody(item_id)"),
        KEYED.format(lock="only_one('all items')"),
        "lock",
    ),
    "rows loaded in a comprehension": (
        "rows = {i: await session.get(Item, i) for i in sorted({item_id, qty})}\n"
        f"item, other = rows[item_id], rows[qty]\n{CHECK}{SELL}",
        "rows = {i: await session.get(Item, i, with_for_update=True) for i in sorted({item_id, qty})}\n"
        f"item, other = rows[item_id], rows[qty]\n{CHECK}{SELL}",
        "with_for_update",
    ),
    "a column tested through a property": (
        "item = await session.get(Item, item_id)\nif not item.sellable:\n"
        "    raise HTTPException(409)\nitem.status = 'sold'\nawait session.commit()\n",
        "item = await session.get(Item, item_id, with_for_update=True)\nif not item.sellable:\n"
        "    raise HTTPException(409)\nitem.status = 'sold'\nawait session.commit()\n",
        "with_for_update",
    ),
    "a file written by a nested function": (
        CREATE.format(check="if path.exists():\n    raise HTTPException(409)", mode="w"),
        CREATE.format(check="", mode="x"),
        "exclusive_create",
    ),
    "a claim made after the work": (
        "if value in CACHE:\n    return\nawait session.commit()\nCACHE[value] = 1\n",
        "if value in CACHE:\n    return\nCACHE[value] = 1\ntry:\n    await session.commit()\n"
        "except Exception:\n    CACHE.pop(value)\n    raise\n",
        "no_await",
    ),
    "a counter with an await in the middle": (
        "seen = CACHE.get(value, 0)\nawait asyncio.sleep(0)\nCACHE[value] = seen + 1\n",
        "await asyncio.sleep(0)\nCACHE[value] = CACHE.get(value, 0) + 1\n",
        "no_await",
    ),
}


@pytest.mark.parametrize("name", PAIRS)
@pytest.mark.parametrize("safe", [False, True], ids=["racy", "safe"])
def test_looks_handled(tmp_path, name, safe):
    racy, fixed, guard = PAIRS[name]
    route = f'\n@router.post("/x")\nasync def act({ARGS}):\n'
    body = textwrap.indent(textwrap.dedent(fixed if safe else racy), "    ")
    head = HEAD + "from app.locks import nobody, only_one\n"
    result = project(tmp_path, locks=LOCKS, routes=head + route + body)
    if safe:
        assert not result.findings, [f.explanation for f in result.findings]
        assert guard in result.guarded_by
    else:
        assert any(f.confidence is not Confidence.low for f in result.findings)


def test_an_fstring_in_a_message_is_not_a_query(tmp_path):
    body = 'item = await session.get(Item, item_id)\nprint(f"want {qty}")\n' + CHECK + SELL
    (finding,) = handler(tmp_path, body).findings
    assert finding.confidence is Confidence.high


def test_an_fstring_that_is_a_query_still_is(tmp_path):
    body = (
        "item = await session.get(Item, item_id)\n"
        + CHECK
        + 'await run_query(f"UPDATE {value} SET stock = stock - 1")\n'
    )
    assert {f.confidence for f in handler(tmp_path, body, args=ARGS).findings} == {Confidence.low}


def test_a_database_call_inside_a_nested_function_is_followed(tmp_path):
    body = (
        "async def work():\n"
        + textwrap.indent("item = await session.get(Item, item_id)\n" + CHECK + SELL, "    ")
        + "await work()\n"
    )
    assert "oversell" in {f.pattern for f in handler(tmp_path, body).findings}
