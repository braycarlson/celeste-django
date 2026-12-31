from __future__ import annotations

import dataclasses
import enum
import inspect
import random
import threading

from contextlib import contextmanager
from dataclasses import dataclass
from importlib import import_module

import celeste

from typing_extensions import TYPE_CHECKING, Any, Callable, ClassVar, dataclass_transform

from django.conf import settings

from celeste_django import rewrite
from celeste_django.client import Client

if TYPE_CHECKING:
    from collections.abc import Generator, Sequence
    from pathlib import Path

    from django.db.models import Model


CHECKS_MAX = 128
EVENTUALLY_SECONDS = 10
EVENTUALLY_SECONDS_MAX = 600
LABEL_DEPTH_MAX = 4
MARKER = '__celeste_django__'
PARTS_MAX = 16
RANDOM_BITS_MAX = 4096
RULES_MAX = 64
SETUPS_MAX = 32
WORD_BITS = 64


class SimulationError(ValueError):
    pass


class PropertyError(AssertionError):
    pass


class Mode(enum.Enum):
    BUFFERED = 'buffered'
    LIVE = 'live'
    SETUP = 'setup'


class Role(enum.Enum):
    EVENTUALLY = 'eventually'
    INVARIANT = 'invariant'
    RULE = 'rule'
    SETUP = 'setup'


@dataclass(frozen=True)
class Marker:
    creates: type[Model] | None
    role: Role
    seconds: int
    serial: bool


@dataclass(frozen=True)
class Method:
    call: Callable[[], Any]
    function: str
    marker: Marker
    name: str
    owner: type


@dataclass(frozen=True)
class Reported:
    details: dict[str, Any] | None
    held: bool
    name: str


@dataclass(frozen=True)
class Scenario:
    eventually: tuple[Method, ...]
    invariants: tuple[Method, ...]
    name: str
    owners: tuple[type, ...]
    rules: tuple[Method, ...]
    setups: tuple[Method, ...]

    def creates(self) -> list[type[Model]]:
        models = []

        for method in self.rules:
            created = method.marker.creates

            if created is None:
                continue

            if created not in models:
                models.append(created)

        return models

    def recovery_seconds(self) -> int:
        seconds = [method.marker.seconds for method in self.eventually]

        return max([EVENTUALLY_SECONDS, *seconds])


class Random(random.Random):
    def getrandbits(self, k: int) -> int:
        assert 0 <= k <= RANDOM_BITS_MAX

        words = -(-k // WORD_BITS)
        value = 0

        for _ in range(words):
            value = (value << WORD_BITS) | celeste.random()

        drawn = value >> (words * WORD_BITS - k)

        assert 0 <= drawn < 1 << k

        return drawn

    def random(self) -> float:
        drawn = (celeste.random() >> 11) * (1.0 / (1 << 53))

        assert 0.0 <= drawn < 1.0

        return drawn


class _Thread(threading.local):
    def __init__(self) -> None:
        self.client: Client | None = None
        self.method = ''
        self.mode = Mode.LIVE
        self.random = Random()
        self.reported: list[Reported] = []


_thread = _Thread()


class _Owner:
    def __setattr__(self, name: str, value: object) -> None:
        assert len(name) > 0
        _ = value

        method = _thread.method or type(self).__name__

        message = (
            f'{method} sets self.{name}; state lives in the database, '
            'so use a class constant and a lookup'
        )

        raise SimulationError(message)

    @property
    def client(self) -> Client:
        if _thread.client is None:
            message = (
                f'{_thread.method or type(self).__name__} reads self.client, which exists only '
                'in a rule or an eventually check, while the web server runs'
            )

            raise SimulationError(message)

        return _thread.client

    @property
    def random(self) -> Random:
        if _thread.mode is Mode.SETUP:
            message = (
                f'{_thread.method} reads self.random, but setup runs once before the seeds '
                'split, so its values are fixed'
            )

            raise SimulationError(message)

        return _thread.random


@dataclass_transform(frozen_default=True)
class Part(_Owner):
    __dataclass_fields__: ClassVar[dict[str, Any]]

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)

        if cls.__bases__ != (Part,):
            message = f'{cls.__name__} extends a part; a part extends Part directly'
            raise SimulationError(message)

        if 'parts' in cls.__dict__:
            message = f'{cls.__name__} lists parts, but a part has no parts of its own'
            raise SimulationError(message)

        _marked(cls)
        dataclasses.dataclass(frozen=True)(cls)

        del cls.__setattr__
        del cls.__delattr__


class Simulation(_Owner):
    parts: ClassVar[Sequence[Part]] = ()

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)

        if cls.__bases__ != (Simulation,):
            names = ', '.join(base.__name__ for base in cls.__bases__)

            message = (
                f'{cls.__name__} subclasses {names}; move the shared rules into a Part '
                'and list it in both'
            )

            raise SimulationError(message)

        _parts_check(cls)
        _counts_check(cls)


def _counts_check(cls: type[Simulation]) -> None:
    assert issubclass(cls, Simulation)

    owners = [type(part) for part in cls.parts] + [cls]
    roles = [marker.role for owner in owners for _, marker in _marked(owner)]
    rules = roles.count(Role.RULE)
    checks = roles.count(Role.INVARIANT) + roles.count(Role.EVENTUALLY)
    setups = roles.count(Role.SETUP)

    if rules == 0:
        message = f'{cls.__name__} declares no rule, and a scenario needs at least one'
        raise SimulationError(message)

    if rules > RULES_MAX:
        message = f'{cls.__name__} declares {rules} rules, more than {RULES_MAX}'
        raise SimulationError(message)

    if checks > CHECKS_MAX:
        message = f'{cls.__name__} declares {checks} checks, more than {CHECKS_MAX}'
        raise SimulationError(message)

    if setups > SETUPS_MAX:
        message = f'{cls.__name__} declares {setups} setups, more than {SETUPS_MAX}'
        raise SimulationError(message)


def _label(owner: object) -> str:
    assert isinstance(owner, _Owner)

    value: object = owner

    for _ in range(LABEL_DEPTH_MAX):
        if not isinstance(value, Part):
            break

        fields = dataclasses.fields(value)

        if not fields:
            break

        value = getattr(value, fields[0].name)

    if isinstance(value, _Owner):
        return type(owner).__name__

    return f'{type(owner).__name__}({value})'


def _mark(function: Callable[..., Any], marker: Marker) -> Callable[..., Any]:
    assert callable(function)
    assert isinstance(marker, Marker)

    if hasattr(function, MARKER):
        name = getattr(function, '__qualname__', repr(function))
        message = f'{name} carries two celeste-django decorators; a method has one role'
        raise SimulationError(message)

    setattr(function, MARKER, marker)

    return function


def _marked(cls: type) -> list[tuple[str, Marker]]:
    assert isinstance(cls, type)

    marked = []

    for name, value in cls.__dict__.items():
        marker = getattr(value, MARKER, None)

        if not isinstance(marker, Marker):
            continue

        parameters = list(inspect.signature(value).parameters)

        if parameters != ['self']:
            message = (
                f'{cls.__name__}.{name} takes only self; read the database or self.random instead'
            )

            raise SimulationError(message)

        marked.append((name, marker))

    return marked


def _model_require(creates: object) -> None:
    assert creates is not None

    if not hasattr(creates, '_meta'):
        message = f'creates names {creates!r}, which is not a Django model'
        raise SimulationError(message)


def _parts_check(cls: type[Simulation]) -> None:
    assert issubclass(cls, Simulation)

    parts = cls.parts

    if not isinstance(parts, list | tuple):
        message = f'{cls.__name__}.parts is a list of parts, not {type(parts).__name__}'
        raise SimulationError(message)

    if len(parts) > PARTS_MAX:
        message = f'{cls.__name__} lists {len(parts)} parts, more than {PARTS_MAX}'
        raise SimulationError(message)

    labels = [cls.__name__]

    for index, part in enumerate(parts):
        if not isinstance(part, Part):
            message = f'{cls.__name__}.parts holds {part!r}, which is not a Part'
            raise SimulationError(message)

        if part in parts[:index]:
            message = f'{cls.__name__} lists {part!r} twice'
            raise SimulationError(message)

        for field in dataclasses.fields(part):
            referenced = getattr(part, field.name)

            if not isinstance(referenced, Part):
                continue

            if referenced not in parts[:index]:
                message = f'{part!r} needs {referenced!r} earlier in {cls.__name__}.parts'
                raise SimulationError(message)

        label = _label(part)

        if label in labels:
            message = (
                f'{cls.__name__} lists two parts reported as {label}; give them different '
                'first fields'
            )

            raise SimulationError(message)

        labels.append(label)


def _scenario_class(cls: type, module: str) -> bool:
    assert isinstance(cls, type)
    assert len(module) > 0

    if not issubclass(cls, Simulation):
        return False

    if cls is Simulation:
        return False

    return cls.__module__ == module


def discover(source: Path) -> list[Scenario]:
    assert source.is_absolute()

    name = getattr(settings, 'CELESTE_DJANGO_SIMULATION', '')

    if not isinstance(name, str):
        message = f'CELESTE_DJANGO_SIMULATION must be a dotted module path, not {name!r}'
        raise SimulationError(message)

    if not name:
        message = 'CELESTE_DJANGO_SIMULATION must name the simulation module by its dotted path'
        raise SimulationError(message)

    rewrite.install(source, held)

    module = import_module(name)

    types = [value for value in vars(module).values() if isinstance(value, type)]
    classes = [cls for cls in types if _scenario_class(cls, module.__name__)]

    if not classes:
        message = f'the simulation module {name} defines no scenario, a subclass of Simulation'
        raise SimulationError(message)

    if not rewrite.rewritten(module):
        message = (
            f'{name} was imported before celeste-django could rewrite its asserts; '
            'import it only through CELESTE_DJANGO_SIMULATION'
        )

        raise SimulationError(message)

    return [scenario_build(cls) for cls in classes]


def eventually(
    function: Callable[[Any], Any] | None = None,
    *,
    seconds: int = EVENTUALLY_SECONDS,
) -> Any:
    assert function is None or callable(function)
    assert isinstance(seconds, int)

    if not 1 <= seconds <= EVENTUALLY_SECONDS_MAX:
        message = f'an eventually check waits 1 to {EVENTUALLY_SECONDS_MAX} seconds, not {seconds}'
        raise SimulationError(message)

    marker = Marker(creates=None, role=Role.EVENTUALLY, seconds=seconds, serial=False)

    if function is not None:
        return _mark(function, marker)

    def decorate(target: Callable[[Any], Any]) -> Callable[[Any], Any]:
        return _mark(target, marker)

    return decorate


def held(condition: object, name: str, location: str) -> None:
    assert not callable(condition), f'{location} asserts a function instead of its result'
    assert len(name) > 0
    assert len(location) > 0

    passed = bool(condition)

    if _thread.mode is Mode.SETUP:
        if not passed:
            message = f'{_thread.method} failed its assert {name!r} at {location}'
            raise SimulationError(message)

        return

    details = None

    if not passed:
        last = {} if _thread.client is None else _thread.client.last
        details = {'at': location, **last}

    if _thread.mode is Mode.BUFFERED:
        _thread.reported.append(Reported(details=details, held=passed, name=name))
    else:
        celeste.always(passed, name, details=details)

    if not passed:
        raise PropertyError(name)


def invariant(function: Callable[[Any], Any]) -> Callable[[Any], Any]:
    assert callable(function)

    marker = Marker(creates=None, role=Role.INVARIANT, seconds=0, serial=False)

    return _mark(function, marker)


def rule(
    function: Callable[[Any], Any] | None = None,
    *,
    creates: type[Model] | None = None,
    serial: bool = False,
) -> Any:
    assert function is None or callable(function)
    assert creates is None or isinstance(creates, type)
    assert isinstance(serial, bool)

    if creates is not None:
        _model_require(creates)

    marker = Marker(creates=creates, role=Role.RULE, seconds=0, serial=serial)

    if function is not None:
        return _mark(function, marker)

    def decorate(target: Callable[[Any], Any]) -> Callable[[Any], Any]:
        return _mark(target, marker)

    return decorate


@contextmanager
def running(method: str, mode: Mode, client: Client | None) -> Generator[list[Reported]]:
    assert len(method) > 0
    assert isinstance(mode, Mode)
    assert client is None or isinstance(client, Client)

    saved = (_thread.client, _thread.method, _thread.mode, _thread.reported)

    _thread.client = client
    _thread.method = method
    _thread.mode = mode
    _thread.reported = []

    try:
        yield _thread.reported
    finally:
        _thread.client, _thread.method, _thread.mode, _thread.reported = saved


def scenario_build(cls: type[Simulation]) -> Scenario:
    assert issubclass(cls, Simulation)

    owners: list[_Owner] = [*cls.parts, cls()]
    roles: dict[Role, list[Method]] = {role: [] for role in Role}

    for owner in owners:
        label = _label(owner)

        for function, marker in _marked(type(owner)):
            method = Method(
                call=getattr(owner, function),
                function=function,
                marker=marker,
                name=f'{label}.{function}',
                owner=type(owner),
            )

            roles[marker.role].append(method)

    return Scenario(
        eventually=tuple(roles[Role.EVENTUALLY]),
        invariants=tuple(roles[Role.INVARIANT]),
        name=cls.__name__,
        owners=tuple(type(owner) for owner in owners),
        rules=tuple(roles[Role.RULE]),
        setups=tuple(roles[Role.SETUP]),
    )


def scenario_find(scenarios: Sequence[Scenario], name: str) -> Scenario:
    assert len(scenarios) > 0
    assert isinstance(name, str)

    for scenario in scenarios:
        if scenario.name == name:
            return scenario

    names = ', '.join(scenario.name for scenario in scenarios)
    message = f'there is no scenario {name!r}; the simulation module defines {names}'

    raise SimulationError(message)


def setup(function: Callable[[Any], Any]) -> Callable[[Any], Any]:
    assert callable(function)

    marker = Marker(creates=None, role=Role.SETUP, seconds=0, serial=False)

    return _mark(function, marker)
