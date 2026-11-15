from __future__ import annotations

import ast
import json

from types import MappingProxyType

from typing_extensions import TYPE_CHECKING

from celeste import Kind, Property
from celeste.console import MESSAGE_BYTES_MAX, clean

if TYPE_CHECKING:
    from pathlib import Path


CALLS = MappingProxyType(
    {
        'always': (Kind.ALWAYS, 1),
        'maximize': (Kind.MAXIMIZE, 0),
        'reachable': (Kind.REACHABLE, 0),
        'sometimes': (Kind.SOMETIMES, 1),
        'unreachable': (Kind.UNREACHABLE, 0),
    }
)
PROPERTIES_MAX = 128
SOURCE_BYTES_MAX = 4 << 20


class CatalogError(ValueError):
    pass


def _argument(call: ast.Call, position: int) -> ast.expr | None:
    assert isinstance(call, ast.Call)
    assert position in (0, 1)

    if len(call.args) > position:
        return call.args[position]

    for keyword in call.keywords:
        if keyword.arg == 'message':
            return keyword.value

    return None


def _call(node: ast.AST) -> tuple[Kind, int] | None:
    assert isinstance(node, ast.AST)

    if not isinstance(node, ast.Call):
        return None

    function = node.func

    if not isinstance(function, ast.Attribute):
        return None

    if not isinstance(function.value, ast.Name):
        return None

    if function.value.id != 'celeste':
        return None

    return CALLS.get(function.attr)


def _property(node: ast.AST, path: Path) -> Property | None:
    assert isinstance(node, ast.AST)
    assert path.is_absolute()

    called = _call(node)

    if called is None:
        return None

    assert isinstance(node, ast.Call)

    kind, position = called
    argument = _argument(node, position)

    if not isinstance(argument, ast.Constant):
        return None

    if not isinstance(argument.value, str):
        return None

    return Property(kind, property_message(argument.value, f'{path}:{node.lineno}'))


def catalog(paths: list[Path]) -> list[Property]:
    assert all(path.is_absolute() for path in paths)

    found: dict[Property, None] = {}

    for path in paths:
        if path.suffix != '.py':
            continue

        source = path.read_bytes()

        if len(source) > SOURCE_BYTES_MAX:
            continue

        try:
            tree = ast.parse(source, filename=str(path))
        except SyntaxError:
            continue

        for node in ast.walk(tree):
            declared = _property(node, path)

            if declared is not None:
                found[declared] = None

    if len(found) > PROPERTIES_MAX:
        message = f'the project names {len(found)} celeste properties, more than {PROPERTIES_MAX}'
        raise CatalogError(message)

    return list(found)


def catalog_dumps(properties: list[Property]) -> str:
    assert len(properties) <= PROPERTIES_MAX

    plain = [{'kind': entry.kind.value, 'message': entry.message} for entry in properties]

    return json.dumps(plain, indent=4) + '\n'


def catalog_loads(text: str) -> list[Property]:
    assert isinstance(text, str)

    plain = json.loads(text)

    if not isinstance(plain, list):
        message = 'a celeste-django catalog is a JSON list'
        raise CatalogError(message)

    if len(plain) > PROPERTIES_MAX:
        message = (
            f'a celeste-django catalog holds {len(plain)} properties, more than {PROPERTIES_MAX}'
        )

        raise CatalogError(message)

    return [Property(Kind(entry['kind']), entry['message']) for entry in plain]


def property_message(text: str, location: str) -> str:
    assert isinstance(text, str)
    assert len(location) > 0

    if not text.split():
        message = f'{location} names a celeste property with no words'
        raise CatalogError(message)

    cleaned = ' '.join(text.split()).replace('|', '/')

    if len(cleaned.encode()) > MESSAGE_BYTES_MAX:
        message = f'{location} names a celeste property longer than {MESSAGE_BYTES_MAX} bytes'
        raise CatalogError(message)

    return clean(cleaned)
