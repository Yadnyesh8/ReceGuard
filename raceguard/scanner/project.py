"""Project index: where a call in one module lands in another.

Real FastAPI services put the read-decide-write in a service function, a
service class or a ``Depends`` loader, not in the route body. Resolving only
helpers defined beside the handler misses nearly all of them, so call targets
are resolved across the scanned tree: imported functions, ``module.func``,
``Class(...).method``, ``instance.method``, ``self.method`` and ``self.attr.method``.

Modules are parsed lazily, only when a handler actually reaches them.

Known ceilings, deliberate: no inheritance (a method defined on a base class is
not found through the subclass), no dynamic dispatch, nothing outside the
scanned paths.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import libcst as cst
from libcst.metadata import MetadataWrapper, PositionProvider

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


# What a dotted name resolves to.
# ("func", Helper) | ("class", (ModuleInfo, str)) | ("module", ModuleInfo)
Symbol = tuple[str, Any]
ClassRef = tuple[str, str]  # (module name, class name)


class ProjectIndex:
    def __init__(self, files: Sequence[Path], root: Path) -> None:
        from . import _module_name, _relative  # shared naming, no cycle at call time

        self._paths: dict[str, Path] = {}
        self._files: dict[str, str] = {}
        for path in files:
            name = _module_name(path, root)
            self._paths.setdefault(name, path)
            self._files[name] = _relative(path, root)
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
        return matches[0] if len(matches) == 1 else None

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

    def method(self, ref: ClassRef, name: str) -> Helper | None:
        info = self.load(ref[0])
        return info.classes.get(ref[1], {}).get(name) if info else None

    def resolve_call(
        self,
        module: str,
        dotted: str,
        cls: str | None = None,
        instances: Mapping[str, ClassRef] | None = None,
    ) -> Helper | None:
        """The function a call to ``dotted`` inside ``module`` runs, if known."""
        if not dotted:
            return None
        parts = dotted.split(".")
        if len(parts) == 1:
            found = self.symbol(module, parts[0])
            return found[1] if found and found[0] == "func" else None
        head, attr = ".".join(parts[:-1]), parts[-1]
        if head == "self" and cls:
            return self.method((module, cls), attr)
        if instances and head in instances:
            return self.method(instances[head], attr)
        if cls and head.startswith("self."):
            ref = self.class_attrs((module, cls)).get(head)
            return self.method(ref, attr) if ref else None
        owner = self._walk(module, parts[:-1])
        if owner is None:
            return None
        if owner[0] == "module":
            found = self.symbol(owner[1].name, attr)
            return found[1] if found and found[0] == "func" else None
        if owner[0] == "class":
            info, name = owner[1]
            return self.method((info.name, name), attr)
        return None

    def _walk(self, module: str, parts: list[str]) -> Symbol | None:
        current = self.symbol(module, parts[0])
        for part in parts[1:]:
            if current is None or current[0] != "module":
                return None
            current = self.symbol(current[1].name, part)
        return current

    def class_attrs(self, ref: ClassRef) -> dict[str, ClassRef]:
        """``self.repo`` -> the class it holds, read off ``__init__``."""
        if ref in self._attrs:
            return self._attrs[ref]
        out: dict[str, ClassRef] = {}
        self._attrs[ref] = out
        init = self.method(ref, "__init__")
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
                if ref is not None:
                    info = self.load(ref[0])
                    if info and info.classes.get(ref[1]):
                        out[param.name.value] = ref
                        break
        return out


def _is_route(node: cst.FunctionDef) -> bool:
    for dec in node.decorators:
        target = dec.decorator.func if isinstance(dec.decorator, cst.Call) else dec.decorator
        if _ROUTE_DECORATOR.search(_dotted(target)):
            return True
    return False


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
