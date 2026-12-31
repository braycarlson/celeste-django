from __future__ import annotations


import celeste
import pytest

from importlib import import_module

from typing_extensions import TYPE_CHECKING, Any

from django.test import override_settings

from celeste_django import Part, Simulation, eventually, invariant, rule, setup
from celeste_django.simulation import (
    Mode,
    Random,
    SimulationError,
    discover,
    running,
    scenario_build,
    scenario_find,
)
from tests.models_app.models import Order, Product

if TYPE_CHECKING:
    from pathlib import Path


PROBE = (
    'from celeste_django import Simulation, rule\n'
    '\n'
    '\n'
    'class Catalogue(Simulation):\n'
    '    @rule\n'
    '    def browse(self):\n'
    "        assert True, 'the catalogue opens'\n"
)
WORD_TOP = 60


class Vendor(Part):
    name: str
    prefix: str = 'SKU'

    @setup
    def account(self) -> None:
        return None


class Stall(Part):
    vendor: Vendor
    key: str

    @rule
    def browse(self) -> None:
        return None

    @rule(creates=Order)
    def order(self) -> str:
        return 'id'


NORTH = Vendor('north')
SOUTH = Vendor('south', prefix='STH')


class Shop(Simulation):
    @eventually(seconds=30)
    def paid_orders_get_receipts(self) -> None:
        return None

    @rule
    def browse_catalogue(self) -> None:
        return None

    @setup
    def catalogue(self) -> None:
        return None

    @rule(creates=Product)
    def restock(self) -> int:
        return 1

    @invariant
    def stock_never_negative(self) -> None:
        return None


class Bazaar(Simulation):
    parts = (NORTH, SOUTH, Stall(vendor=NORTH, key='n'), Stall(vendor=SOUTH, key='s'))

    @setup
    def market(self) -> None:
        return None


def _words(monkeypatch: pytest.MonkeyPatch, words: list[int]) -> None:
    assert isinstance(monkeypatch, pytest.MonkeyPatch)
    assert all(0 <= word < 1 << 64 for word in words)

    stream = iter(words)

    monkeypatch.setattr(celeste, 'random', lambda: next(stream))


def test_a_scenario_collects_its_methods_under_report_names() -> None:
    scenario = scenario_build(Shop)

    assert scenario.name == 'Shop'
    assert [method.name for method in scenario.rules] == ['Shop.browse_catalogue', 'Shop.restock']
    assert [method.name for method in scenario.setups] == ['Shop.catalogue']
    assert [method.name for method in scenario.invariants] == ['Shop.stock_never_negative']
    assert [method.name for method in scenario.eventually] == ['Shop.paid_orders_get_receipts']
    assert scenario.creates() == [Product]
    assert scenario.recovery_seconds() == 30
    assert scenario.rules[1].call() == 1


def test_parts_join_the_scenario_in_list_order_under_their_first_field() -> None:
    scenario = scenario_build(Bazaar)

    assert [method.name for method in scenario.setups] == [
        'Vendor(north).account',
        'Vendor(south).account',
        'Bazaar.market',
    ]

    assert [method.name for method in scenario.rules] == [
        'Stall(north).browse',
        'Stall(north).order',
        'Stall(south).browse',
        'Stall(south).order',
    ]

    assert scenario.creates() == [Order]
    assert scenario.recovery_seconds() == 10
    assert scenario.owners == (Vendor, Vendor, Stall, Stall, Bazaar)


def test_each_scenario_misuse_is_refused_when_the_class_is_defined() -> None:
    with pytest.raises(SimulationError, match='Empty declares no rule'):

        class Empty(Simulation):
            @setup
            def catalogue(self) -> None:
                return None

    untyped_rule: Any = rule

    with pytest.raises(SimulationError, match=r'Wide\.browse takes only self'):

        class Wide(Simulation):
            @untyped_rule
            def browse(self, client: object) -> None:
                _ = client

    with pytest.raises(SimulationError, match='Bigger subclasses Shop; move the shared rules'):

        class Bigger(Shop):
            pass

    with pytest.raises(SimulationError, match='twice'):

        class Twice(Simulation):
            parts = (NORTH, NORTH, Stall(vendor=NORTH, key='n'))

    with pytest.raises(SimulationError, match=r"needs Vendor\(name='south'.*earlier in Early"):

        class Early(Simulation):
            parts = (Stall(vendor=SOUTH, key='s'), SOUTH)

    with pytest.raises(SimulationError, match='reported as Vendor'):

        class Twins(Simulation):
            parts = (NORTH, Vendor('north', prefix='NTH'), Stall(vendor=NORTH, key='n'))

    not_a_part: Any = Shop()

    with pytest.raises(SimulationError, match='which is not a Part'):

        class Loose(Simulation):
            parts = (not_a_part,)


def test_each_part_and_decorator_misuse_is_refused_where_it_is_written() -> None:
    not_a_model: Any = dict

    with pytest.raises(SimulationError, match='not a Django model'):
        rule(creates=not_a_model)

    with pytest.raises(SimulationError, match='waits 1 to 600 seconds, not 0'):
        eventually(seconds=0)

    with pytest.raises(SimulationError, match='Branch extends a part'):

        class Branch(Stall):
            pass

    with pytest.raises(SimulationError, match='two celeste-django decorators'):

        class Doubled(Simulation):
            @rule
            @invariant
            def browse(self) -> None:
                return None


def test_state_on_self_and_the_wrong_phase_for_client_or_random_are_refused() -> None:
    shop = Shop()

    with running('Shop.catalogue', Mode.SETUP, None), pytest.raises(SimulationError) as raised:
        shop.vendor = 'north'

    assert str(raised.value) == (
        'Shop.catalogue sets self.vendor; state lives in the database, '
        'so use a class constant and a lookup'
    )

    with (
        running('Shop.catalogue', Mode.SETUP, None),
        pytest.raises(SimulationError, match=r'reads self\.random, but setup runs once'),
    ):
        _ = shop.random

    with (
        running('Shop.browse_catalogue', Mode.LIVE, None),
        pytest.raises(SimulationError, match=r'Shop\.browse_catalogue reads self\.client'),
    ):
        _ = shop.client

    vendor: Any = NORTH

    with pytest.raises(SimulationError, match=r'Vendor sets self\.name'):
        vendor.name = 'south'


def test_the_random_draws_map_the_word_stream_like_the_standard_library(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert isinstance(monkeypatch, pytest.MonkeyPatch)

    words = [0, 0, 0, (5 << WORD_TOP) | 7, (12 << WORD_TOP) | 1, 3 << WORD_TOP]

    _words(monkeypatch, words)

    draws = Random()
    options = list(range(8))

    drawn = [
        draws.choice(options),
        draws.randint(3, 9),
        draws.random(),
        draws.choice(options),
        draws.choice(options),
    ]

    assert drawn == [0, 3, 0.0, 5, 3]

    _words(monkeypatch, [index << WORD_TOP for index in (2, 2, 6, 1, 0, 15, 4)])

    sampled = draws.sample(options, 4)

    assert len(set(sampled)) == 4
    assert set(sampled) <= set(options)


def test_discover_imports_the_setting_module_and_returns_its_scenarios(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    assert isinstance(monkeypatch, pytest.MonkeyPatch)
    assert tmp_path.is_dir()

    with pytest.raises(SimulationError, match='CELESTE_DJANGO_SIMULATION must name'):
        discover(tmp_path / 'settings')

    with (
        override_settings(CELESTE_DJANGO_SIMULATION=['simulation']),
        pytest.raises(SimulationError, match='must be a dotted module path'),
    ):
        discover(tmp_path / 'settings')

    with (
        override_settings(CELESTE_DJANGO_SIMULATION='tests.models_app.models'),
        pytest.raises(SimulationError, match=r'tests\.models_app\.models defines no scenario'),
    ):
        discover(tmp_path / 'settings')

    early = tmp_path / 'early'
    late = tmp_path / 'late'

    early.mkdir()
    late.mkdir()
    (early / 'celeste_discover_early.py').write_text(PROBE)
    (late / 'celeste_discover_probe.py').write_text(PROBE)
    monkeypatch.syspath_prepend(str(early))
    monkeypatch.syspath_prepend(str(late))
    import_module('celeste_discover_early')

    with (
        override_settings(CELESTE_DJANGO_SIMULATION='celeste_discover_early'),
        pytest.raises(SimulationError, match='imported before celeste-django could rewrite'),
    ):
        discover(early)

    with override_settings(CELESTE_DJANGO_SIMULATION='celeste_discover_probe'):
        scenarios = discover(late)

    assert [scenario.name for scenario in scenarios] == ['Catalogue']
    assert scenario_find(scenarios, 'Catalogue') is scenarios[0]

    with pytest.raises(SimulationError, match="no scenario 'Shop'; the simulation module defines"):
        scenario_find(scenarios, 'Shop')
