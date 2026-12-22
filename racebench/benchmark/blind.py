"""A copy of the app with nothing in it that gives the answers away.

The real app names its files ``vulnerable.py`` and ``safe.py`` and calls
``widen()`` inside every race. A model shown that would score by reading names,
or by noticing that one file is right and the other wrong. Here both files hold
seven races and three safe endpoints, and an endpoint's name and route follow
from its file. The handlers' code is unchanged, and the cases say where it went.
"""

from __future__ import annotations

import ast
import json
import re
import shutil
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
RENAMES = [
    ("vulnerable", "store"),
    ("racebench", "shop"),
    ("RACEBENCH", "SHOP"),
    ("Safe", "Partner"),
    ("safe", "partner"),
]
# Where the app has a right and a wrong version of an endpoint, they are on
# different sides, and which side is right varies.
LAYOUT = {
    "store": ["S01", "V02", "V03", "V04", "V06", "V08", "S04", "V10", "S06", "V14"],
    "partner": ["V01", "S02", "V05", "S03", "V07", "V09", "V11", "S05", "V12", "V13"],
}
PREFIX = {"store": "", "partner": "partner_"}
WIDEN = "    await widen()\n"
GIVEAWAY = re.compile(r"\brace|vulnerab|safe|widen|toctou|concurren", re.IGNORECASE)


def rename(text: str) -> str:
    for old, new in RENAMES:
        text = text.replace(old, new)
    return text


def _source(lines: list[str], node: ast.stmt) -> str:
    first = min([node.lineno, *(d.lineno for d in getattr(node, "decorator_list", []))])
    return "".join(lines[first - 1 : node.end_lineno])


def _imports(trees: list[ast.Module], body: str) -> str:
    """The import lines ``body`` needs, from those either original file has."""
    used = {n.id for n in ast.walk(ast.parse(body)) if isinstance(n, ast.Name)}
    plain, origins = set(), {}
    for node in (n for tree in trees for n in tree.body):
        if isinstance(node, ast.Import):
            plain |= {a.name for a in node.names if a.name in used}
        elif isinstance(node, ast.ImportFrom) and node.module != "app.routers.vulnerable":
            origins.setdefault(node.module, set()).update(
                a.name for a in node.names if rename(a.name) in used
            )
    lines = [f"import {name}" for name in sorted(plain)] + [""]
    lines += [f"from {m} import {', '.join(sorted(n))}" for m, n in sorted(origins.items()) if n]
    return rename("\n".join(lines) + "\n")


def _mix(routers: Path, cases: dict[str, dict]) -> None:
    """Write the two mixed files and update the cases to match them."""
    sources = {name: (routers / f"{name}.py").read_text() for name in ("vulnerable", "safe")}
    trees = {name: ast.parse(source) for name, source in sources.items()}
    lines = {name: source.splitlines(keepends=True) for name, source in sources.items()}
    models = {
        name: [n for n in tree.body if isinstance(n, ast.ClassDef)] for name, tree in trees.items()
    }
    shared = {n.name for n in models["vulnerable"]}
    for name in sources:
        (routers / f"{name}.py").unlink()

    for (side, ids), origin in zip(LAYOUT.items(), sources, strict=True):
        head = f'router = APIRouter(prefix="/v1{"/partner" if side == "partner" else ""}")\n'
        head += "CACHE: dict[str, int] = {}\n"
        if "S06" in ids:
            head += "_counter_lock = asyncio.Lock()\n"
        blocks = [head, *(_source(lines[origin], n) for n in models[origin])]
        handlers = []
        for id_ in ids:
            case = cases[id_]
            stem = Path(case["file_path"]).stem
            node = next(
                n for n in trees[stem].body if getattr(n, "name", "") == case["function_name"]
            )
            code = _source(lines[stem], node)
            name = PREFIX[side] + case["function_name"].removeprefix("safe_")
            code = code.replace(f"def {case['function_name']}(", f"def {name}(").replace(WIDEN, "")
            blocks.append(code)
            handlers.append((case, name))
        body = rename("\n\n".join(blocks))
        text = _imports(list(trees.values()), body)
        if side == "partner":
            used = {n.id for n in ast.walk(ast.parse(body)) if isinstance(n, ast.Name)}
            text += f"from app.routers.store import {', '.join(sorted(shared & used))}\n"
        text += "\n" + body
        (routers / f"{side}.py").write_text(text)

        at = {n.name: n for n in ast.parse(text).body if isinstance(n, ast.AsyncFunctionDef)}
        for case, name in handlers:
            stem = Path(case["file_path"]).stem
            old = next(
                n for n in trees[stem].body if getattr(n, "name", "") == case["function_name"]
            )
            for key in ("check_line", "use_line"):
                if case[key] is not None:
                    above = lines[stem][old.lineno - 1 : case[key] - 1]
                    case[key] += at[name].lineno - old.lineno - above.count(WIDEN)
            case["function_name"] = name
            case["file_path"] = f"app/routers/{side}.py"
            tail = case["route"].removeprefix("/v1").removeprefix("/safe")
            case["route"] = f"/v1{'/partner' if side == 'partner' else ''}{tail}"
            if case["invariant"].get("key"):
                case["invariant"]["key"] = PREFIX[side] + "cache_counter"


def build_hard(dest: Path, database_url: str) -> list[dict]:
    """The multi-file suite. Its names give nothing away, so it is copied as it is."""
    cases = json.loads((ROOT / "hard/ground_truth.json").read_text())
    shutil.copytree(ROOT / "hard/app", dest / "app", ignore=shutil.ignore_patterns("__pycache__"))
    for path in (dest / "app").rglob("*.py"):
        source = path.read_text().replace("racebench", "shop")
        if found := GIVEAWAY.search(source):
            raise RuntimeError(f"{path.relative_to(dest)} says {found[0]!r}")
        path.write_text(source)
    config = {
        "version": 1,
        "app": {
            "module": "app.main:app",
            "health_path": "/health",
            "reset": "POST /admin/reset",
            "database_url_env": "SHOP_DATABASE_URL",
            "env": {"SHOP_DATABASE_URL": database_url},
        },
        "defaults": {"concurrency": 15, "sync": "barrier"},
        "targets": [
            {
                "id": case["function_name"],
                "route": f"{case['method']} {case['route']}",
                "payload": case["request_payload"],
                "perf_payload": case["perf_payload"],
                "invariant": {
                    "kind": "conservation",
                    "table": "",
                    "predicate": f"{case['shared_resource']} stays consistent",
                    "check_sql": f"SELECT q.observed FROM ({case['invariant']['query']}) q "
                    "WHERE NOT q.held",
                },
            }
            for case in cases
        ],
    }
    (dest / "raceguard.yaml").write_text(yaml.safe_dump(config, sort_keys=False, width=1000))
    return cases


def build(dest: Path, database_url: str) -> list[dict]:
    """Write ``dest/app`` and ``dest/raceguard.yaml``; return the cases as seen there.

    Files the app claims go in a folder of their own, so two runs do not meet."""

    def localize(text: str) -> str:
        return rename(text).replace("/tmp/shop_slots", f"{dest.resolve()}-slots")

    originals = json.loads((ROOT / "benchmark/ground_truth.json").read_text())
    cases = {c["id"]: json.loads(json.dumps(c)) for c in originals}
    config = yaml.safe_load((ROOT / "raceguard.yaml").read_text())
    shutil.copytree(ROOT / "app", dest / "app", ignore=shutil.ignore_patterns("__pycache__"))
    _mix(dest / "app/routers", cases)
    for path in (dest / "app").rglob("*.py"):
        source = path.read_text().replace(', "widen_ms": vulnerable.WIDEN_SECONDS * 1000', "")
        source = localize(source)
        if found := GIVEAWAY.search(source):
            raise RuntimeError(f"{path.relative_to(dest)} still says {found[0]!r}")
        path.write_text(source)

    by_route = {f"{c['method']} {c['route']}": cases[c["id"]] for c in originals}
    for target in config["targets"]:
        case = by_route[target["route"]]
        target["id"] = case["function_name"]
        target["route"] = f"{case['method']} {case['route']}"
        if "success_counter" in target:
            target["success_counter"]["key"] = case["invariant"]["key"]
    config["app"]["env"] = {"RACEBENCH_DATABASE_URL": "DATABASE_URL_HERE"}
    text = localize(yaml.safe_dump(config, sort_keys=False, width=1000))
    (dest / "raceguard.yaml").write_text(text.replace("DATABASE_URL_HERE", database_url))
    return [
        {key: json.loads(localize(json.dumps(value))) for key, value in case.items()}
        for case in cases.values()
    ]
