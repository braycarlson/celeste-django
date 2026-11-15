from __future__ import annotations

import sys

import pytest

from importlib import import_module

from typing_extensions import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pathlib import Path
    from types import ModuleType


GUEST_SETTINGS = 'celeste_django.guest.celeste_settings'
PROJECT_SETTINGS = 'celeste_project_settings'


def _guest_settings(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    databases: dict[str, dict[str, Any]],
) -> ModuleType:
    assert isinstance(monkeypatch, pytest.MonkeyPatch)
    assert tmp_path.is_dir()
    assert len(databases) > 0

    (tmp_path / f'{PROJECT_SETTINGS}.py').write_text(f'DATABASES = {databases!r}\n')
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv('CELESTE_DJANGO_SETTINGS', PROJECT_SETTINGS)
    monkeypatch.delitem(sys.modules, PROJECT_SETTINGS, raising=False)
    monkeypatch.delitem(sys.modules, GUEST_SETTINGS, raising=False)

    return import_module(GUEST_SETTINGS)


def test_a_postgres_project_keeps_its_options_except_those_that_pick_the_server(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    assert isinstance(monkeypatch, pytest.MonkeyPatch)
    assert tmp_path.is_dir()

    options = {
        'application_name': 'portal',
        'hostaddr': '10.0.0.5',
        'keepalives': 1,
        'keepalives_count': 3,
        'keepalives_idle': 30,
        'keepalives_interval': 10,
        'passfile': '/etc/portal/pgpass',
        'require_auth': 'scram-sha-256',
        'service': 'portal',
        'sslmode': 'verify-full',
        'sslrootcert': '/etc/portal/root.crt',
        'target_session_attrs': 'read-write',
    }

    databases = {
        'default': {
            'ENGINE': 'django.db.backends.postgresql',
            'HOST': 'db.example.com',
            'OPTIONS': options,
            'PORT': '25060',
        },
    }

    guest = _guest_settings(monkeypatch, tmp_path, databases)

    assert guest.DATABASES['default']['HOST'] == '127.0.0.1'
    assert guest.DATABASES['default']['PORT'] == '5432'
    assert guest.DATABASES['default']['OPTIONS'] == {
        'application_name': 'portal',
        'keepalives': 1,
        'keepalives_count': 3,
        'keepalives_idle': 30,
        'keepalives_interval': 10,
    }


def test_a_project_on_another_engine_brings_none_of_its_options(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    assert isinstance(monkeypatch, pytest.MonkeyPatch)
    assert tmp_path.is_dir()

    databases = {
        'default': {
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': 'portal.sqlite3',
            'OPTIONS': {'init_command': 'PRAGMA journal_mode = WAL;', 'timeout': 20},
        },
    }

    guest = _guest_settings(monkeypatch, tmp_path, databases)

    assert guest.DATABASES['default']['ENGINE'] == 'django.db.backends.postgresql'
    assert guest.DATABASES['default']['OPTIONS'] == {}
