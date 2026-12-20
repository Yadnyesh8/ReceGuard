"""Layered apps: the window lives in a service, a class or a Depends loader.

This is how real FastAPI code is written, and a scanner that only looks at the
route body reports almost none of it.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from raceguard.contracts import Confidence
from raceguard.scanner import ScanOptions, scan

MODELS = """
class Item:
    __tablename__ = "items"
class Account:
    __tablename__ = "accounts"
class User:
    __tablename__ = "users"
"""

SERVICES = """
from sqlalchemy import select
from ..models import Item, Account

def reserve(db, item_id, qty):
    item = db.get(Item, item_id)
    if item.stock < qty:
        raise ValueError("out")
    item.stock -= qty
    db.commit()

def reserve_locked(db, item_id, qty):
    item = db.execute(select(Item).where(Item.id == item_id).with_for_update()).scalar_one()
    if item.stock < qty:
        raise ValueError("out")
    item.stock -= qty

def load_item(db, item_id):
    return db.execute(select(Item).where(Item.id == item_id)).scalar_one()

def reserve_via_loader(db, item_id, qty):
    item = load_item(db, item_id)
    if item.stock < qty:
        raise ValueError("out")
    item.stock -= qty

class AccountRepo:
    def __init__(self, db):
        self.db = db
    def find(self, account_id):
        return self.db.get(Account, account_id)

class WalletService:
    def __init__(self, db):
        self.db = db
        self.repo = AccountRepo(db)
    def withdraw(self, account_id, amount):
        acct = self.repo.find(account_id)
        if acct.balance < amount:
            raise ValueError("insufficient")
        acct.balance -= amount
"""

DEPS = """
from fastapi import Depends
from .models import Item, User
def get_db(): ...
def get_item(item_id: int, db=Depends(get_db)) -> Item:
    return db.get(Item, item_id)
def current_user(db=Depends(get_db)) -> User:
    return db.get(User, 1)
"""

ROUTES = """
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from ..models import Item, Account
from ..services import inventory
from ..services.inventory import reserve, reserve_locked, reserve_via_loader, WalletService
from ..deps import get_db, get_item, current_user

router = APIRouter()

@router.post("/imported-function")
def a(item_id: int, qty: int, db=Depends(get_db)):
    reserve(db, item_id, qty)

@router.post("/module-attribute")
def b(item_id: int, qty: int, db=Depends(get_db)):
    inventory.reserve(db, item_id, qty)

@router.post("/two-hops")
def c(item_id: int, qty: int, db=Depends(get_db)):
    reserve_via_loader(db, item_id, qty)

@router.post("/service-class")
def d(account_id: int, amount: int, db=Depends(get_db)):
    WalletService(db).withdraw(account_id, amount)

@router.post("/service-instance")
def e(account_id: int, amount: int, db=Depends(get_db)):
    svc = WalletService(db)
    svc.withdraw(account_id, amount)

@router.post("/service-param")
def f(account_id: int, amount: int, svc: WalletService = Depends()):
    svc.withdraw(account_id, amount)

@router.post("/depends-row")
def g(qty: int, item: Item = Depends(get_item), db=Depends(get_db)):
    if item.stock < qty:
        raise HTTPException(409)
    item.stock -= qty
    db.commit()

@router.post("/locked-helper")
def safe(item_id: int, qty: int, db=Depends(get_db)):
    reserve_locked(db, item_id, qty)

@router.post("/in-body")
def h(item_id: int, qty: int, user=Depends(current_user), db=Depends(get_db)):
    item = db.get(Item, item_id)
    if item.stock < qty:
        raise HTTPException(409)
    item.stock -= qty
    db.commit()

@router.post("/lock-on-other-table")
def i(item_id: int, account_id: int, qty: int, db=Depends(get_db)):
    acct = db.execute(select(Account).where(Account.id == account_id).with_for_update()).scalar_one()
    item = db.get(Item, item_id)
    if item.stock < qty:
        raise HTTPException(409)
    item.stock -= qty
    acct.balance -= 1
    db.commit()
"""


@pytest.fixture()
def app(tmp_path: Path) -> Path:
    files = {
        "app/__init__.py": "",
        "app/models.py": MODELS,
        "app/deps.py": DEPS,
        "app/services/__init__.py": "",
        "app/services/inventory.py": SERVICES,
        "app/routes/__init__.py": "",
        "app/routes/orders.py": ROUTES,
    }
    for name, text in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return tmp_path


def _by_route(root: Path, **options) -> dict[str, list]:
    result = scan([str(root)], ScanOptions(min_confidence=Confidence.low, root=root, **options))
    assert not result.errors, result.errors
    out: dict[str, list] = {}
    for finding in result.findings:
        out.setdefault(finding.route.split("/", 1)[1], []).append(finding)
    return out


@pytest.mark.parametrize(
    "route",
    [
        "imported-function",
        "module-attribute",
        "two-hops",
        "service-class",
        "service-instance",
        "service-param",
        "depends-row",
    ],
)
def test_window_behind_a_call_is_found_at_medium(app, route):
    findings = _by_route(app)[route]
    assert [f.pattern for f in findings] == ["oversell"]
    finding = findings[0]
    assert finding.confidence is Confidence.medium
    assert "call boundary" in finding.explanation
    # Reported where the handler calls out, so suppression and SARIF stay in
    # the route file even though the SQL is somewhere else.
    assert finding.read_site.file == "app/routes/orders.py"


def test_guard_inside_the_helper_clears_it(app):
    assert "locked-helper" not in _by_route(app)


def test_unrelated_depends_does_not_demote_an_in_body_window(app):
    (finding,) = _by_route(app)["in-body"]
    assert finding.confidence is Confidence.high


def test_lock_on_another_table_is_not_a_guard(app):
    (finding,) = _by_route(app)["lock-on-other-table"]
    assert finding.pattern == "oversell" and finding.tables == ["items"]
    assert finding.confidence is Confidence.medium
    assert finding.guard_partial == "a guard on a different table"


def test_scanning_only_the_service_file_reports_the_route_that_reaches_it(app):
    """pre-commit passes staged files. A service file has no route of its own."""
    result = scan(
        [str(app / "app/services/inventory.py")],
        ScanOptions(min_confidence=Confidence.low, root=app),
    )
    assert result.files_scanned == 1
    assert {f.route for f in result.findings} >= {"POST /imported-function", "POST /service-class"}
    assert all("app/services/inventory.py" in f.related_files for f in result.findings)
    # ...and nothing that never enters that file.
    assert "POST /in-body" not in {f.route for f in result.findings}


def test_cache_misses_when_the_helper_module_changes(app, tmp_path_factory):
    cache = tmp_path_factory.mktemp("cache")
    assert "imported-function" in _by_route(app, cache_dir=cache)
    service = app / "app/services/inventory.py"
    service.write_text(
        service.read_text().replace(
            "item = db.get(Item, item_id)",
            "item = db.get(Item, item_id, with_for_update=True)",
        )
    )
    assert "imported-function" not in _by_route(app, cache_dir=cache)


def test_adopt_then_fix_without_a_config(tmp_path, monkeypatch):
    """The whole first five minutes: no raceguard.yaml, no Docker."""
    from typer.testing import CliRunner

    from raceguard import cli

    (tmp_path / ".github").mkdir()
    (tmp_path / "app.py").write_text(
        "from fastapi import FastAPI, HTTPException\n"
        "app = FastAPI()\n\n"
        '@app.post("/orders")\n'
        "async def create_order(item_id: int, qty: int, session):\n"
        "    item = await session.get(Item, item_id)\n"
        "    if item.stock < qty:\n"
        "        raise HTTPException(409)\n"
        "    item.stock -= qty\n"
        "    await session.commit()\n"
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "_remote_refs", lambda: {"refs/tags/v1": "a" * 40})
    runner = CliRunner()

    first = runner.invoke(cli.app, ["adopt"])
    assert first.exit_code == 0, first.output
    workflow = (tmp_path / ".github/workflows/raceguard.yml").read_text()
    assert "baseline: .raceguard/baseline.json" in workflow
    assert "uses: Yadnyesh8/ReceGuard@v1" in workflow
    assert "${{ steps.raceguard.outputs.sarif }}" in workflow
    assert (tmp_path / ".raceguard/baseline.json").is_file()

    # Never overwrites: a second run leaves an edited workflow alone.
    (tmp_path / ".github/workflows/raceguard.yml").write_text("mine")
    assert runner.invoke(cli.app, ["adopt"]).exit_code == 0
    assert (tmp_path / ".github/workflows/raceguard.yml").read_text() == "mine"

    # The baseline makes the gate green on day one.
    gated = runner.invoke(cli.app, ["baseline", "check"])
    assert gated.exit_code == 0, gated.output

    shown = runner.invoke(cli.app, ["scan", "."])
    assert shown.exit_code == 1 and "raceguard fix --finding" in shown.output
    fixed = runner.invoke(cli.app, ["fix"])
    assert fixed.exit_code == 0 and "+++ b/app.py" in fixed.output
    assert "item.stock -= qty" in (tmp_path / "app.py").read_text()  # nothing written
