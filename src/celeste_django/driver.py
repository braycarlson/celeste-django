from __future__ import annotations

import contextlib
import http.client
import os
import sys
import threading
import time
import traceback
import uuid

import celeste
import django

from collections import Counter
from pathlib import Path

from typing_extensions import TYPE_CHECKING, Any

from celeste import Kind, Property
from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import close_old_connections

from celeste_django import rewrite
from celeste_django.catalog import catalog_loads
from celeste_django.client import Client, UnreachableError
from celeste_django.simulation import (
    Method,
    Mode,
    Part,
    PropertyError,
    Reported,
    Scenario,
    Simulation,
    discover,
    running,
    scenario_find,
)

if TYPE_CHECKING:
    from django.db.models import Model


ABANDONED = 'abandoned'
CONFIRMED = 'confirmed'
CONNECT_ATTEMPTS = 400
CONNECT_INTERVAL = 0.05
DONE = 'done'
EVENTUALLY_POLL = 0.25
FRAMES_SHOWN = 8
IDENTIFIER_NAMESPACE = uuid.UUID('3c6f1ed4-4d3b-4f6a-9d0e-2a1b5c7d9e10')
RECOVERED = 'the site recovers once the faults stop'
ROWS_MAX = 100_000
SECOND_NS = 1_000_000_000
SOURCE = '/opt/project/source'
STACK_BYTES_MAX = 768
STALL_NS = 30_000_000_000
STEPS_MAX = 1024
THREADS = 4
VALID = 'every row passes model validation'
VIOLATIONS_SHOWN = 5
WORKLOAD_NS = 10_000_000_000


class Tally:
    def __init__(self) -> None:
        self.counts: Counter[str] = Counter()
        self.lock = threading.Lock()
        self.server_errors: list[str] = []

    def count(self, outcome: str) -> None:
        assert outcome in (DONE, CONFIRMED, ABANDONED)

        with self.lock:
            self.counts[outcome] += 1

    def record(self, client: Client) -> None:
        assert isinstance(client, Client)

        with self.lock:
            self.server_errors.extend(client.server_errors)

    def render(self) -> str:
        with self.lock:
            counts = ' '.join(
                f'{name}={self.counts[name]}' for name in (DONE, CONFIRMED, ABANDONED)
            )

            return f'{counts} server_errors={len(self.server_errors)}'


def _attempt(
    method: Method,
    mode: Mode,
    client: Client,
) -> tuple[list[Reported], Exception | None]:
    assert len(method.name) > 0
    assert isinstance(mode, Mode)
    assert isinstance(client, Client)

    close_old_connections()

    with running(method.name, mode, client) as reported:
        try:
            method.call()
        except Exception as error:
            return reported, error

    return reported, None


def _catalog() -> list[Property]:
    path = os.environ.get('CELESTE_DJANGO_CATALOG', '')

    if not path:
        return []

    return catalog_loads(Path(path).read_text())


def _confirm(model: type[Model], result: Any, tally: Tally) -> None:
    assert hasattr(model, '_meta')
    assert not isinstance(result, bool)
    assert isinstance(tally, Tally)

    if result is None:
        return

    celeste.ack(identifier(model, result))
    tally.count(CONFIRMED)


def _declared(scenario: Scenario, phase: bool) -> list[Property]:
    assert len(scenario.name) > 0
    assert isinstance(phase, bool)

    owners = {_key(owner) for owner in scenario.owners}
    classes = [*Simulation.__subclasses__(), *Part.__subclasses__()]
    foreign = {_key(cls) for cls in classes} - owners
    skipped = set()

    if not phase:
        skipped = {(*_key(method.owner), method.function) for method in scenario.eventually}

    declared = []

    for record in rewrite.records():
        if (record.module, record.owner) in foreign:
            continue

        if (record.module, record.owner, record.function) in skipped:
            continue

        declared.append(record.property)

    return declared


def _eventually_hold(method: Method, start: float) -> bool:
    assert method.marker.seconds > 0
    assert start >= 0

    deadline = start + method.marker.seconds
    polls = int(method.marker.seconds / EVENTUALLY_POLL) + 1
    reported: list[Reported] = []
    error: Exception | None = None

    for _ in range(polls):
        reported, error = _attempt(method, Mode.BUFFERED, Client())

        if error is None:
            break

        if time.monotonic() >= deadline:
            break

        time.sleep(EVENTUALLY_POLL)

    for entry in reported:
        celeste.always(entry.held, entry.name, details=entry.details)

    celeste.always(error is None, method.name, details=_failure(error))

    return error is None


def _eventually_run(scenario: Scenario) -> None:
    assert len(scenario.rules) > 0

    if not celeste.quiet_wait():
        celeste.note('the faults were never all healed, so the eventually phase did not run')

        return

    start = time.monotonic()

    failures = [
        f'{method.name} never held'
        for method in scenario.eventually
        if not _eventually_hold(method, start)
    ]

    deadline = start + celeste.eventually_ns() / SECOND_NS

    failures.extend(_recovery_failures(scenario, deadline))

    celeste.eventually(not failures, RECOVERED, details=failures[:VIOLATIONS_SHOWN] or None)


def _failure(error: Exception | None) -> str | None:
    assert error is None or isinstance(error, Exception)

    if error is None:
        return None

    return f'{type(error).__name__}: {error}'


def _invalid_rows() -> list[str]:
    invalid = []

    for model in _project_models():
        for row in model._default_manager.order_by('pk')[:ROWS_MAX]:
            try:
                row.full_clean()
            except ValidationError as error:
                invalid.append(f'{model._meta.label} {row.pk}: {error.messages[:2]}')
            except Exception as error:
                invalid.append(f'{model._meta.label} {row.pk}: {_failure(error)}')

            if len(invalid) == VIOLATIONS_SHOWN:
                return invalid

    return invalid


def _key(owner: type) -> tuple[str, str]:
    assert isinstance(owner, type)

    return owner.__module__, owner.__qualname__


def _project_models() -> list[type[Model]]:
    source = str(_source())

    return [
        model
        for config in apps.get_app_configs()
        if config.path.startswith(source)
        for model in config.get_models()
    ]


def _properties(scenario: Scenario, phase: bool) -> list[Property]:
    assert len(scenario.name) > 0
    assert isinstance(phase, bool)

    properties = [Property(Kind.ALWAYS, method.name) for method in scenario.invariants]
    properties.append(Property(Kind.ALWAYS, VALID))
    properties.extend(
        Property(Kind.SOMETIMES, f'{method.name} succeeds') for method in scenario.rules
    )

    if phase:
        properties.extend(Property(Kind.ALWAYS, method.name) for method in scenario.eventually)
        properties.append(Property(Kind.ALWAYS, RECOVERED))

    properties.extend(_declared(scenario, phase))
    properties.extend(_catalog())

    return list(dict.fromkeys(properties))


def _recovery_attempt(method: Method) -> list[str]:
    assert len(method.name) > 0

    client = Client()

    _, error = _attempt(method, Mode.LIVE, client)

    failures = [] if error is None else [f'{method.name} raised {type(error).__name__}']
    failures.extend(f'{method.name}: {served}' for served in client.server_errors)

    return failures


def _recovery_failures(scenario: Scenario, deadline: float) -> list[str]:
    assert len(scenario.rules) > 0
    assert deadline > 0

    polls = int(celeste.eventually_ns() / SECOND_NS / EVENTUALLY_POLL) + 1
    failures = []

    for method in scenario.rules:
        attempt = _recovery_attempt(method)

        for _ in range(polls):
            if not attempt:
                break

            if time.monotonic() >= deadline:
                break

            time.sleep(EVENTUALLY_POLL)

            attempt = _recovery_attempt(method)

        failures.extend(attempt)

    return failures


def _rules_run(
    scenario: Scenario,
    deadline_ns: int,
    tally: Tally,
    locks: dict[str, threading.Lock],
) -> None:
    assert len(scenario.rules) > 0
    assert deadline_ns > 0
    assert isinstance(tally, Tally)
    assert isinstance(locks, dict)

    for _ in range(STEPS_MAX):
        if time.monotonic_ns() >= deadline_ns:
            return

        _step(celeste.choice(scenario.rules), tally, locks)


def _server_wait() -> None:
    for _ in range(CONNECT_ATTEMPTS):
        connection = http.client.HTTPConnection('127.0.0.1', 8000, timeout=5)

        try:
            connection.connect()
        except OSError:
            time.sleep(CONNECT_INTERVAL)
        else:
            return
        finally:
            connection.close()

    message = 'the web server never accepted a connection on 127.0.0.1:8000'
    raise RuntimeError(message)


def _source() -> Path:
    return Path(os.environ.get('CELESTE_DJANGO_SOURCE', SOURCE))


def _step(method: Method, tally: Tally, locks: dict[str, threading.Lock]) -> None:
    assert len(method.name) > 0
    assert isinstance(tally, Tally)
    assert isinstance(locks, dict)

    client = Client()
    lock = locks.get(method.name) or contextlib.nullcontext()

    celeste.step(method.name)
    close_old_connections()

    try:
        with lock, running(method.name, Mode.LIVE, client):
            result = method.call()
    except (PropertyError, UnreachableError):
        tally.count(ABANDONED)
    except Exception as error:
        tally.count(ABANDONED)
        celeste.note(f'rule {method.name} raised {type(error).__name__}: {error}')
    else:
        tally.count(DONE)
        celeste.sometimes(condition=True, message=f'{method.name} succeeds')

        if method.marker.creates is not None:
            _confirm(method.marker.creates, result, tally)

    tally.record(client)


def _threads_join(threads: list[threading.Thread], stalled_ns: int) -> None:
    assert len(threads) > 0
    assert stalled_ns > 0

    for thread in threads:
        thread.join(max(0, stalled_ns - time.monotonic_ns()) / SECOND_NS)

    frames = sys._current_frames()

    for thread in threads:
        if not thread.is_alive():
            continue

        ident = thread.ident
        assert ident is not None

        stack = traceback.extract_stack(frames[ident])[-FRAMES_SHOWN:]
        rendered = ' < '.join(
            f'{Path(entry.filename).name}:{entry.lineno} {entry.name}' for entry in reversed(stack)
        )
        bounded = rendered.encode()[:STACK_BYTES_MAX].decode(errors='ignore')

        celeste.note(f'rule thread {thread.name} is still running past the workload: {bounded}')

    for thread in threads:
        thread.join()


def check(scenario: Scenario) -> None:
    assert len(scenario.name) > 0

    celeste.note('the check boot reached the driver')

    for model in scenario.creates():
        rows = model._default_manager.order_by('pk').values_list('pk', flat=True)[:ROWS_MAX]

        for pk in rows.iterator():
            celeste.present(identifier(model, pk))

    for method in scenario.invariants:
        _, error = _attempt(method, Mode.LIVE, Client())

        celeste.always(error is None, method.name, details=_failure(error))

    invalid = _invalid_rows()

    celeste.always(not invalid, VALID, details=invalid or None)
    celeste.checked()


def identifier(model: type[Model], pk: Any) -> str:
    assert hasattr(model, '_meta')
    assert pk is not None

    label = model._meta.label_lower
    value = model._meta.pk.to_python(pk)

    return str(uuid.uuid5(IDENTIFIER_NAMESPACE, f'{label}:{value}'))


def run(scenario: Scenario) -> None:
    assert len(scenario.rules) > 0

    phase = celeste.eventually_ns() > 0

    _server_wait()
    celeste.declare(_properties(scenario, phase))

    run_seed = celeste.ready()
    deadline_ns = time.monotonic_ns() + WORKLOAD_NS
    tally = Tally()
    count = celeste.below(THREADS) + 1
    locks = {method.name: threading.Lock() for method in scenario.rules if method.marker.serial}

    threads = [
        threading.Thread(target=_rules_run, args=(scenario, deadline_ns, tally, locks))
        for _ in range(count)
    ]

    celeste.note(f'workload seed {run_seed} scenario {scenario.name} threads {count}')

    for thread in threads:
        thread.start()

    _threads_join(threads, deadline_ns + STALL_NS)
    celeste.note(f'workload done {tally.render()}')

    for error in tally.server_errors[:VIOLATIONS_SHOWN]:
        celeste.note(f'server error {error}')

    if phase:
        _eventually_run(scenario)

    celeste.power_loss()


def setup(scenario: Scenario) -> None:
    assert len(scenario.name) > 0

    for method in scenario.setups:
        with running(method.name, Mode.SETUP, None):
            method.call()


def main(arguments: list[str]) -> None:
    assert len(arguments) >= 1

    modes = {'check': check, 'run': run, 'setup': setup}

    mode = arguments[1] if len(arguments) == 2 else ''

    if mode not in modes:
        message = f'usage: python -m celeste_django.driver {{{",".join(sorted(modes))}}}'
        raise SystemExit(message)

    django.setup()

    scenarios = discover(_source())
    scenario = scenario_find(scenarios, os.environ.get('CELESTE_SCENARIO', ''))

    modes[mode](scenario)


if __name__ == '__main__':
    main(sys.argv)
