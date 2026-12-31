from __future__ import annotations

import pytest

from pathlib import Path

from django.core.management.base import CommandError

from celeste_django import Simulation, rule
from celeste_django.management.commands.simulate import _cache_lock, _run_clear, _selected
from celeste_django.simulation import scenario_build


class Catalogue(Simulation):
    @rule
    def browse(self) -> None:
        return None


class Checkout(Simulation):
    @rule
    def pay(self) -> None:
        return None


def test_a_run_clears_the_last_report_and_transcripts_but_keeps_the_reproducers(
    tmp_path: Path,
) -> None:
    assert tmp_path.is_dir()

    names = (
        'celeste.log',
        'celeste.zon',
        'report.json',
        'shrunk.4.zon',
        'transcript.4',
        'transcript.4.shrunk',
    )

    for name in names:
        (tmp_path / name).write_text('stale\n')

    _run_clear(tmp_path)
    _run_clear(tmp_path / 'absent')

    assert sorted(path.name for path in tmp_path.iterdir()) == ['celeste.zon', 'shrunk.4.zon']


def test_a_second_run_on_the_same_project_cache_is_refused_while_the_first_holds_it(
    tmp_path: Path,
) -> None:
    assert tmp_path.is_dir()

    path = tmp_path / 'lock'

    with path.open('w') as first:
        _cache_lock(first, tmp_path)

        with path.open('w') as second, pytest.raises(CommandError, match='another simulate run'):
            _cache_lock(second, tmp_path)

    with path.open('w') as third:
        _cache_lock(third, tmp_path)


def test_every_scenario_runs_unless_one_is_named_and_a_replay_needs_its_scenario() -> None:
    scenarios = [scenario_build(Catalogue), scenario_build(Checkout)]
    replay = Path('/cache/run/Checkout/shrunk.4.zon')

    assert _selected(scenarios, '', replay=None) == scenarios
    assert _selected(scenarios, 'Checkout', replay=replay) == [scenarios[1]]
    assert _selected(scenarios[:1], '', replay=replay) == scenarios[:1]

    with pytest.raises(CommandError, match='--replay belongs to one scenario'):
        _selected(scenarios, '', replay=replay)

    with pytest.raises(CommandError, match="no scenario 'Cart'"):
        _selected(scenarios, 'Cart', replay=None)
