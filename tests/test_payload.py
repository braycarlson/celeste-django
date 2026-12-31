from __future__ import annotations

import dataclasses
import importlib.metadata
import json

import pytest

from pathlib import Path

from celeste_django.payload import (
    PayloadError,
    Requirement,
    _canonical,
    _installed,
    _site_prune,
)
from celeste_django.project import Project, Service


PROJECT = Project(
    broker='',
    celery='',
    databases=('default',),
    name='shop',
    python='3.12',
    services=(Service.POSTGRES,),
    settings='shop.settings',
    source=Path('/srv/shop'),
    wsgi='shop.wsgi:application',
)


def _distribution(
    directory: Path,
    name: str,
    version: str,
    direct: dict[str, str] | None = None,
) -> importlib.metadata.PathDistribution:
    assert directory.is_absolute()
    assert len(name) > 0
    assert len(version) > 0
    assert isinstance(direct, (dict, type(None)))

    info = directory / f'{name}-{version}.dist-info'

    info.mkdir(parents=True)
    (info / 'METADATA').write_text(f'Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n')

    if direct is not None:
        (info / 'direct_url.json').write_text(json.dumps(direct))

    return importlib.metadata.PathDistribution(info)


def test_the_installed_packages_are_pinned_without_the_simulator_or_editable_checkouts() -> None:
    installed = _installed(PROJECT)
    names = [requirement.name for requirement in installed]

    assert names == sorted(names)
    assert 'django' in names
    assert 'celeste' not in names
    assert 'celeste-django' not in names
    assert all(
        '==' in requirement.pinned or ' @ ' in requirement.pinned for requirement in installed
    )


def test_a_requirement_pins_a_version_or_a_url() -> None:
    assert Requirement(name='django', url=None, version='5.2').pinned == 'django==5.2'
    assert Requirement(name='x', url='git+https://h/x', version='1').pinned == 'x @ git+https://h/x'
    assert _canonical('Typing_Extensions') == 'typing-extensions'
    assert _canonical('zope.interface') == 'zope-interface'


def test_the_project_is_skipped_a_twin_replaces_a_sourced_package_and_a_build_is_refused(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    assert isinstance(monkeypatch, pytest.MonkeyPatch)
    assert tmp_path.is_dir()

    source = tmp_path / 'shop'
    site = tmp_path / 'site'
    project = dataclasses.replace(PROJECT, source=source)
    wheel = {'url': 'https://files.example/lamp-1.0-py3-none-any.whl'}
    archive = {'url': 'https://files.example/desk-2.0.tar.gz'}

    distributions = [
        _distribution(source, 'shop', '0.0.1'),
        _distribution(site, 'psycopg2', '2.9.12'),
        _distribution(site, 'lamp', '1.0', wheel),
    ]

    monkeypatch.setattr(importlib.metadata, 'distributions', lambda: distributions)

    pinned = [requirement.pinned for requirement in _installed(project)]

    assert pinned == [
        'lamp @ https://files.example/lamp-1.0-py3-none-any.whl',
        'psycopg2-binary==2.9.12',
    ]

    built = _distribution(site, 'desk', '2.0', archive)
    distributions.append(built)

    with pytest.raises(PayloadError, match='installs desk from source'):
        _installed(project)


def test_the_cache_keeps_only_the_current_site_and_its_requirements(tmp_path: Path) -> None:
    assert tmp_path.is_dir()

    for name in ('site-current', 'site-old', 'site-older.partial'):
        (tmp_path / name).mkdir()

    for name in ('requirements-current.txt', 'requirements-old.txt', 'disk.ext4'):
        (tmp_path / name).write_text('django==5.2\n')

    _site_prune(tmp_path, 'current')

    assert sorted(path.name for path in tmp_path.iterdir()) == [
        'disk.ext4',
        'requirements-current.txt',
        'site-current',
    ]
