"""Project index: where a call in one module lands in another.

Real FastAPI services put the read-decide-write in a service function, a
service class or a ``Depends`` loader, not in the route body. Resolving only
helpers defined beside the handler misses nearly all of them, so call targets
are resolved across the scanned tree: imported functions, ``module.func``,
``Class(...).method``, ``instance.method``, ``self.method`` and ``self.attr.method``.

Modules are parsed lazily, only when a handler actually reaches them.

Inherited methods are found through the subclass. A call on an abstract base
or Protocol is followed into the classes that implement it (up to
``MAX_IMPLEMENTATIONS``; any of them could be the one running). An import that
does not resolve inside the scanned tree is looked for on disk, first-party
locations only, without importing anything.

Still out of reach, and not fixable statically: callables chosen at runtime
(a dict of handlers, ``getattr(obj, name)()``), and third-party packages, which
are deliberately not followed.
"""

from __future__ import annotations

import re
import sys
import sysconfig
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import libcst as cst
from libcst.metadata import MetadataWrapper, PositionProvider

MAX_IMPLEMENTATIONS = 3

_ROUTE_DECORATOR = re.compile(r"\.(get|post|put|patch|delete|head|options|api_route|route)$")


@dataclass
class Helper:
    """A function or method a handler can reach."""

    key: str  # "pkg.mod:func" / "pkg.mod:Class.method", unique in the scan
    name: str  # as a human would write it: "reserve", "WalletService.withdraw"
    node: cst.FunctionDef
    module: str
    file: str
    cls: str | None = None


@dataclass
class ModuleInfo:
    name: str
    path: Path
    file: str
    source: str
    tree: cst.Module
    positions: Mapping
    is_package: bool
    functions: dict[str, Helper] = field(default_factory=dict)
    classes: dict[str, dict[str, Helper]] = field(default_factory=dict)
    class_nodes: dict[str, cst.ClassDef] = field(default_factory=dict)
    # local name -> (absolute module, symbol or None for `import x`)
    imports: dict[str, tuple[str, str | None]] = field(default_factory=dict)
    # Module level `SessionDep = Annotated[Session, Depends(get_session)]`.
    aliases: dict[str, cst.BaseExpression] = field(default_factory=dict)


# What a dotted name resolves to.
# ("func", Helper) | ("class", (ModuleInfo, str)) | ("module", ModuleInfo)
# | ("instance", ClassRef) for an object a module creates once
Symbol = tuple[str, Any]
ClassRef = tuple[str, str]  # (module name, class name)
# A call target, and the class of the object it was called on. The receiver
# is what `self` means inside: an inherited method runs with the subclass.
Target = tuple[Helper, "ClassRef | None"]


class ProjectIndex:
    def __init__(self, files: Sequence[Path], root: Path) -> None:
        from . import _module_name, _relative  # shared naming, no cycle at call time

        self._paths: dict[str, Path] = {}
        self._files: dict[str, str] = {}
        for path in files:
            name = _module_name(path, root)
            self._paths.setdefault(name, path)
            self._files[name] = _relative(path, root)
        self._root = root
        self._relative = _relative
        self._external: dict[str, str | None] = {}
        self._text: dict[str, str] = {}
        self._isolation: dict[str, str | None] = {}
        self._subclasses: dict[ClassRef, list[ClassRef]] = {}
        self._loaded: dict[str, ModuleInfo | None] = {}
        self._attrs: dict[ClassRef, dict[str, ClassRef]] = {}
        # Module names loaded since the last reset: the files a finding depends on.
        self.touched: set[str] = set()

    # -- loading -----------------------------------------------------------

    def module_names(self) -> list[str]:
        return sorted(self._paths)

    def path_of(self, name: str) -> Path | None:
        return self._paths.get(name)

    def find(self, dotted: str) -> str | None:
        """Exact module name, else the one scanned module it is a suffix of.

        The suffix match is what makes ``from app.services import x`` resolve
        when the scan root is the repository and the package lives in ``src/``.
        """
        if dotted in self._paths:
            return dotted
        tail = "." + dotted
        matches = [name for name in self._paths if name.endswith(tail)]
        if len(matches) == 1:
            return matches[0]
        return None if matches else self._locate_external(dotted)

    def _locate_external(self, dotted: str) -> str | None:
        """A first-party module outside the scanned paths, found on disk.

        Scanning ``services/api`` in a monorepo must still follow a call into
        ``libs/common``. The file is located by walking directories, never by
        importing: importing would run project code during a static scan.
        Third-party and standard library locations are skipped on purpose.
        """
        if dotted in self._external:
            return self._external[dotted]
        found: str | None = None
        relative = Path(*dotted.split("."))
        for base in self._search_paths():
            for candidate in (base / relative.with_suffix(".py"), base / relative / "__init__.py"):
                if candidate.is_file():
                    self._paths[dotted] = candidate
                    self._files[dotted] = self._relative(candidate, self._root)
                    found = dotted
                    break
            if found:
                break
        self._external[dotted] = found
        return found

    def _search_paths(self) -> list[Path]:
        if not hasattr(self, "_search"):
            vendor = {
                Path(p).resolve()
                for key in ("stdlib", "platstdlib", "purelib", "platlib")
                if (p := sysconfig.get_paths().get(key))
            }
            bases: list[Path] = []
            top = self._root.resolve()
            for parent in [top, *top.parents]:
                if (parent / ".git").exists():
                    top = parent
                    break
            candidates = [self._root, self._root / "src", top, top / "src"]
            candidates += [Path(p) for p in sys.path if p]
            for candidate in candidates:
                resolved = candidate.resolve()
                third_party = any(resolved == v or v in resolved.parents for v in vendor) or (
                    {"site-packages", "dist-packages"} & set(resolved.parts)
                )
                if resolved.is_dir() and not third_party and resolved not in bases:
                    bases.append(resolved)
            self._search: list[Path] = bases
        return self._search

    def text(self, name: str) -> str:
        """A module's source without parsing it. Cheap pre-filters use this."""
        if name not in self._text:
            path = self._paths.get(name)
            try:
                self._text[name] = path.read_text(encoding="utf-8") if path else ""
            except (OSError, UnicodeDecodeError):
                self._text[name] = ""
        return self._text[name]

    def isolation(self, name: str) -> str | None:
        """The isolation guard this module's engine or sessions are opened with."""
        if name not in self._isolation:
            from .matchers import engine_isolation

            info = self.load(name) if "isolation" in self.text(name).lower() else None
            self._isolation[name] = engine_isolation(info.tree) if info else None
        return self._isolation[name]

    def engine_isolation(self, modules: set[str]) -> set[str]:
        """Isolation guards of the engines within reach of code in these modules.

        The engine lives in ``db.py``, the handlers somewhere else. A handler
        is under it when a module it runs code from configures it, or imports
        directly from the module that does. Project-wide would be wrong: one
        reporting engine would then clear every finding in the application.
        """
        reach = set(modules)
        for name in modules:
            info = self.load(name)
            if info is None:
                continue
            for source, symbol in info.imports.values():
                for dotted in (source, f"{source}.{symbol}" if symbol else source):
                    target = self.find(dotted)
                    if target:
                        reach.add(target)
        opened = {
            self.isolation(name)
            for name in reach
            if self.isolation(name) or re.search(r"create_(async_)?engine\(", self.text(name))
        }
        # An ordinary engine is in reach too: no telling which one is used.
        return set() if None in opened else {level for level in opened if level}

    def load(self, name: str) -> ModuleInfo | None:
        if name in self._loaded:
            if self._loaded[name] is not None:
                self.touched.add(name)
            return self._loaded[name]
        path = self._paths.get(name)
        info: ModuleInfo | None = None
        if path is not None:
            try:
                source = path.read_text(encoding="utf-8")
                info = self.load_source(name, path, source)
            except (OSError, UnicodeDecodeError, cst.ParserSyntaxError):
                info = None
        self._loaded[name] = info
        if info is not None:
            self.touched.add(name)
        return info

    def load_source(self, name: str, path: Path, source: str) -> ModuleInfo:
        """Parse and index one module. Raises ParserSyntaxError."""
        wrapper = MetadataWrapper(cst.parse_module(source), unsafe_skip_copy=True)
        info = ModuleInfo(
            name=name,
            path=path,
            file=self._files.get(name, path.as_posix()),
            source=source,
            tree=wrapper.module,
            positions=wrapper.resolve(PositionProvider),
            is_package=path.name == "__init__.py",
        )
        for statement in info.tree.body:
            if isinstance(statement, cst.FunctionDef):
                if not _is_route(statement):
                    fn = statement.name.value
                    info.functions[fn] = Helper(f"{name}:{fn}", fn, statement, name, info.file)
            elif isinstance(statement, cst.ClassDef):
                cls = statement.name.value
                info.class_nodes[cls] = statement
                methods = info.classes.setdefault(cls, {})
                for item in statement.body.body:
                    if isinstance(item, cst.FunctionDef):
                        fn = item.name.value
                        methods[fn] = Helper(
                            f"{name}:{cls}.{fn}", f"{cls}.{fn}", item, name, info.file, cls
                        )
            elif isinstance(statement, cst.SimpleStatementLine):
                for small in statement.body:
                    if isinstance(small, (cst.Import, cst.ImportFrom)):
                        self._record_import(info, small)
                    elif isinstance(small, cst.Assign) and len(small.targets) == 1:
                        target = small.targets[0].target
                        if isinstance(target, cst.Name):
                            info.aliases[target.value] = small.value
                    elif isinstance(small, cst.AnnAssign) and small.value is not None:
                        if isinstance(small.target, cst.Name):
                            info.aliases[small.target.value] = small.value
        self._loaded[name] = info
        self.touched.add(name)
        return info

    def _record_import(self, info: ModuleInfo, node: cst.Import | cst.ImportFrom) -> None:
        if isinstance(node, cst.Import):
            for alias in node.names:
                dotted = _dotted(alias.name)
                if alias.asname is not None and isinstance(alias.asname.name, cst.Name):
                    info.imports[alias.asname.name.value] = (dotted, None)
                else:
                    head = dotted.split(".")[0]
                    info.imports[head] = (head, None)
            return
        if isinstance(node.names, cst.ImportStar):
            return
        module = _dotted(node.module) if node.module is not None else ""
        if node.relative:
            base = info.name.split(".")
            drop = len(node.relative) - (1 if info.is_package else 0)
            base = base[: len(base) - drop] if drop > 0 else base
            module = ".".join([*base, module] if module else base)
        for alias in node.names:
            if not isinstance(alias.name, cst.Name):
                continue
            local = alias.name.value
            if alias.asname is not None and isinstance(alias.asname.name, cst.Name):
                local = alias.asname.name.value
            info.imports[local] = (module, alias.name.value)

    # -- resolution --------------------------------------------------------

    def symbol(self, module: str, name: str, depth: int = 0) -> Symbol | None:
        info = self.load(module)
        if info is None:
            return None
        if name in info.functions:
            return ("func", info.functions[name])
        if name in info.classes:
            return ("class", (info, name))
        made = info.aliases.get(name)  # `orders = OrderService()` at module level
        if isinstance(made, cst.Call):
            cls = _dotted(made.func)
            if cls and cls.split(".")[0] not in info.aliases:
                ref = self.resolve_class(module, cls)
                return ("instance", ref) if ref else None
        if name in info.imports and depth < 4:  # re-exports through __init__
            source, sym = info.imports[name]
            target = self.find(source)
            if sym is None:
                loaded = self.load(target) if target else None
                return ("module", loaded) if loaded else None
            if target is not None:
                found = self.symbol(target, sym, depth + 1)
                if found is not None:
                    return found
            sub = self.find(f"{source}.{sym}")
            loaded = self.load(sub) if sub else None
            return ("module", loaded) if loaded else None
        if info.is_package:  # `import pkg` then `pkg.sub.func()`
            loaded = self.load(f"{module}.{name}")
            return ("module", loaded) if loaded else None
        return None

    def resolve_class(self, module: str, dotted: str) -> ClassRef | None:
        found = self._walk(module, dotted.split("."))
        if found is not None and found[0] == "class":
            info, cls = found[1]
            return (info.name, cls)
        return None

    def bases(self, ref: ClassRef) -> list[ClassRef]:
        info = self.load(ref[0])
        node = info.class_nodes.get(ref[1]) if info else None
        out: list[ClassRef] = []
        for arg in node.bases if node else []:
            value = arg.value.value if isinstance(arg.value, cst.Subscript) else arg.value
            base = self.resolve_class(ref[0], _dotted(value)) if _dotted(value) else None
            if base is not None and base != ref:
                out.append(base)
        return out

    def method(self, ref: ClassRef, name: str, depth: int = 0) -> Helper | None:
        """The method ``name`` as an instance of ``ref`` would run it."""
        info = self.load(ref[0])
        own = info.classes.get(ref[1], {}).get(name) if info else None
        if own is not None or depth >= 6:
            return own
        for base in self.bases(ref):
            found = self.method(base, name, depth + 1)
            if found is not None:
                return found
        return None

    def subclasses(self, ref: ClassRef) -> list[ClassRef]:
        """Scanned classes that directly extend ``ref``.

        Only modules whose text mentions the class name are parsed, so asking
        this does not turn a lazy index into a full parse of the tree.
        """
        if ref not in self._subclasses:
            out: list[ClassRef] = []
            for name in sorted(self._paths):
                if ref[1] not in self.text(name):
                    continue
                info = self.load(name)
                for cls in info.classes if info else []:
                    if ref in self.bases((name, cls)):
                        out.append((name, cls))
            self._subclasses[ref] = out
        return self._subclasses[ref]

    def targets(self, ref: ClassRef, name: str) -> list[Target]:
        """What ``instance_of_ref.name()`` can run.

        Usually one method. When that method is a stub on an abstract base or
        a Protocol, the classes that implement it instead: which one runs is
        decided at runtime, so each is a path a request can take.
        """
        found = self.method(ref, name)
        if found is not None and not _is_stub(found.node):
            return [(found, ref)]
        out: list[Target] = []
        frontier = self.subclasses(ref)
        for _ in range(3):  # a base, its abstract children, their concrete ones
            following: list[ClassRef] = []
            for sub in frontier:
                impl = self.method(sub, name)
                if impl is not None and not _is_stub(impl.node):
                    if all(impl.key != seen.key for seen, _ in out):
                        out.append((impl, sub))
                else:
                    following.extend(self.subclasses(sub))
            frontier = following
        return out[:MAX_IMPLEMENTATIONS]

    def return_class(self, helper: Helper) -> ClassRef | None:
        """``def get_service(...) -> WalletService``: what the result is."""
        if helper.node.returns is None:
            return None
        for name in _names(helper.node.returns.annotation):
            ref = self.resolve_class(helper.module, name)
            if ref is not None and self._has_methods(ref):
                return ref
        return None

    def _has_methods(self, ref: ClassRef) -> bool:
        info = self.load(ref[0])
        return bool(info and info.classes.get(ref[1])) or bool(self.bases(ref))

    def alias(self, module: str, name: str, depth: int = 0) -> cst.BaseExpression | None:
        """A module level name's value, here or where it was imported from."""
        info = self.load(module)
        if info is None or depth > 3:
            return None
        if name in info.aliases:
            return info.aliases[name]
        if name in info.imports:
            source, symbol = info.imports[name]
            target = self.find(source)
            if target and symbol:
                return self.alias(target, symbol, depth + 1)
        return None

    def resolve_call(
        self,
        module: str,
        dotted: str,
        receiver: ClassRef | None = None,
        instances: Mapping[str, ClassRef] | None = None,
    ) -> list[Target]:
        """The functions a call to ``dotted`` inside ``module`` can run."""
        if not dotted:
            return []
        parts = dotted.split(".")
        if len(parts) == 1:
            found = self.symbol(module, parts[0])
            return [(found[1], None)] if found and found[0] == "func" else []
        head, attr = ".".join(parts[:-1]), parts[-1]
        if head == "self" and receiver:
            return self.targets(receiver, attr)
        if instances and head in instances:
            return self.targets(instances[head], attr)
        if receiver and head.startswith("self."):
            ref = self.class_attrs(receiver).get(head)
            return self.targets(ref, attr) if ref else []
        owner = self._walk(module, parts[:-1])
        if owner is None:
            return []
        if owner[0] == "module":
            found = self.symbol(owner[1].name, attr)
            return [(found[1], None)] if found and found[0] == "func" else []
        if owner[0] == "class":
            info, name = owner[1]
            return self.targets((info.name, name), attr)
        if owner[0] == "instance":
            return self.targets(owner[1], attr)
        return []

    def _walk(self, module: str, parts: list[str]) -> Symbol | None:
        current = self.symbol(module, parts[0])
        for part in parts[1:]:
            if current is None or current[0] != "module":
                return None
            current = self.symbol(current[1].name, part)
        return current

    def class_attrs(self, ref: ClassRef) -> dict[str, ClassRef]:
        """``self.repo`` -> the class it holds.

        Read off class level annotations and every ``__init__`` up the bases,
        nearest class last so it wins.
        """
        if ref in self._attrs:
            return self._attrs[ref]
        out: dict[str, ClassRef] = {}
        self._attrs[ref] = out  # set first: a cyclic base list must terminate
        for base in self.bases(ref):
            out.update(self.class_attrs(base))
        info = self.load(ref[0])
        node = info.class_nodes.get(ref[1]) if info else None
        if info is None or node is None:
            return out
        for statement in node.body.body:
            if not isinstance(statement, cst.SimpleStatementLine):
                continue
            for small in statement.body:  # `repo: ItemRepository` on a dataclass
                if isinstance(small, cst.AnnAssign) and isinstance(small.target, cst.Name):
                    for name in _names(small.annotation.annotation):
                        held = self.resolve_class(ref[0], name)
                        if held is not None and self._has_methods(held):
                            out[f"self.{small.target.value}"] = held
                            break
        init = info.classes.get(ref[1], {}).get("__init__")
        if init is None:
            return out
        params = self.param_classes(ref[0], init.node)
        index = self

        class _V(cst.CSTVisitor):
            def visit_Assign(self, node: cst.Assign) -> None:
                value = node.value
                held: ClassRef | None = None
                if isinstance(value, cst.Name):
                    held = params.get(value.value)
                elif isinstance(value, cst.Call):
                    held = index.resolve_class(ref[0], _dotted(value.func))
                if held is None:
                    return
                for target in node.targets:
                    name = _dotted(target.target)
                    if name.startswith("self."):
                        out[name] = held

        init.node.body.visit(_V())
        return out

    def param_classes(self, module: str, node: cst.FunctionDef) -> dict[str, ClassRef]:
        """Parameters whose annotation names a class with methods we indexed."""
        out: dict[str, ClassRef] = {}
        for param in [*node.params.params, *node.params.kwonly_params]:
            if param.annotation is None:
                continue
            for name in _names(param.annotation.annotation):
                ref = self.resolve_class(module, name)
                if ref is not None and self._has_methods(ref):
                    out[param.name.value] = ref
                    break
        return out


def _is_route(node: cst.FunctionDef) -> bool:
    for dec in node.decorators:
        target = dec.decorator.func if isinstance(dec.decorator, cst.Call) else dec.decorator
        if _ROUTE_DECORATOR.search(_dotted(target)):
            return True
    return False


def _is_stub(node: cst.FunctionDef) -> bool:
    """A body that does nothing: ``...``, ``pass``, a docstring, or a raise of
    NotImplementedError. Calling it tells us nothing about what runs."""
    if any(_dotted(d.decorator).endswith("abstractmethod") for d in node.decorators):
        return True
    body = node.body.body
    for statement in body:
        if not isinstance(statement, cst.SimpleStatementLine):
            return False
        for small in statement.body:
            if isinstance(small, cst.Pass):
                continue
            if isinstance(small, cst.Expr) and isinstance(
                small.value, (cst.Ellipsis, cst.SimpleString, cst.ConcatenatedString)
            ):
                continue
            if isinstance(small, cst.Raise) and "NotImplementedError" in cst.Module(
                []
            ).code_for_node(small):
                continue
            return False
    return True


def _dotted(node: cst.CSTNode | None) -> str:
    if isinstance(node, cst.Name):
        return node.value
    if isinstance(node, cst.Attribute):
        base = _dotted(node.value)
        return f"{base}.{node.attr.value}" if base else ""
    return ""


def _names(node: cst.CSTNode) -> list[str]:
    """Dotted names inside an annotation: ``Annotated[svc.Wallet, Depends()]``."""
    found: list[str] = []

    class _V(cst.CSTVisitor):
        def visit_Attribute(self, attr: cst.Attribute) -> bool:
            dotted = _dotted(attr)
            if dotted:
                found.append(dotted)
            return False

        def visit_Name(self, name: cst.Name) -> None:
            found.append(name.value)

    node.visit(_V())
    return found
