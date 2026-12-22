"""What the scanner can reach beyond a plain function call, and what it does
with a window once it has found one somewhere else."""

from __future__ import annotations

from pathlib import Path

import pytest

from raceguard.contracts import Confidence
from raceguard.patch import propose
from raceguard.scanner import ScanOptions, scan

FILES = {
    "api/__init__.py": "",
    "api/models.py": """
class Account:
    __tablename__ = "accounts"
class Item:
    __tablename__ = "items"
""",
    # The engine and the retry decorator live here, as they do in real apps.
    "api/db.py": """
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError
engine = create_engine("postgresql://x", isolation_level="SERIALIZABLE")

def get_db(): ...

def retry_on_conflict(fn):
    def wrapper(*args, **kwargs):
        for attempt in range(3):
            try:
                return fn(*args, **kwargs)
            except OperationalError:
                continue
    return wrapper
""",
    "api/plain_db.py": "def get_db(): ...\n",
    "api/repos.py": """
from abc import ABC, abstractmethod
from typing import Protocol
from .models import Account

class BaseRepo:
    def __init__(self, db):
        self.db = db
    def load(self, account_id):
        return self.db.get(Account, account_id)

class AccountRepo(BaseRepo):
    pass

class Wallets(Protocol):
    def withdraw(self, account_id: int, amount: int) -> None: ...

class Ledger(ABC):
    @abstractmethod
    def debit(self, account_id, amount): ...

class PgLedger(Ledger):
    def __init__(self, db):
        self.db = db
    def debit(self, account_id, amount):
        acct = self.db.get(Account, account_id)
        if acct.balance < amount:
            raise ValueError
        acct.balance -= amount

class AuditedLedger(PgLedger):
    pass
""",
    "api/services.py": """
from dataclasses import dataclass
from .repos import AccountRepo, Ledger, PgLedger

@dataclass
class WalletService:
    repo: AccountRepo
    def withdraw(self, account_id, amount):
        acct = self.repo.load(account_id)
        if acct.balance < amount:
            raise ValueError
        acct.balance -= amount

def make_service(db) -> WalletService:
    return WalletService(AccountRepo(db))

def get_ledger() -> Ledger:
    return PgLedger(None)

def debit(db, account_id, amount):
    from .models import Account
    acct = db.get(Account, account_id)
    if acct.balance < amount:
        raise ValueError("insufficient")
    acct.balance -= amount
    db.commit()
""",
    "api/routes.py": """
from typing import Annotated
from fastapi import APIRouter, Depends
from .plain_db import get_db
from .repos import Ledger
from .services import make_service, get_ledger, debit

router = APIRouter()
LedgerDep = Annotated[Ledger, Depends(get_ledger)]

@router.post("/inherited")
def inherited(account_id: int, amount: int, db=Depends(get_db)):
    svc = make_service(db)
    svc.withdraw(account_id, amount)

@router.post("/interface")
def interface(account_id: int, amount: int, ledger: LedgerDep):
    ledger.debit(account_id, amount)

@router.post("/whole-window-elsewhere")
def elsewhere(account_id: int, amount: int, db=Depends(get_db)):
    debit(db, account_id, amount)
""",
    "api/serial_routes.py": """
from fastapi import APIRouter, Depends, HTTPException
from .db import get_db, retry_on_conflict
from .models import Item

router = APIRouter()

@router.post("/serializable")
def bare(item_id: int, qty: int, db=Depends(get_db)):
    item = db.get(Item, item_id)
    if item.stock < qty:
        raise HTTPException(409)
    item.stock -= qty

@router.post("/serializable-retried")
@retry_on_conflict
def retried(item_id: int, qty: int, db=Depends(get_db)):
    item = db.get(Item, item_id)
    if item.stock < qty:
        raise HTTPException(409)
    item.stock -= qty
""",
}


@pytest.fixture()
def tree(tmp_path: Path) -> Path:
    for name, text in FILES.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return tmp_path


def _routes(root: Path, paths=None) -> dict[str, list]:
    result = scan(paths or [str(root)], ScanOptions(min_confidence=Confidence.low, root=root))
    assert not result.errors, result.errors
    out: dict[str, list] = {}
    for finding in result.findings:
        out.setdefault(finding.route.split("/", 1)[1], []).append(finding)
    return out


def test_inherited_method_and_typed_factory_are_followed(tree):
    """make_service() -> WalletService; .repo is a dataclass field; load() is
    defined on the repository's base class."""
    (finding,) = _routes(tree)["inherited"]
    assert finding.pattern == "oversell" and finding.tables == ["accounts"]
    assert "api/repos.py" in finding.related_files


def test_call_on_an_abstract_base_reaches_its_implementation(tree):
    """`ledger: Ledger` through an Annotated alias; debit() is abstract there."""
    (finding,) = _routes(tree)["interface"]
    assert finding.pattern == "oversell"
    assert "PgLedger.debit()" in finding.explanation


def test_engine_in_another_module_reaches_only_handlers_that_use_it(tree):
    found = _routes(tree)
    # Suppressed with or without a retry; without one, the record says so.
    assert "serializable" not in found and "serializable-retried" not in found
    guarded = scan([str(tree)], ScanOptions(min_confidence=Confidence.low, root=tree)).guarded
    notes = {f.route: (f.guard_found, f.guard_partial) for f in guarded}
    assert notes["POST /serializable"] == (
        "serializable",
        "serializable isolation, no retry wrapper",
    )
    assert notes["POST /serializable-retried"] == ("serializable+retry_wrapper", None)
    # Handlers on the other get_db never see that engine.
    assert found["whole-window-elsewhere"][0].guard_partial is None


def test_module_outside_the_scanned_directory_is_followed(tmp_path):
    """Scanning services/api of a monorepo still enters libs/ beside it."""
    (tmp_path / ".git").mkdir()
    lib = tmp_path / "common" / "stock.py"
    lib.parent.mkdir()
    (lib.parent / "__init__.py").write_text("")
    lib.write_text(
        "def reserve(db, item_id, qty):\n"
        "    item = db.get(Item, item_id)\n"
        "    if item.stock < qty:\n"
        "        raise ValueError\n"
        "    item.stock -= qty\n"
    )
    api = tmp_path / "services" / "api"
    api.mkdir(parents=True)
    (api / "main.py").write_text(
        "from fastapi import FastAPI\n"
        "from common.stock import reserve\n"
        "app = FastAPI()\n\n"
        '@app.post("/orders")\n'
        "def create(item_id: int, qty: int, db=None):\n"
        "    reserve(db, item_id, qty)\n"
    )
    (finding,) = _routes(api)["orders"]
    assert finding.pattern == "oversell"
    assert finding.related_files and finding.related_files[0].endswith("common/stock.py")


def test_fix_patches_the_function_that_holds_the_window(tree):
    (finding,) = _routes(tree)["whole-window-elsewhere"]
    assert finding.read_site.file == "api/routes.py"  # shown at the call
    assert finding.origin is not None and finding.origin.function == "debit"

    patch = propose(finding, root=tree)
    assert "+++ b/api/services.py" in patch.diff, patch.notes
    assert "Account.balance >= amount" in patch.diff
    assert any("inside debit() in api/services.py" in note for note in patch.notes)


def test_window_split_across_functions_says_why_there_is_no_diff(tree):
    (finding,) = _routes(tree)["inherited"]
    assert finding.origin is None
    patch = propose(finding, root=tree)
    assert not patch.diff
    assert any("split across functions" in note for note in patch.notes)


def test_adopt_pins_a_ref_that_exists(monkeypatch):
    from raceguard import cli

    monkeypatch.setattr(cli, "_remote_refs", lambda: {"refs/heads/main": "f" * 40})
    assert cli._pinned_refs() == ("main", "f" * 40, False)
    released = {"refs/tags/v1": "a", f"refs/tags/v{cli.TOOL_VERSION}": "b"}
    monkeypatch.setattr(cli, "_remote_refs", lambda: released)
    assert cli._pinned_refs() == ("v1", f"v{cli.TOOL_VERSION}", True)
    monkeypatch.setattr(cli, "_remote_refs", dict)  # offline
    assert cli._pinned_refs() == ("main", "main", False)
