from __future__ import annotations

import ast
import importlib.machinery
import sys

from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

from typing_extensions import TYPE_CHECKING, Any, Callable

from celeste import Kind, Property

from celeste_django.catalog import property_message

if TYPE_CHECKING:
    from collections.abc import Sequence
    from types import CodeType, ModuleType


CALLS = MappingProxyType(
    {
        'reachable': (Kind.REACHABLE, 0),
        'sometimes': (Kind.SOMETIMES, 1),
    }
)
HELD = '_celeste_django_held'
MARKER = b'celeste_django'
NODES_MAX = 1_000_000
RECORDS = '_celeste_django_records'
RECORDS_MAX = 1024
SOURCE_BYTES_MAX = 4 << 20


class RewriteError(ValueError):
    pass


@dataclass(frozen=True)
class Record:
    function: str
    line: int
    module: str
    owner: str
    property: Property


@dataclass(frozen=True)
class _Scope:
    function: str
    module: str
    owner: str


class _Finder:
    def __init__(self, root: Path, held: Callable[..., None]) -> None:
        assert root.is_absolute()
        assert callable(held)

        self.held = held
        self.root = root

    def _rewrites(self, origin: Path) -> bool:
        assert origin.is_absolute()

        if not origin.is_relative_to(self.root):
            return False

        if 'site-packages' in origin.parts:
            return False

        source = origin.read_bytes()

        if MARKER not in source:
            return False

        if len(source) > SOURCE_BYTES_MAX:
            return False

        return _imports(ast.parse(source, filename=str(origin)), 'celeste_django')

    def find_spec(
        self,
        fullname: str,
        path: Sequence[str] | None,
        target: ModuleType | None = None,
    ) -> importlib.machinery.ModuleSpec | None:
        assert len(fullname) > 0
        assert path is None or all(isinstance(entry, str) for entry in path)
        _ = target

        spec = importlib.machinery.PathFinder.find_spec(fullname, path)

        if spec is None:
            return None

        if spec.origin is None:
            return None

        if not spec.origin.endswith('.py'):
            return None

        if not self._rewrites(Path(spec.origin)):
            return None

        spec.loader = _Loader(fullname, spec.origin, self.root, self.held)

        return spec


class _Loader(importlib.machinery.SourceFileLoader):
    def __init__(self, fullname: str, path: str, root: Path, held: Callable[..., None]) -> None:
        assert len(fullname) > 0
        assert len(path) > 0
        assert root.is_absolute()
        assert callable(held)

        super().__init__(fullname, path)

        self.held = held
        self.records: list[Record] = []
        self.root = root

    def exec_module(self, module: ModuleType) -> None:
        assert module.__name__ == self.name

        self.records = []

        module.__dict__[HELD] = self.held
        module.__dict__[RECORDS] = self.records

        super().exec_module(module)

    def get_code(self, fullname: str) -> CodeType:
        assert fullname == self.name

        path = Path(self.get_filename(fullname))
        tree = ast.parse(self.get_data(str(path)), filename=str(path))
        rewritten, found = held_rewrite(tree, fullname, self.root, path)

        self.records.extend(found)

        return self.source_to_code(rewritten, str(path))


def _call_message(call: ast.Call, location: str) -> Property | None:
    assert isinstance(call, ast.Call)
    assert len(location) > 0

    function = call.func

    if not isinstance(function, ast.Name):
        return None

    if function.id not in CALLS:
        return None

    kind, position = CALLS[function.id]
    argument = call.args[position] if len(call.args) > position else None

    for keyword in call.keywords:
        if keyword.arg == 'message':
            argument = keyword.value

    if argument is None:
        return None

    text = _constant(argument)

    if text is None:
        message = (
            f'{location} names its {function.id} with {ast.unparse(argument)}; '
            'a property name is fixed text'
        )

        raise RewriteError(message)

    return Property(kind, property_message(text, location))


def _children(
    statements: list[Any],
    scope: _Scope,
    root: Path,
    path: Path,
    found: list[Record],
) -> list[tuple[ast.AST, _Scope]]:
    assert isinstance(statements, list)
    assert isinstance(scope, _Scope)
    assert root.is_absolute()
    assert path.is_absolute()
    assert isinstance(found, list)

    children: list[tuple[ast.AST, _Scope]] = []

    for index, child in enumerate(statements):
        if isinstance(child, ast.Assert):
            location = _location(path, root, child.lineno)
            replaced, named = _held(child, location)
            statements[index] = replaced

            _record(found, named, scope, child.lineno)
            children.append((child.test, scope))
        elif isinstance(child, ast.AST):
            children.append((child, scope))
        else:
            continue

    return children


def _constant(node: ast.expr) -> str | None:
    assert isinstance(node, ast.expr)

    if not isinstance(node, ast.Constant):
        return None

    if not isinstance(node.value, str):
        return None

    return node.value


def _held(statement: ast.Assert, location: str) -> tuple[ast.Expr, Property]:
    assert isinstance(statement, ast.Assert)
    assert len(location) > 0

    text = ast.unparse(statement.test) if statement.msg is None else _constant(statement.msg)

    if text is None:
        assert statement.msg is not None

        message = (
            f'{location} names its assert with {ast.unparse(statement.msg)}; a property name '
            'is fixed text, and the failing values are attached to the report'
        )

        raise RewriteError(message)

    name = property_message(text, location)

    call = ast.Call(
        func=ast.Name(id=HELD, ctx=ast.Load()),
        args=[statement.test, ast.Constant(value=name), ast.Constant(value=location)],
        keywords=[],
    )

    expression = ast.copy_location(ast.Expr(value=call), statement)

    return ast.fix_missing_locations(expression), Property(Kind.ALWAYS, name)


def _imported(node: ast.AST) -> list[str]:
    assert isinstance(node, ast.AST)

    if isinstance(node, ast.Import):
        return [alias.name.split('.')[0] for alias in node.names]

    if not isinstance(node, ast.ImportFrom):
        return []

    if node.level > 0:
        return []

    return [(node.module or '').split('.')[0]]


def _imports(tree: ast.Module, module: str) -> bool:
    assert isinstance(tree, ast.Module)
    assert len(module) > 0

    return any(module in _imported(node) for node in ast.walk(tree))


def _imports_at_runtime(tree: ast.Module, module: str) -> bool:
    assert isinstance(tree, ast.Module)
    assert len(module) > 0

    typing_only = set()

    for node in ast.walk(tree):
        if not isinstance(node, ast.If):
            continue

        if ast.unparse(node.test).split('.')[-1] != 'TYPE_CHECKING':
            continue

        typing_only.update(id(child) for statement in node.body for child in ast.walk(statement))

    return any(module in _imported(node) for node in ast.walk(tree) if id(node) not in typing_only)


def _location(path: Path, root: Path, line: int) -> str:
    assert path.is_absolute()
    assert root.is_absolute()
    assert line > 0

    return f'{_shown(path, root)}:{line}'


def _record(found: list[Record], named: Property, scope: _Scope, line: int) -> None:
    assert isinstance(found, list)
    assert isinstance(named, Property)
    assert isinstance(scope, _Scope)
    assert line > 0

    if len(found) == RECORDS_MAX:
        message = f'{scope.module} names more than {RECORDS_MAX} properties'
        raise RewriteError(message)

    record = Record(
        function=scope.function,
        line=line,
        module=scope.module,
        owner=scope.owner,
        property=named,
    )

    found.append(record)


def _scope(node: ast.AST, scope: _Scope) -> _Scope:
    assert isinstance(node, ast.AST)
    assert isinstance(scope, _Scope)

    if isinstance(node, ast.ClassDef):
        owner = f'{scope.owner}.{node.name}' if scope.owner else node.name

        return _Scope(function='', module=scope.module, owner=owner)

    if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
        return scope

    if scope.function:
        return scope

    return _Scope(function=node.name, module=scope.module, owner=scope.owner)


def _shown(path: Path, root: Path) -> str:
    assert path.is_absolute()
    assert root.is_absolute()

    shown = path.relative_to(root) if path.is_relative_to(root) else path

    return shown.as_posix()


def held_rewrite(
    tree: ast.Module,
    module: str,
    root: Path,
    path: Path,
) -> tuple[ast.Module, list[Record]]:
    assert isinstance(tree, ast.Module)
    assert len(module) > 0
    assert root.is_absolute()
    assert path.is_absolute()

    if _imports_at_runtime(tree, 'random'):
        message = (
            f'{_shown(path, root)} imports random, which the shrinker cannot drive; use self.random'
        )

        raise RewriteError(message)

    found: list[Record] = []
    stack: list[tuple[ast.AST, _Scope]] = [(tree, _Scope(function='', module=module, owner=''))]

    for _ in range(NODES_MAX):
        if not stack:
            return tree, sorted(found, key=lambda record: record.line)

        node, outer = stack.pop()
        scope = _scope(node, outer)

        if isinstance(node, ast.Call):
            named = _call_message(node, _location(path, root, node.lineno))

            if named is not None:
                _record(found, named, scope, node.lineno)

        for _field, value in ast.iter_fields(node):
            if isinstance(value, list):
                stack.extend(_children(value, scope, root, path, found))
            elif isinstance(value, ast.AST):
                stack.append((value, scope))
            else:
                continue

    message = f'{path} holds more than {NODES_MAX} syntax nodes'
    raise RewriteError(message)


def install(root: Path, held: Callable[..., None]) -> None:
    assert root.is_absolute()
    assert callable(held)

    for finder in sys.meta_path:
        if not isinstance(finder, _Finder):
            continue

        if finder.root == root:
            return

    sys.meta_path.insert(0, _Finder(root, held))


def records() -> list[Record]:
    found = []

    for module in list(sys.modules.values()):
        namespace = getattr(module, '__dict__', {})

        found.extend(namespace.get(RECORDS, []))

    return found


def rewritten(module: ModuleType) -> bool:
    assert len(module.__name__) > 0

    return HELD in module.__dict__
