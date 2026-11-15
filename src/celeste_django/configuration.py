from __future__ import annotations

from pathlib import Path

from typing_extensions import TYPE_CHECKING

from celeste_host.configuration import Configuration
from celeste_host.roster import Roster, Target

from celeste_django.driver import WORKLOAD_NS
from celeste_django.project import Service

if TYPE_CHECKING:
    from celeste_django.project import Project
    from celeste_django.simulation import Scenario


CMDLINE = 'console=ttyS0 reboot=k panic=1 pci=off root=/dev/vda rw init=/init loglevel=1'
EVENTUALLY_NS = 10_000_000_000
JITTER_NS_MAX = 300_000
MEMORY_MIB = 1536
RECOVERY_NS_MAX = 600_000_000_000
SECOND_NS = 1_000_000_000
REPLAY_MAX = 4
SEEDS_MAX = 4096
TIME_LIMIT_NS = 180_000_000_000


class ConfigurationError(ValueError):
    pass


def _roster(project: Project) -> Roster:
    assert Service.POSTGRES in project.services

    targets = [
        Target(name='gunicorn_worker'),
        Target(name='postgres_backend'),
        Target(name='postmaster', restart=True),
    ]

    links = ['postgres']

    if project.celery:
        targets.append(Target(name='celery_worker'))

    if Service.RABBITMQ in project.services:
        targets.append(Target(name='rabbitmq', restart=True))
        links.append('rabbitmq')

    if Service.REDIS in project.services:
        targets.append(Target(name='redis_server', restart=True))
        links.append('redis')

    return Roster(links=tuple(links), targets=tuple(targets))


def configuration(
    project: Project,
    scenario: Scenario,
    *,
    directory: Path,
    disk: Path,
    replay: Path | None,
    seed: int,
    seeds: int,
) -> Configuration:
    assert project.source.is_absolute()
    assert len(scenario.name) > 0
    assert directory.is_absolute()
    assert disk.is_absolute()
    assert isinstance(replay, (Path, type(None)))
    assert isinstance(seed, int)
    assert isinstance(seeds, int)

    recovery_ns = scenario.recovery_seconds() * SECOND_NS

    if not EVENTUALLY_NS <= recovery_ns <= RECOVERY_NS_MAX:
        message = (
            f'the recovery window {recovery_ns} ns is outside {EVENTUALLY_NS}..{RECOVERY_NS_MAX}'
        )

        raise ConfigurationError(message)

    if not scenario.name.isidentifier():
        message = f'the scenario name {scenario.name!r} is not a Python class name'
        raise ConfigurationError(message)

    if not 1 <= seeds <= SEEDS_MAX:
        message = f'seeds {seeds} is outside 1..{SEEDS_MAX}'
        raise ConfigurationError(message)

    if seed < 0:
        message = f'seed {seed} is negative'
        raise ConfigurationError(message)

    words = f'{CMDLINE} celeste.scenario={scenario.name}'

    return Configuration(
        cmdline=f'{words} celeste.mode=run',
        cmdline_reboot=f'{words} celeste.mode=check',
        crash_window_ns=WORKLOAD_NS,
        disk=str(disk),
        eventually_ns=recovery_ns,
        fault_roster=_roster(project),
        fault_window_ns=WORKLOAD_NS,
        faults=True,
        jitter_ns_max=JITTER_NS_MAX,
        memory_mib=MEMORY_MIB,
        preemption=True,
        replay_max=REPLAY_MAX,
        report_output=str(directory / 'report.json'),
        reproducer='' if replay is None else str(replay),
        runner=True,
        seed=seed,
        seeds=1 if replay is not None else seeds,
        shrink_output='' if replay is not None else str(directory / 'shrunk'),
        time_limit_ns=TIME_LIMIT_NS + recovery_ns - EVENTUALLY_NS,
        transcript_output=str(directory / 'transcript'),
    )
