from __future__ import annotations

import pytest

from typing_extensions import TYPE_CHECKING

from celeste import Kind, Property

from celeste_django.catalog import CatalogError, catalog, catalog_dumps, catalog_loads

if TYPE_CHECKING:
    from pathlib import Path


SOURCE = """import celeste

from celeste import always


def place(order, total):
    celeste.always(order.total >= 0, 'an order total is never negative')
    celeste.sometimes(order.paid, message='an order is   paid')
    celeste.reachable('a refund | is issued')
    celeste.unreachable('a  charge is taken twice', details={'order': 1})
    celeste.maximize('the basket size', len(order.items))
    celeste.always(total, f'a computed {total}')
    celeste.always(total, 'an order total is never negative')
    always(total, 'an imported call is not catalogued')
    log.always(total, 'a logger is not celeste')
"""


def test_a_literal_message_of_each_kind_is_catalogued_once_and_cleaned(tmp_path: Path) -> None:
    assert tmp_path.is_dir()

    path = tmp_path / 'orders.py'
    path.write_text(SOURCE)

    assert catalog([path]) == [
        Property(Kind.ALWAYS, 'an order total is never negative'),
        Property(Kind.SOMETIMES, 'an order is paid'),
        Property(Kind.REACHABLE, 'a refund / is issued'),
        Property(Kind.UNREACHABLE, 'a charge is taken twice'),
        Property(Kind.MAXIMIZE, 'the basket size'),
    ]


def test_a_message_with_no_words_is_refused_with_its_location(tmp_path: Path) -> None:
    assert tmp_path.is_dir()

    path = tmp_path / 'views.py'
    path.write_text("import celeste\n\nceleste.reachable('   ')\n")

    with pytest.raises(CatalogError, match=r'views\.py:3'):
        catalog([path])


def test_a_catalog_survives_its_round_trip_and_a_file_that_never_parses_is_skipped(
    tmp_path: Path,
) -> None:
    assert tmp_path.is_dir()

    path = tmp_path / 'orders.py'
    broken = tmp_path / 'broken.py'
    notes = tmp_path / 'notes.txt'

    path.write_text(SOURCE)
    broken.write_text("import celeste\n\ndef (:\n    celeste.reachable('never seen')\n")
    notes.write_text("celeste.reachable('not python')\n")

    properties = catalog([broken, notes, path])

    assert len(properties) == 5
    assert catalog_loads(catalog_dumps(properties)) == properties

    with pytest.raises(CatalogError, match='JSON list'):
        catalog_loads('{}')
