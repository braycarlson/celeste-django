from __future__ import annotations

import ast
import sys

import pytest

from importlib import import_module

from typing_extensions import TYPE_CHECKING

from celeste import Kind, Property

from celeste_django.client import Client
from celeste_django.rewrite import Record, RewriteError, held_rewrite, install, records, rewritten
from celeste_django.simulation import Mode, PropertyError, SimulationError, held, running

if TYPE_CHECKING:
    from pathlib import Path
    from types import ModuleType


SOURCE = """from celeste_django import Simulation, rule, sometimes


def total(values):
    assert len(values) < 100, 'a basket holds fewer than a hundred items'

    return sum(values)


class Basket(Simulation):
    @rule
    def add(self):
        assert total([1, 2]) == 3
        sometimes(True, 'a basket is added')


def checked(value):
    assert value >= 0, 'a value is never   negative'

    return value * 2
"""


def _module(
    monkeypatch: pytest.MonkeyPatch,
    directory: Path,
    name: str,
    *,
    hooked: bool,
) -> ModuleType:
    assert isinstance(monkeypatch, pytest.MonkeyPatch)
    assert not directory.exists()
    assert name.isidentifier()
    assert isinstance(hooked, bool)

    directory.mkdir()
    (directory / f'{name}.py').write_text(SOURCE)
    monkeypatch.syspath_prepend(str(directory))
    monkeypatch.delitem(sys.modules, name, raising=False)

    if hooked:
        install(directory, held)

    return import_module(name)


def _refusal(tmp_path: Path, source: str) -> str:
    assert tmp_path.is_dir()
    assert len(source) > 0

    with pytest.raises(RewriteError) as raised:
        held_rewrite(ast.parse(source), 'refused', tmp_path, tmp_path / 'refused.py')

    return str(raised.value)


def test_a_rewritten_assert_reports_its_pass_once_and_its_failure_with_details(
    lines: list[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    assert lines == []
    assert isinstance(monkeypatch, pytest.MonkeyPatch)
    assert tmp_path.is_dir()

    module = _module(monkeypatch, tmp_path / 'hooked', 'celeste_rewrite_basket', hooked=True)

    assert rewritten(module)
    assert module.checked(2) == 4
    assert module.checked(3) == 6

    client = Client()
    client.last = {'request': 'GET /basket/', 'status': 200}

    with running('Basket.add', Mode.LIVE, client), pytest.raises(PropertyError):
        module.checked(-1)

    assert lines == [
        'CELESTE ALWAYS PASS a value is never negative',
        (
            'CELESTE ALWAYS FAIL a value is never negative | '
            '{"at": "celeste_rewrite_basket.py:18", "request": "GET /basket/", "status": 200}'
        ),
    ]


def test_a_rewritten_module_returns_what_the_plain_module_returns(
    lines: list[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    assert lines == []
    assert isinstance(monkeypatch, pytest.MonkeyPatch)
    assert tmp_path.is_dir()

    hooked = _module(monkeypatch, tmp_path / 'hooked', 'celeste_rewrite_hooked', hooked=True)
    plain = _module(monkeypatch, tmp_path / 'plain', 'celeste_rewrite_plain', hooked=False)

    assert rewritten(hooked)
    assert not rewritten(plain)

    for value in (0, 1, 7, 50):
        assert hooked.checked(value) == plain.checked(value)
        assert hooked.total([value, 1]) == plain.total([value, 1])

    with pytest.raises(AssertionError) as raised:
        plain.checked(-1)

    assert not isinstance(raised.value, PropertyError)


def test_each_property_the_module_names_is_recorded_with_its_class_and_function(
    lines: list[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    assert lines == []
    assert isinstance(monkeypatch, pytest.MonkeyPatch)
    assert tmp_path.is_dir()

    _module(monkeypatch, tmp_path / 'hooked', 'celeste_rewrite_records', hooked=True)

    found = [record for record in records() if record.module == 'celeste_rewrite_records']

    assert found == [
        Record(
            function='total',
            line=5,
            module='celeste_rewrite_records',
            owner='',
            property=Property(Kind.ALWAYS, 'a basket holds fewer than a hundred items'),
        ),
        Record(
            function='add',
            line=13,
            module='celeste_rewrite_records',
            owner='Basket',
            property=Property(Kind.ALWAYS, 'total([1, 2]) == 3'),
        ),
        Record(
            function='add',
            line=14,
            module='celeste_rewrite_records',
            owner='Basket',
            property=Property(Kind.SOMETIMES, 'a basket is added'),
        ),
        Record(
            function='checked',
            line=18,
            module='celeste_rewrite_records',
            owner='',
            property=Property(Kind.ALWAYS, 'a value is never negative'),
        ),
    ]


def test_a_name_that_is_not_fixed_text_or_an_import_of_random_is_refused(tmp_path: Path) -> None:
    assert tmp_path.is_dir()

    assert _refusal(tmp_path, "def f(x):\n    assert x, f'x is {x}'\n") == (
        "refused.py:2 names its assert with f'x is {x}'; a property name is fixed text, "
        'and the failing values are attached to the report'
    )

    assert _refusal(tmp_path, 'def f(x, name):\n    sometimes(x, name)\n') == (
        'refused.py:2 names its sometimes with name; a property name is fixed text'
    )

    assert _refusal(tmp_path, 'import random\n') == (
        'refused.py imports random, which the shrinker cannot drive; use self.random'
    )

    assert _refusal(tmp_path, 'from random import choice\n').startswith('refused.py imports')

    typed = 'from typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    from random import Random\n'
    rewritten_tree, found = held_rewrite(ast.parse(typed), 'typed', tmp_path, tmp_path / 'typed.py')

    assert ast.unparse(rewritten_tree) == ast.unparse(ast.parse(typed))
    assert found == []


def test_a_buffered_assert_waits_and_a_setup_assert_fails_the_boot(lines: list[str]) -> None:
    assert lines == []

    with running('Shop.queue_drains', Mode.BUFFERED, None) as reported:
        held(condition=True, name='the queue drains', location='shop.py:4')

        with pytest.raises(PropertyError):
            held(condition=False, name='no order waits', location='shop.py:5')

    assert lines == []
    assert [(entry.name, entry.held) for entry in reported] == [
        ('the queue drains', True),
        ('no order waits', False),
    ]

    with (
        running('Shop.catalogue', Mode.SETUP, None),
        pytest.raises(SimulationError, match=r"Shop\.catalogue failed its assert 'stock' at"),
    ):
        held(condition=False, name='stock', location='shop.py:9')

    with pytest.raises(AssertionError, match='asserts a function instead of its result'):
        held(condition=print, name='printed', location='shop.py:12')

    assert lines == []
