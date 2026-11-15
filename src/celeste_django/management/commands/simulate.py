from __future__ import annotations

import dataclasses
import fcntl
import hashlib
import os

from pathlib import Path

from typing_extensions import TYPE_CHECKING, Any

from celeste_host.disk import SIZE_BYTES_MAX, Entry, disk_assemble
from celeste_host.report import Report, report_load
from celeste_host.runner import run
from celeste_host.transcript import Failure, Step, transcript_load, transcript_path
from django.core.management.base import BaseCommand, CommandError

from celeste_django.catalog import CatalogError
from celeste_django.configuration import configuration
from celeste_django.payload import payload_build
from celeste_django.project import project_detect
from celeste_django.report import report_render
from celeste_django.rewrite import RewriteError
from celeste_django.runtime import runtime_image
from celeste_django.simulation import SimulationError, discover, scenario_find

if TYPE_CHECKING:
    from io import TextIOWrapper

    from celeste_host.fault import Applied

    from celeste_django.project import Project
    from celeste_django.simulation import Scenario


BLOCK_BYTES = 4096
HEADROOM_BYTES = 1 << 30
LOG_TAIL = 30
REPLAY_COMMAND = 'python manage.py simulate'
SEEDS_DEFAULT = 32


def _cache_lock(lock: TextIOWrapper, cache: Path) -> None:
    assert not lock.closed
    assert cache.is_dir()

    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        message = f'another simulate run is using {cache}; wait for it to finish'
        raise CommandError(message) from None


def _cache_root() -> Path:
    base = os.environ.get('XDG_CACHE_HOME') or str(Path.home() / '.cache')
    return Path(base) / 'celeste-django'


def _disk_size(runtime: Path, entries: list[Entry]) -> int:
    assert runtime.is_file()
    assert len(entries) > 0

    payload = sum(entry.source.stat().st_size for entry in entries if entry.source is not None)
    total = runtime.stat().st_size + payload + BLOCK_BYTES * len(entries) + HEADROOM_BYTES
    rounded = -(-total // BLOCK_BYTES) * BLOCK_BYTES

    if rounded > SIZE_BYTES_MAX:
        message = f'the simulation disk would need {rounded} bytes, more than {SIZE_BYTES_MAX}'
        raise CommandError(message)

    assert rounded >= total
    assert rounded % BLOCK_BYTES == 0

    return rounded


def _run_clear(directory: Path) -> None:
    assert directory.is_absolute()

    if not directory.is_dir():
        return

    stale = [directory / 'celeste.log', directory / 'report.json', *directory.glob('transcript.*')]

    for path in stale:
        path.unlink(missing_ok=True)


def _selected(scenarios: list[Scenario], name: str, *, replay: Path | None) -> list[Scenario]:
    assert len(scenarios) > 0
    assert isinstance(name, str)
    assert isinstance(replay, (Path, type(None)))

    if name:
        try:
            return [scenario_find(scenarios, name)]
        except SimulationError as error:
            raise CommandError(str(error)) from None

    if replay is None:
        return scenarios

    if len(scenarios) > 1:
        names = ', '.join(scenario.name for scenario in scenarios)
        message = f'--replay belongs to one scenario; name it with --scenario, one of {names}'
        raise CommandError(message)

    return scenarios


def _transcripts(report: Report, output: Path) -> dict[int, list[Step | Applied | Failure]]:
    assert report.seeds == len(report.results)
    assert output.is_absolute()

    transcripts = {}

    for result in report.failed:
        path = transcript_path(output, result.seed, shrunk=result.reproducer is not None)

        if path.is_file():
            transcripts[result.seed] = transcript_load(path, report.roster)

    return transcripts


class Command(BaseCommand):
    help = 'Run this project under the celeste deterministic simulator'

    def _line(self, line: str) -> None:
        assert isinstance(line, str)

        self.stdout.write(f'  {line}')
        self.stdout.flush()

    def _scenario(
        self,
        project: Project,
        scenario: Scenario,
        cache: Path,
        options: dict[str, Any],
    ) -> bool:
        assert project.source.is_absolute()
        assert len(scenario.name) > 0
        assert cache.is_dir()
        assert 'seeds' in options

        directory = cache / 'run' / scenario.name

        settings = configuration(
            project,
            scenario,
            directory=directory,
            disk=cache / 'disk.ext4',
            replay=options['replay'],
            seed=options['seed'],
            seeds=options['seeds'],
        )

        noun = 'seed' if settings.seeds == 1 else 'seeds'

        self.stdout.write(f'running {scenario.name} for {settings.seeds} {noun}')
        _run_clear(directory)

        progress = self._line if options['verbosity'] > 0 else None
        result = run(settings, directory=directory, line_callback=progress)
        log = directory / 'celeste.log'

        log.write_text('\n'.join(result.lines) + '\n')

        if not (directory / 'report.json').is_file():
            tail = '\n'.join(result.lines[-LOG_TAIL:])
            message = f'celeste stopped before it reported; the log is {log}\n{tail}'
            raise CommandError(message)

        report = report_load(directory / 'report.json')
        transcripts = _transcripts(report, directory / 'transcript')

        if options['replay'] is not None:
            report = dataclasses.replace(report, unreached=())

        replay = f'{REPLAY_COMMAND} --scenario {scenario.name}'

        self.stdout.write(report_render(report, replay_command=replay, transcripts=transcripts))

        if not result.passed:
            self.stdout.write(f'{scenario.name} found a violation; the full log is {log}')

        return result.passed

    def _simulate(
        self,
        project: Project,
        scenarios: list[Scenario],
        cache: Path,
        options: dict[str, Any],
    ) -> None:
        assert project.source.is_absolute()
        assert len(scenarios) > 0
        assert cache.is_dir()
        assert 'seeds' in options

        disk = cache / 'disk.ext4'

        self.stdout.write(f'building the simulation disk for {project.name}')

        entries = payload_build(project, cache)
        runtime = runtime_image()

        disk_assemble(runtime, disk, entries, size_bytes=_disk_size(runtime, entries))

        failed = [
            scenario.name
            for scenario in scenarios
            if not self._scenario(project, scenario, cache, options)
        ]

        if failed:
            message = f'the simulation found a violation in {", ".join(failed)}'
            raise CommandError(message)

    def add_arguments(self, parser: Any) -> None:
        assert hasattr(parser, 'add_argument')

        parser.add_argument('--replay', default=None, type=Path)
        parser.add_argument('--scenario', default='')
        parser.add_argument('--seed', default=1, type=int)
        parser.add_argument('--seeds', default=SEEDS_DEFAULT, type=int)

    def handle(self, *args: Any, **options: Any) -> None:
        _ = args
        assert 'seeds' in options

        project = project_detect()

        try:
            scenarios = discover(project.source)
        except (CatalogError, RewriteError, SimulationError) as error:
            raise CommandError(str(error)) from None

        selected = _selected(scenarios, options['scenario'], replay=options['replay'])
        key = hashlib.sha256(str(project.source).encode()).hexdigest()[:12]
        cache = _cache_root() / f'{project.name}-{key}'

        cache.mkdir(parents=True, exist_ok=True)

        with (cache / 'lock').open('w') as lock:
            _cache_lock(lock, cache)
            self._simulate(project, selected, cache, options)
