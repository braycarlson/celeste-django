from __future__ import annotations

import dataclasses
import json
import subprocess

import pytest

from pathlib import Path

from typing_extensions import Any

from celeste_host.artifacts import CHECKOUT
from celeste_host.configuration import Configuration, configuration_fields
from celeste_host.roster import Roster, Target
from celeste_host.zon import dumps

from celeste_django import Simulation, eventually, rule
from celeste_django.configuration import (
    EVENTUALLY_NS,
    TIME_LIMIT_NS,
    ConfigurationError,
    configuration,
)
from celeste_django.driver import identifier
from celeste_django.payload import PACKAGE
from celeste_django.project import (
    AMQP_BROKER,
    REDIS_BROKER,
    Project,
    ProjectError,
    Service,
    _broker,
)
from celeste_django.simulation import Scenario, scenario_build
from tests.models_app.models import Order, Product


BINARY = CHECKOUT / 'zig-out/bin/celeste'

PROJECT = Project(
    broker='',
    celery='',
    databases=('default',),
    name='shop',
    python='3.11',
    services=(Service.POSTGRES,),
    settings='shop.settings',
    source=Path('/srv/shop'),
    wsgi='shop.wsgi:application',
)


class Shop(Simulation):
    @rule
    def browse(self) -> None:
        return None


class Reaper(Simulation):
    @eventually(seconds=200)
    def runs_finish(self) -> None:
        return None

    @rule
    def queue(self) -> None:
        return None


def _project(**fields: Any) -> Project:
    return dataclasses.replace(PROJECT, **fields)


def _settings(
    project: Project,
    *,
    replay: Path | None = None,
    scenario: Scenario | None = None,
    seed: int = 1,
    seeds: int = 32,
) -> Configuration:
    assert len(project.name) > 0
    assert isinstance(replay, (Path, type(None)))
    assert isinstance(scenario, (Scenario, type(None)))
    assert isinstance(seed, int)
    assert isinstance(seeds, int)

    return configuration(
        project,
        scenario or scenario_build(Shop),
        directory=Path('/cache/run'),
        disk=Path('/cache/disk.ext4'),
        replay=replay,
        seed=seed,
        seeds=seeds,
    )


def test_the_scenario_rides_the_command_line_and_its_window_stretches_the_limit() -> None:
    plain = _settings(_project())
    reaping = _settings(_project(), scenario=scenario_build(Reaper))

    assert plain.cmdline.endswith(' celeste.scenario=Shop celeste.mode=run')
    assert plain.cmdline_reboot.endswith(' celeste.scenario=Shop celeste.mode=check')
    assert plain.eventually_ns == EVENTUALLY_NS
    assert plain.time_limit_ns == TIME_LIMIT_NS
    assert reaping.eventually_ns == 200 * 1_000_000_000
    assert reaping.time_limit_ns - reaping.eventually_ns == TIME_LIMIT_NS - EVENTUALLY_NS


def test_the_roster_names_only_what_the_project_runs() -> None:
    plain = _settings(_project()).fault_roster
    queuing = _project(celery='shop.celery', services=(Service.POSTGRES, Service.REDIS))
    queued = _settings(queuing).fault_roster

    assert plain == Roster(
        links=('postgres',),
        targets=(
            Target(name='gunicorn_worker'),
            Target(name='postgres_backend'),
            Target(name='postmaster', restart=True),
        ),
    )

    assert queued.links == ('postgres', 'redis')
    assert Target(name='celery_worker') in queued.targets
    assert Target(name='redis_server', restart=True) in queued.targets


def test_every_name_the_roster_can_hold_has_a_fault_rule_and_no_rule_goes_unnamed() -> None:
    services = (Service.POSTGRES, Service.RABBITMQ, Service.REDIS)
    roster = _settings(_project(celery='shop.celery', services=services)).fault_roster
    rules = json.loads((PACKAGE / 'guest' / 'harness' / 'faults.json').read_text())

    assert sorted(target.name for target in roster.targets) == sorted(rules['targets'])
    assert sorted(roster.links) == sorted(rules['links'])


def test_a_replay_runs_one_seed_from_the_reproducer() -> None:
    replayed = _settings(_project(), replay=Path('/cache/run/shrunk.17.zon'))

    assert replayed.reproducer == '/cache/run/shrunk.17.zon'
    assert replayed.seeds == 1
    assert replayed.shrink_output == ''
    assert _settings(_project()).reproducer == ''
    assert _settings(_project()).shrink_output == '/cache/run/shrunk'
    assert _settings(_project()).transcript_output == '/cache/run/transcript'


@pytest.mark.parametrize(('seed', 'seeds'), [(1, 0), (1, 4097), (-1, 32)])
def test_a_seed_count_or_a_seed_outside_the_bounds_is_refused(seed: int, seeds: int) -> None:
    assert isinstance(seed, int)
    assert isinstance(seeds, int)

    with pytest.raises(ConfigurationError):
        _settings(_project(), seed=seed, seeds=seeds)


def test_a_broker_maps_to_the_guest_service_and_an_unknown_one_is_refused() -> None:
    assert _broker('') == ('', None)
    assert _broker('redis://cache.internal:6379/4') == (REDIS_BROKER, Service.REDIS)
    assert _broker('amqp://user@mq//') == (AMQP_BROKER, Service.RABBITMQ)

    with pytest.raises(ProjectError, match='sqs'):
        _broker('sqs://queue')


def test_an_identifier_depends_on_the_model_and_the_key_not_on_its_spelling() -> None:
    key = '0b5e4c9a-7f3d-4e2a-9c1b-8d6f2a4e1c30'

    assert identifier(Order, key) == identifier(Order, key.upper())
    assert identifier(Product, 5) == identifier(Product, '5')
    assert identifier(Product, 5) != identifier(Product, 6)
    assert identifier(Product, 5) != identifier(Order, key)
    assert len(identifier(Product, 5)) == 36


@pytest.mark.skipif(not BINARY.is_file(), reason='needs a built celeste binary')
def test_celeste_accepts_the_generated_configuration_up_to_the_missing_kernel(
    tmp_path: Path,
) -> None:
    assert tmp_path.is_dir()

    project = _project(
        celery='shop.celery', services=(Service.POSTGRES, Service.RABBITMQ, Service.REDIS)
    )
    settings = dataclasses.replace(_settings(project), kernel='/nonexistent/vmlinux')
    path = tmp_path / 'celeste.zon'

    path.write_text(dumps(configuration_fields(settings)))

    completed = subprocess.run(
        [str(BINARY), str(path)],
        capture_output=True,
        check=False,
        text=True,
        timeout=60,
    )

    output = completed.stdout + completed.stderr

    assert 'FileNotFound' in output
    assert 'ConfigInvalid' not in output
    assert 'ParseZon' not in output
