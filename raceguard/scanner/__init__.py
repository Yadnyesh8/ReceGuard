"""The scanner: five passes per file, bailing out early on files with no routes.

    scan(paths, options) -> ScanResult

Performance budget (section 6.5): a 100 file FastAPI service in under 3 seconds
cold, under 1 second warm with the parse cache. The MCP ``analyze_handler``
tool runs on every file save, so this is a hard requirement rather than a nice
number.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import libcst as cst
import libcst.matchers as m

from .. import __version__ as TOOL_VERSION
from ..contracts import Confidence, Finding, ScanResult
from .dataflow import analyze_handler
from .matchers import GUARD_RETRY_WRAPPER
from .project import ProjectIndex
from .routes import _decorator_name, collect_routes, compose_route
from .rules import RuleContext, all_rules
from .suppress import (
    ConfigSuppression,
    InlineSuppression,
    inline_match,
    parse_inline,
)

DEFAULT_EXCLUDES = (
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".mypy_cache",
    ".pytest_cache",
    ".raceguard",
    "site-packages",
    "build",
    "dist",
)

# Cheap pre-filter: a file with none of these cannot contain a route handler.
_ROUTE_HINT = re.compile(
    r"@\s*\w+\s*\.\s*(get|post|put|patch|delete|head|options|api_route|route)\b"
)
_UNIQUE_DDL = (
    # op.create_unique_constraint("uq", "users", ["email"])
    re.compile(
        r"create_unique_constraint\(\s*[^,]+,\s*[\"'](?P<table>\w+)[\"'],\s*\[(?P<cols>[^\]]*)\]"
    ),
    # op.create_index("ix", "users", ["email"], unique=True)
    re.compile(
        r"create_index\(\s*[^,]+,\s*[\"'](?P<table>\w+)[\"'],\s*\[(?P<cols>[^\]]*)\]"
        r"[^)]*unique\s*=\s*True"
    ),
    re.compile(
        r"create\s+unique\s+index\s+(?:concurrently\s+)?(?:if\s+not\s+exists\s+)?\w*\s*"
        r"on\s+(?P<table>\w+)\s*\((?P<cols>[\w\s,]+)\)(?!\s*where)",
        re.IGNORECASE,
    ),
)
_TABLENAME_RE = re.compile(r"__tablename__\s*=\s*[\"']([^\"']+)[\"']")


@dataclass
class ScanOptions:
    min_confidence: Confidence = Confidence.medium
    include_hygiene: bool = False
    show_suppressed: bool = False
    config_suppressions: list[ConfigSuppression] = field(default_factory=list)
    cache_dir: Path | None = None
    excludes: tuple[str, ...] = DEFAULT_EXCLUDES
    root: Path | None = None
    strict_suppressions: bool = True


# --------------------------------------------------------------------------
# File discovery
# --------------------------------------------------------------------------


def iter_python_files(paths: Sequence[str | Path], excludes: Iterable[str]) -> list[Path]:
    exclude_set = set(excludes)
    out: list[Path] = []
    seen: set[Path] = set()
    for raw in paths:
        path = Path(raw)
        if path.is_file():
            if path.suffix == ".py" and path.resolve() not in seen:
                seen.add(path.resolve())
                out.append(path)
            continue
        if not path.exists():
            continue
        for dirpath, dirnames, filenames in os.walk(path):
            dirnames[:] = [d for d in dirnames if d not in exclude_set and not d.startswith(".")]
            for name in sorted(filenames):
                if not name.endswith(".py"):
                    continue
                candidate = Path(dirpath) / name
                resolved = candidate.resolve()
                if resolved in seen:
                    continue
                seen.add(resolved)
                out.append(candidate)
    return sorted(out)


# --------------------------------------------------------------------------
# Cache
# --------------------------------------------------------------------------


# Bump when a rule changes what it reports, so cached findings are not reused.
RULES_REVISION = 3


class ParseCache:
    """Keyed by file content hash plus tool version. Stores findings, not trees."""

    def __init__(self, directory: Path | None, salt: str = "") -> None:
        self.directory = directory
        self.salt = salt
        if directory is not None:
            directory.mkdir(parents=True, exist_ok=True)

    def _key(self, source: str, path: Path) -> str:
        digest = hashlib.sha1(
            f"{TOOL_VERSION}|{RULES_REVISION}|{self.salt}|{path.as_posix()}|{source}".encode()
        ).hexdigest()
        return digest

    def get(self, source: str, path: Path) -> list[Finding] | None:
        if self.directory is None:
            return None
        entry = self.directory / f"{self._key(source, path)}.json"
        if not entry.is_file():
            return None
        try:
            data = json.loads(entry.read_text())
            # A file's findings also depend on every helper module the
            # analysis followed a call into. Any of them changing is a miss.
            for dep, digest in data["deps"].items():
                if _file_digest(Path(dep)) != digest:
                    return None
            return [Finding.model_validate(item) for item in data["findings"]]
        except Exception:
            return None

    def put(self, source: str, path: Path, findings: list[Finding], deps: Iterable[Path]) -> None:
        if self.directory is None:
            return
        entry = self.directory / f"{self._key(source, path)}.json"
        try:
            entry.write_text(
                json.dumps(
                    {
                        "deps": {d.as_posix(): _file_digest(d) for d in deps},
                        "findings": [f.model_dump(mode="json") for f in findings],
                    }
                ),
                encoding="utf-8",
            )
        except OSError:  # pragma: no cover - cache is best effort
            pass


def _file_digest(path: Path) -> str:
    try:
        return hashlib.sha1(path.read_bytes()).hexdigest()
    except OSError:
        return ""


# --------------------------------------------------------------------------
# Module level facts gathered before the per-handler passes
# --------------------------------------------------------------------------


@dataclass
class ModuleFacts:
    table_of_model: dict[str, str] = field(default_factory=dict)
    unique_keys: dict[str, list[tuple[str, ...]]] = field(default_factory=dict)
    # table -> {column: the table it points at, by foreign key or by name}
    parents: dict[str, dict[str, str]] = field(default_factory=dict)
    # Tables whose mapper checks a version column on every ORM write.
    versioned: set[str] = field(default_factory=set)
    # model -> {property: the columns it reads}
    properties: dict[str, dict[str, set[str]]] = field(default_factory=dict)
    local_functions: set[str] = field(default_factory=set)
    router_prefixes: dict[str, str] = field(default_factory=dict)
    # Functions whose body catches a serialization failure and re-issues. A
    # retry wrapper is almost always a decorator defined beside the handler
    # rather than a try block inside it, so it has to be found module-wide.
    retry_functions: set[str] = field(default_factory=set)


class ModuleFactVisitor(cst.CSTVisitor):
    """Model to table mapping, unique constraints, engine isolation, helpers."""

    def __init__(self) -> None:
        self.facts = ModuleFacts()
        self._class: str | None = None
        self._depth = 0

    def visit_ClassDef(self, node: cst.ClassDef) -> None:
        self._class = node.name.value
        source = cst.Module(body=[node]).code
        match = _TABLENAME_RE.search(source)
        if match:
            self.facts.table_of_model[node.name.value] = match.group(1)
        else:
            self.facts.table_of_model.setdefault(node.name.value, _snake(node.name.value))
        for unique in _unique_constraints(node):
            table = self.facts.table_of_model[node.name.value]
            self.facts.unique_keys.setdefault(table, []).append(unique)
        if match:
            table = match.group(1)
            self.facts.parents[table] = _parents(node)
            if "version_id_col" in source:
                self.facts.versioned.add(table)

    def leave_ClassDef(self, node: cst.ClassDef) -> None:
        self._class = None

    def visit_FunctionDef(self, node: cst.FunctionDef) -> bool:
        if self._depth == 0 and self._class is None:
            self.facts.local_functions.add(node.name.value)
            if _contains_retry(node):
                self.facts.retry_functions.add(node.name.value)
        if self._depth == 0 and self._class is not None:
            if any(_decorator_base(d).endswith("property") for d in node.decorators):
                self.facts.properties.setdefault(self._class, {})[node.name.value] = {
                    attr.attr.value
                    for attr in m.findall(node.body, m.Attribute(value=m.Name("self")))
                    if isinstance(attr, cst.Attribute)
                }
        self._depth += 1
        return True

    def leave_FunctionDef(self, node: cst.FunctionDef) -> None:
        self._depth -= 1


_RETRY_CODES = ("40001", "40P01")
_RETRY_EXCEPTIONS = (
    "SerializationFailure",
    "DeadlockDetected",
    "OperationalError",
    "TransactionRollbackError",
)


def _contains_retry(node: cst.FunctionDef) -> bool:
    """A try that catches a serialization failure and re-issues the work."""
    source = cst.Module(body=[node]).code
    if "except" not in source:
        return False
    catches = any(name in source for name in _RETRY_EXCEPTIONS) or any(
        code in source for code in _RETRY_CODES
    )
    if not catches:
        return False
    reissues = any(token in source for token in ("continue", "retry", "attempt", "for ", "while "))
    backs_off = True  # bounded-ness is a hygiene finding, not a guard question
    return reissues and backs_off


def _snake(name: str) -> str:
    out = re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()
    return out if out.endswith("s") else out + "s"


def _parents(node: cst.ClassDef) -> dict[str, str]:
    """``team_id = Column(ForeignKey("teams.id"))`` -> {"team_id": "teams"}."""
    out: dict[str, str] = {}
    for statement in node.body.body:
        for small in statement.body if isinstance(statement, cst.SimpleStatementLine) else []:
            if isinstance(small, cst.AnnAssign):
                target: cst.BaseExpression = small.target
            elif isinstance(small, cst.Assign):
                target = small.targets[0].target
            else:
                continue
            if not isinstance(target, cst.Name):
                continue
            code = cst.Module(body=[]).code_for_node(small)
            key = re.search(r"ForeignKey\(\s*[\"'](?:\w+\.)?(\w+)\.\w+[\"']", code)
            if key:
                out[target.value] = key.group(1)
            elif target.value.endswith("_id"):
                out[target.value] = _snake(target.value[:-3])
    return out


def _unique_constraints(node: cst.ClassDef) -> list[tuple[str, ...]]:
    """UniqueConstraint(...) and mapped_column(..., unique=True) on a model."""
    found: list[tuple[str, ...]] = []
    source = cst.Module(body=[node])

    class _V(cst.CSTVisitor):
        def visit_Call(self, call: cst.Call) -> None:
            name = call.func.value if isinstance(call.func, cst.Name) else None
            if isinstance(call.func, cst.Attribute):
                name = call.func.attr.value
            if name in {"UniqueConstraint", "Index"}:
                columns: list[str] = []
                unique = name == "UniqueConstraint"
                for arg in call.args:
                    if arg.keyword is not None:
                        if arg.keyword.value == "unique":
                            unique = _is_true(arg.value)
                        continue
                    if isinstance(arg.value, cst.SimpleString):
                        value = arg.value.evaluated_value
                        if isinstance(value, str) and not value.startswith("ix_"):
                            columns.append(value)
                if unique and columns:
                    found.append(tuple(columns))

    source.visit(_V())

    # mapped_column(String, unique=True) attached to a named attribute
    for statement in node.body.body:
        if not isinstance(statement, cst.SimpleStatementLine):
            continue
        for small in statement.body:
            if isinstance(small, cst.AnnAssign) and isinstance(small.target, cst.Name):
                if small.value is not None and _has_unique_true(small.value):
                    found.append((small.target.value,))
            elif isinstance(small, cst.Assign):
                for target in small.targets:
                    if isinstance(target.target, cst.Name) and _has_unique_true(small.value):
                        found.append((target.target.value,))
    return found


def _has_unique_true(node: cst.BaseExpression) -> bool:
    if not isinstance(node, cst.Call):
        return False
    for arg in node.args:
        if arg.keyword is not None and arg.keyword.value == "unique" and _is_true(arg.value):
            return True
        if arg.keyword is not None and arg.keyword.value == "primary_key" and _is_true(arg.value):
            return True
    return False


def _is_true(node: cst.BaseExpression) -> bool:
    return isinstance(node, cst.Name) and node.value == "True"


# --------------------------------------------------------------------------
# The scan
# --------------------------------------------------------------------------


def scan(
    paths: Sequence[str | Path] | str | Path,
    options: ScanOptions | None = None,
) -> ScanResult:
    started = time.perf_counter()
    options = options or ScanOptions()
    if isinstance(paths, (str, Path)):
        paths = [paths]

    root = options.root or Path.cwd()
    cache = ParseCache(options.cache_dir)
    targets = iter_python_files(paths, options.excludes)
    files = targets
    if options.root is not None:
        # Asked about three staged files, the answer still depends on the
        # project: where a call lands, what the models are, and which route
        # reaches a service file that has no route of its own. Analyse the
        # tree, report what touches the files that were asked about.
        seen = {p.resolve() for p in targets}
        files = targets + [
            p for p in iter_python_files([root], options.excludes) if p.resolve() not in seen
        ]
    wanted = {_relative(p, root) for p in targets}

    findings: list[Finding] = []
    suppressed: list[Finding] = []
    guarded: list[Finding] = []
    errors: list[str] = []
    external_prefixes = _collect_include_prefixes(files)
    # Models almost never live in the same file as the handlers that use them,
    # so the model -> table map has to be built across the whole scan before
    # any handler is analysed. Without this every table resolves to a guessed
    # snake_case plural and the harness seeds the wrong table.
    global_models = _collect_model_facts(files)
    # A file's findings also depend on what other files say about it: its
    # models, and the include_router prefix that composes its routes.
    # ...and on which modules exist at all, since that decides where a call lands.
    index = ProjectIndex(files, root)
    cache.salt = _facts_digest(global_models, external_prefixes, index.module_names())

    for path in files:
        asked = _relative(path, root) in wanted
        try:
            source = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            if asked:
                errors.append(f"{path}: {exc}")
            continue

        # Pass 0: bail out on files with no route decorator at all.
        if not _ROUTE_HINT.search(source):
            continue

        cached = cache.get(source, path)
        if cached is not None:
            file_findings = cached
        else:
            try:
                index.touched.clear()
                file_findings = _scan_source(
                    source, path, root, external_prefixes, global_models, index
                )
            except cst.ParserSyntaxError as exc:
                if asked:
                    errors.append(f"{path}: could not parse: {exc}")
                continue
            except Exception as exc:  # pragma: no cover - defensive
                if asked:
                    errors.append(f"{path}: scanner error: {exc!r}")
                continue
            deps = [index.path_of(name) for name in index.touched]
            cache.put(source, path, file_findings, [d for d in deps if d and d != path])

        inline, problems = parse_inline(source, strict=options.strict_suppressions)
        for problem in problems if asked else []:
            errors.append(f"{path}: {problem}")

        for finding in file_findings:
            if not (finding.files & wanted):
                continue
            if finding.suppressed:  # a guard cleared it on the rule pass
                guarded.append(finding)
                continue
            entry = _suppression_for(finding, inline, options.config_suppressions)
            if entry is not None:
                finding.suppressed = True
                finding.suppression_reason = entry
                suppressed.append(finding)
            else:
                findings.append(finding)

    findings = _dedupe(findings)
    findings = [f for f in findings if f.confidence.rank() >= options.min_confidence.rank()]
    findings.sort(key=lambda f: (-f.confidence.rank(), f.read_site.file, f.read_site.start_line))
    suppressed.sort(key=lambda f: (f.read_site.file, f.read_site.start_line))

    return ScanResult(
        findings=findings,
        files_scanned=len(targets),
        duration_s=round(time.perf_counter() - started, 4),
        suppressed=suppressed if options.show_suppressed else [],
        guarded=sorted(_dedupe(guarded), key=lambda f: (f.read_site.file, f.read_site.start_line)),
        errors=errors,
    )


def _scan_source(
    source: str,
    path: Path,
    root: Path,
    external_prefixes: dict[str, str],
    global_models: ModuleFacts | None = None,
    index: ProjectIndex | None = None,
) -> list[Finding]:
    module_name = _module_name(path, root)
    index = index or ProjectIndex([path], root)
    # One parse per file: the tree the handlers come from is the tree the
    # index resolves this module's own helpers in.
    info = index.load(module_name)
    if info is None or info.path != path:
        info = index.load_source(module_name, path, source)
    tree, positions = info.tree, info.positions

    collector = collect_routes(tree, module_name)

    fact_visitor = ModuleFactVisitor()
    tree.visit(fact_visitor)
    facts = fact_visitor.facts
    if global_models is not None:
        # File-local definitions win over the global map; a model defined here
        # is the one this handler actually imported.
        merged = dict(global_models.table_of_model)
        merged.update(facts.table_of_model)
        facts.table_of_model = merged
        for table, keys in global_models.unique_keys.items():
            facts.unique_keys.setdefault(table, []).extend(keys)
        facts.parents = global_models.parents | facts.parents
        facts.versioned |= global_models.versioned
        facts.properties = global_models.properties | facts.properties

    source_lines = source.splitlines()
    rel = _relative(path, root)
    rules = all_rules()
    findings: list[Finding] = []

    for handler in collector.handlers:
        if not handler.routes:
            continue
        owner = handler.qualname.rsplit(":", 1)[-1].rpartition(".")[0] or None
        analysis = analyze_handler(handler.node, positions, index, module_name, owner)
        _promote_helper_writes(analysis, facts)
        _expand_properties(analysis, facts)

        # The engine is configured wherever the session comes from, which is
        # rarely this file: ask whether one is within reach of the code this
        # handler actually runs.
        reached = {module_name, *(h.module for h in analysis.helpers.values())}
        # A retry wrapper reaches this handler if the handler wears it, or if
        # any helper the analysis followed wears it, or if the handler itself
        # contains the loop.
        decorated = set(handler.decorators)
        for name in analysis.inlined_helpers:
            decorated |= {_decorator_base(d) for d in analysis.helpers[name].node.decorators}
        # ...or the wrapper is imported, as a shared `@retry_on_conflict` is.
        worn = [(module_name, name) for name in handler.decorators]
        for name in analysis.inlined_helpers:
            helper = analysis.helpers[name]
            worn += [(helper.module, _decorator_name(d)) for d in helper.node.decorators]
        imported_retry = any(
            _contains_retry(target.node)
            for module, name in worn
            for target, _ in index.resolve_call(module, name)
        )
        if analysis.has_retry_wrapper or imported_retry or (decorated & facts.retry_functions):
            analysis.has_retry_wrapper = True
            analysis.guards.add(GUARD_RETRY_WRAPPER)

        ctx = RuleContext(
            file=rel,
            handler=handler,
            analysis=analysis,
            route=compose_route(handler, collector, external_prefixes),
            source_lines=source_lines,
            table_of_model=facts.table_of_model,
            unique_keys=facts.unique_keys,
            parents=facts.parents,
            versioned=facts.versioned,
            isolation=index.engine_isolation(reached),
            index=index,
        )
        findings.extend(_run_rules(rules, ctx, rel))
    return findings


def _run_rules(rules, ctx: RuleContext, rel: str) -> list[Finding]:
    # Order matters: the specific patterns claim their (read, write) pairs
    # and lost_update, the fallback, runs last over what is left.
    # ``control`` looks for writes that needed no check at all, so it is last.
    fallbacks = {"lost_update": 1, "dynamic_sql": 2, "control": 3}
    ordered = sorted(rules.items(), key=lambda kv: fallbacks.get(kv[0], 0))
    out: list[Finding] = []
    for name, rule in ordered:
        try:
            out.extend(rule(ctx))
        except Exception as exc:  # pragma: no cover - one rule must not kill a scan
            raise RuntimeError(f"rule {name!r} failed on {rel}: {exc!r}") from exc
    return out


def _promote_helper_writes(analysis, facts: ModuleFacts) -> None:
    """A read with no in-scope write, plus a call into a local helper, is a
    medium confidence finding with the call site as the write span."""
    if analysis.writes or not analysis.reads or not analysis.helper_calls:
        return
    from .dataflow import Write

    for _name, line in sorted(analysis.helper_calls.items(), key=lambda kv: kv[1]):
        analysis.writes.append(
            Write(
                site=None,
                node=analysis.reads[0].node,
                line=line,
                end_line=line,
                tainted_names=set(analysis.taints),
                columns=[],
                models=analysis.reads[0].models,
                kind="helper_call",
            )
        )
        break


def _expand_properties(analysis, facts: ModuleFacts) -> None:
    """``if not payout.is_open`` tests whatever columns ``is_open`` reads."""
    for decision in analysis.decisions:
        origins = [
            analysis.taints[n].origin for n in decision.tainted_names if n in analysis.taints
        ]
        for model in {model for origin in origins for model in origin.models}:
            for name, columns in facts.properties.get(model, {}).items():
                if name in decision.columns:
                    decision.columns += sorted(columns - set(decision.columns))


def _decorator_base(dec: cst.Decorator) -> str:
    node = dec.decorator
    if isinstance(node, cst.Call):
        node = node.func
    if isinstance(node, cst.Attribute):
        return node.attr.value
    if isinstance(node, cst.Name):
        return node.value
    return ""


def _collect_model_facts(files: Sequence[Path]) -> ModuleFacts:
    """One pass over every file for model -> table names and unique keys."""
    facts = ModuleFacts()
    for path in files:
        try:
            source = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for pattern in _UNIQUE_DDL:  # a constraint that only a migration mentions
            for ddl in pattern.finditer(source):
                columns = tuple(re.findall(r"\w+", ddl.group("cols")))
                facts.unique_keys.setdefault(ddl.group("table"), []).append(columns)
        if "__tablename__" not in source and "UniqueConstraint" not in source:
            continue
        try:
            module = cst.parse_module(source)
        except cst.ParserSyntaxError:
            continue
        visitor = ModuleFactVisitor()
        module.visit(visitor)
        for model, table in visitor.facts.table_of_model.items():
            facts.table_of_model.setdefault(model, table)
        for table, keys in visitor.facts.unique_keys.items():
            facts.unique_keys.setdefault(table, []).extend(keys)
        facts.parents.update(visitor.facts.parents)
        facts.versioned |= visitor.facts.versioned
        facts.properties.update(visitor.facts.properties)
    return facts


def _facts_digest(facts: ModuleFacts, prefixes: dict[str, str], modules: list[str]) -> str:
    payload = json.dumps(
        {
            "tables": sorted(facts.table_of_model.items()),
            "unique": sorted((t, sorted(k)) for t, k in facts.unique_keys.items()),
            "parents": sorted((t, sorted(p.items())) for t, p in facts.parents.items()),
            "versioned": sorted(facts.versioned),
            "properties": sorted(
                (model, sorted((name, sorted(used)) for name, used in props.items()))
                for model, props in facts.properties.items()
            ),
            "prefixes": sorted(prefixes.items()),
            "modules": modules,
        },
        sort_keys=True,
    )
    return hashlib.sha1(payload.encode()).hexdigest()[:12]


def _collect_include_prefixes(files: Sequence[Path]) -> dict[str, str]:
    """``app.include_router(orders.router, prefix="/v1")`` seen anywhere."""
    prefixes: dict[str, str] = {}
    for path in files:
        try:
            source = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if "include_router" not in source:
            continue
        try:
            module = cst.parse_module(source)
        except cst.ParserSyntaxError:
            continue
        collector = collect_routes(module, "")
        for include in collector.includes:
            if not include.resolved or not include.prefix:
                continue
            if include.target_module:
                prefixes[f"{include.target_module}.{include.target_name}"] = include.prefix
            prefixes.setdefault(include.target_name, include.prefix)
    return prefixes


def _suppression_for(
    finding: Finding,
    inline: dict[int, InlineSuppression],
    config: list[ConfigSuppression],
) -> str | None:
    # A suppression comment counts anywhere inside the window it is talking
    # about, from the line above the read to the line below the write. People
    # put the comment on the line that reads naturally (often the early return
    # inside the branch), not on whichever line the scanner happens to anchor.
    starts = [finding.read_site.start_line, finding.write_site.start_line]
    ends = [finding.read_site.end_line, finding.write_site.end_line]
    if finding.decision_site:
        starts.append(finding.decision_site.start_line)
        ends.append(finding.decision_site.end_line)
    lines = list(range(min(starts) - 1, max(ends) + 2))

    entry = inline_match(inline, finding.pattern, lines)
    if entry is not None:
        return entry.reason or "(no reason given)"
    for rule in config:
        if rule.matches(rule=finding.pattern, file=finding.read_site.file, handler=finding.handler):
            return rule.reason
    return None


def _dedupe(findings: list[Finding]) -> list[Finding]:
    """One finding per physical handler and pattern; keep the highest confidence.

    The read site's line is part of the key, not just the qualname. Two
    handlers in one module can share a name (``async def handler`` on both
    ``/a`` and ``/b``, or a name reused across router files), and keying on the
    name alone silently collapses them into one, dropping a real race on the
    second. The read line pins the finding to a specific handler while still
    collapsing the same handler reported by more than one matcher, which lands
    on the same read.
    """
    best: dict[tuple[str, str, str, int], Finding] = {}
    for finding in findings:
        key = (
            finding.read_site.file,
            finding.handler,
            finding.pattern,
            finding.read_site.start_line,
        )
        current = best.get(key)
        if current is None or finding.confidence.rank() > current.confidence.rank():
            best[key] = finding
    return list(best.values())


def _relative(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _module_name(path: Path, root: Path) -> str:
    rel = _relative(path, root)
    stem = rel[:-3] if rel.endswith(".py") else rel
    return stem.replace("/", ".").removesuffix(".__init__")
