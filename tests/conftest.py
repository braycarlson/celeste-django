import secrets
import sys

import celeste
import django
import pytest

from collections.abc import Iterator
from types import ModuleType

from celeste import console, properties
from django.conf import settings

from celeste_django.rewrite import rewritten


if not settings.configured:
    settings.configure(
        DATABASES={'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': ':memory:'}},
        DEFAULT_AUTO_FIELD='django.db.models.BigAutoField',
        INSTALLED_APPS=[
            'django.contrib.auth',
            'django.contrib.contenttypes',
            'tests.models_app',
        ],
        SECRET_KEY=secrets.token_hex(32),
    )

    django.setup()


@pytest.fixture
def lines(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    assert isinstance(monkeypatch, pytest.MonkeyPatch)

    emitted: list[str] = []

    monkeypatch.setattr(console, 'write', emitted.append)
    monkeypatch.setattr(properties, '_reported', set())
    monkeypatch.setattr(celeste, 'quiet_wait', lambda: True)
    monkeypatch.setenv('CELESTE_EVENTUALLY_NS', '0')

    return emitted


@pytest.fixture(autouse=True)
def rewritten_modules_dropped() -> Iterator[None]:
    before = set(sys.modules)

    yield

    for name in set(sys.modules) - before:
        module = sys.modules[name]

        if not isinstance(module, ModuleType):
            continue

        if rewritten(module):
            del sys.modules[name]
