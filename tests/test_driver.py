from __future__ import annotations

import sys
import threading
import time
import uuid

import pytest

from typing_extensions import TYPE_CHECKING

from celeste import Kind, Property
from django.db import connection
from django.test import override_settings

from celeste_django import Simulation, driver, rule
from celeste_django.catalog import catalog_dumps
from celeste_django.driver import (
    ABANDONED,
    CONFIRMED,
    DONE,
    RECOVERED,
    VALID,
    Tally,
    _eventually_run,
    _properties,
    _step,
    _threads_join,
    check,
    identifier,
)
from celeste_django.simulation import discover, scenario_build, scenario_find
from tests.models_app.models import Order, Product

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from celeste_django.simulation import Scenario


ORDER = uuid.UUID('7f1d2c3b-4a5e-4f60-8b71-92a3b4c5d6e7')

SHOP = """from celeste_django import Simulation, eventually, invariant, rule


def priced(price):
    assert price > 0, 'a price is positive'

    return price


class Shop(Simulation):
    @rule
    def browse(self):
        assert priced(3) == 3, 'a browsed price is unchanged'

    @rule
    def overcharge(self):
        assert priced(-1) > 0, 'a charge is never negative'

    @eventually
    def receipts_arrive(self):
        assert True, 'each paid order has a receipt'

    @eventually(seconds=1)
    def queue_drains(self):
        assert False, 'the queue is empty'

    @invariant
    def stock_holds(self):
        assert True, 'stock is never negative'


class Warehouse(Simulation):
    @rule
    def count(self):
        assert True, 'a count is taken'
"""


def _product_clean_broken(product: Product) -> None:
    assert isinstance(product, Product)

    message = f'{product} has no manager to normalize its fields'
    raise AttributeError(message)


def _products_only() -> list[type[Product]]:
    return [Product]


def _released_wait(released: threading.Event) -> None:
    assert isinstance(released, threading.Event)

    released.wait()


class Store(Simulation):
    @rule(creates=Order)
    def place_order(self) -> uuid.UUID:
        return ORDER

    @rule
    def browse_catalogue(self) -> None:
        message = 'the catalogue is gone'
        raise LookupError(message)


def _shop(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str) -> Scenario:
    assert isinstance(monkeypatch, pytest.MonkeyPatch)
    assert tmp_path.is_dir()
    assert name.isidentifier()

    (tmp_path / f'{name}.py').write_text(SHOP)
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, name, raising=False)
    monkeypatch.setattr(driver.time, 'sleep', lambda _seconds: None)

    with override_settings(CELESTE_DJANGO_SIMULATION=name):
        scenarios = discover(tmp_path)

    return scenario_find(scenarios, 'Shop')


def test_a_confirmed_rule_acknowledges_the_row_it_created(lines: list[str]) -> None:
    assert lines == []

    scenario = scenario_build(Store)
    tally = Tally()

    _step(scenario.rules[0], tally, {})

    assert lines == [
        'CELESTE STEP Store.place_order',
        'CELESTE SOMETIMES Store.place_order succeeds',
        f'CELESTE ACK {identifier(Order, ORDER)}',
    ]
    assert tally.counts == {DONE: 1, CONFIRMED: 1}


def test_a_rule_that_raises_is_abandoned_and_noted(lines: list[str]) -> None:
    assert lines == []

    scenario = scenario_build(Store)
    tally = Tally()

    _step(scenario.rules[1], tally, {})

    assert lines == [
        'CELESTE STEP Store.browse_catalogue',
        'CELESTE NOTE rule Store.browse_catalogue raised LookupError: the catalogue is gone',
    ]
    assert tally.counts == {ABANDONED: 1}


def test_a_rule_that_fails_an_assert_reports_it_and_is_abandoned_without_a_note(
    lines: list[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    assert lines == []
    assert isinstance(monkeypatch, pytest.MonkeyPatch)
    assert tmp_path.is_dir()

    scenario = _shop(monkeypatch, tmp_path, 'celeste_driver_overcharge')
    tally = Tally()

    _step(scenario.rules[1], tally, {})

    assert lines == [
        'CELESTE STEP Shop.overcharge',
        'CELESTE ALWAYS FAIL a price is positive | {"at": "celeste_driver_overcharge.py:5"}',
    ]
    assert tally.counts == {ABANDONED: 1}


def test_a_serial_rule_holds_its_lock_while_it_runs(lines: list[str]) -> None:
    assert lines == []

    lock = threading.Lock()
    held: list[bool] = []

    class Stocktake(Simulation):
        @rule(serial=True)
        def count(self) -> None:
            held.append(lock.locked())

    scenario = scenario_build(Stocktake)

    _step(scenario.rules[0], Tally(), {'Stocktake.count': lock})

    assert held == [True]
    assert not lock.locked()


def test_a_stalled_rule_thread_is_noted_with_the_frames_it_waits_in(lines: list[str]) -> None:
    assert lines == []

    released = threading.Event()
    finished = threading.Thread(target=int, name='finished')
    stalled = threading.Thread(target=_released_wait, args=(released,), name='stalled')
    timer = threading.Timer(1, released.set)

    finished.start()
    stalled.start()
    timer.start()

    _threads_join([finished, stalled], time.monotonic_ns() + 50_000_000)

    assert not finished.is_alive()
    assert not stalled.is_alive()
    assert len(lines) == 1
    assert lines[0].startswith(
        'CELESTE NOTE rule thread stalled is still running past the workload'
    )
    assert 'test_driver.py:' in lines[0]
    assert '_released_wait' in lines[0]
    assert ' wait < ' in lines[0]


def test_the_identifier_is_stable_across_the_primary_key_representations() -> None:
    assert identifier(Order, ORDER) == identifier(Order, str(ORDER))
    assert identifier(Order, ORDER) != identifier(Order, uuid.uuid5(ORDER, 'other'))


def test_the_eventually_phase_reports_only_the_last_attempt_then_one_recovery_verdict(
    lines: list[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    assert lines == []
    assert isinstance(monkeypatch, pytest.MonkeyPatch)
    assert tmp_path.is_dir()

    scenario = _shop(monkeypatch, tmp_path, 'celeste_driver_eventually')

    _eventually_run(scenario)

    assert lines == [
        'CELESTE ALWAYS PASS each paid order has a receipt',
        'CELESTE ALWAYS PASS Shop.receipts_arrive',
        'CELESTE ALWAYS FAIL the queue is empty | {"at": "celeste_driver_eventually.py:25"}',
        'CELESTE ALWAYS FAIL Shop.queue_drains | "PropertyError: the queue is empty"',
        'CELESTE ALWAYS PASS a price is positive',
        'CELESTE ALWAYS PASS a browsed price is unchanged',
        'CELESTE ALWAYS FAIL a price is positive | {"at": "celeste_driver_eventually.py:5"}',
        (
            f'CELESTE ALWAYS FAIL {RECOVERED} | '
            '["Shop.queue_drains never held", "Shop.overcharge raised PropertyError"]'
        ),
        'CELESTE EVENTUALLY FAIL',
    ]


def test_the_eventually_phase_passes_when_every_check_holds_and_every_rule_succeeds(
    lines: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert lines == []
    assert isinstance(monkeypatch, pytest.MonkeyPatch)

    monkeypatch.setattr(driver.time, 'sleep', lambda _seconds: None)

    class Queue(Simulation):
        @rule
        def browse(self) -> None:
            return None

    _eventually_run(scenario_build(Queue))

    assert lines == [
        f'CELESTE ALWAYS PASS {RECOVERED}',
        'CELESTE EVENTUALLY PASS',
    ]


def test_a_rule_that_recovers_within_the_eventually_window_passes_recovery(
    lines: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert lines == []
    assert isinstance(monkeypatch, pytest.MonkeyPatch)

    attempts: list[int] = []

    class Catalogue(Simulation):
        @rule
        def browse(self) -> None:
            attempts.append(len(attempts))

            if len(attempts) < 3:
                message = 'restarting'
                raise ConnectionError(message)

    monkeypatch.setenv('CELESTE_EVENTUALLY_NS', '10000000000')
    monkeypatch.setattr(driver.time, 'sleep', lambda _seconds: None)

    _eventually_run(scenario_build(Catalogue))

    assert attempts == [0, 1, 2]
    assert lines == [
        f'CELESTE ALWAYS PASS {RECOVERED}',
        'CELESTE EVENTUALLY PASS',
    ]


def test_the_declared_properties_name_every_line_the_scenario_can_report(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    assert isinstance(monkeypatch, pytest.MonkeyPatch)
    assert tmp_path.is_dir()

    scenario = _shop(monkeypatch, tmp_path, 'celeste_driver_declared')

    assert _properties(scenario, phase=False) == [
        Property(Kind.ALWAYS, 'Shop.stock_holds'),
        Property(Kind.ALWAYS, VALID),
        Property(Kind.SOMETIMES, 'Shop.browse succeeds'),
        Property(Kind.SOMETIMES, 'Shop.overcharge succeeds'),
        Property(Kind.ALWAYS, 'a price is positive'),
        Property(Kind.ALWAYS, 'a browsed price is unchanged'),
        Property(Kind.ALWAYS, 'a charge is never negative'),
        Property(Kind.ALWAYS, 'stock is never negative'),
    ]

    assert _properties(scenario, phase=True) == [
        Property(Kind.ALWAYS, 'Shop.stock_holds'),
        Property(Kind.ALWAYS, VALID),
        Property(Kind.SOMETIMES, 'Shop.browse succeeds'),
        Property(Kind.SOMETIMES, 'Shop.overcharge succeeds'),
        Property(Kind.ALWAYS, 'Shop.receipts_arrive'),
        Property(Kind.ALWAYS, 'Shop.queue_drains'),
        Property(Kind.ALWAYS, RECOVERED),
        Property(Kind.ALWAYS, 'a price is positive'),
        Property(Kind.ALWAYS, 'a browsed price is unchanged'),
        Property(Kind.ALWAYS, 'a charge is never negative'),
        Property(Kind.ALWAYS, 'each paid order has a receipt'),
        Property(Kind.ALWAYS, 'the queue is empty'),
        Property(Kind.ALWAYS, 'stock is never negative'),
    ]


def test_the_catalogued_properties_join_the_declared_ones_once(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    assert isinstance(monkeypatch, pytest.MonkeyPatch)
    assert tmp_path.is_dir()

    path = tmp_path / 'catalog.json'

    catalogued = [
        Property(Kind.ALWAYS, VALID),
        Property(Kind.REACHABLE, 'a refund is issued'),
    ]

    path.write_text(catalog_dumps(catalogued))
    monkeypatch.setenv('CELESTE_DJANGO_CATALOG', str(path))

    assert _properties(scenario_build(Store), phase=False) == [
        Property(Kind.ALWAYS, VALID),
        Property(Kind.SOMETIMES, 'Store.place_order succeeds'),
        Property(Kind.SOMETIMES, 'Store.browse_catalogue succeeds'),
        Property(Kind.REACHABLE, 'a refund is issued'),
    ]


@pytest.fixture
def product_table() -> Iterator[None]:
    with connection.schema_editor() as editor:
        editor.create_model(Product)

    yield

    with connection.schema_editor() as editor:
        editor.delete_model(Product)


def test_the_check_boot_reports_each_invariant_by_its_method(
    lines: list[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    assert lines == []
    assert isinstance(monkeypatch, pytest.MonkeyPatch)
    assert tmp_path.is_dir()

    scenario = _shop(monkeypatch, tmp_path, 'celeste_driver_check')

    check(scenario)

    assert lines == [
        'CELESTE NOTE the check boot reached the driver',
        'CELESTE ALWAYS PASS stock is never negative',
        'CELESTE ALWAYS PASS Shop.stock_holds',
        f'CELESTE ALWAYS PASS {VALID}',
        'CELESTE CHECK DONE',
    ]


@pytest.mark.usefixtures('product_table')
def test_the_check_boot_reports_a_row_whose_validation_raises_and_still_finishes(
    lines: list[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    assert lines == []
    assert isinstance(monkeypatch, pytest.MonkeyPatch)
    assert tmp_path.is_dir()

    scenario = _shop(monkeypatch, tmp_path, 'celeste_driver_check_raises')
    product = Product.objects.create(stock=1)

    monkeypatch.setattr(Product, 'clean', _product_clean_broken)
    monkeypatch.setattr(driver, '_project_models', _products_only)

    check(scenario)

    failure = f'AttributeError: product {product.pk} has no manager to normalize its fields'

    assert lines == [
        'CELESTE NOTE the check boot reached the driver',
        'CELESTE ALWAYS PASS stock is never negative',
        'CELESTE ALWAYS PASS Shop.stock_holds',
        f'CELESTE ALWAYS FAIL {VALID} | ["models_app.Product {product.pk}: {failure}"]',
        'CELESTE CHECK DONE',
    ]
