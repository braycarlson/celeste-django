from __future__ import annotations

import hashlib
import importlib.metadata
import json
import shlex
import shutil
import subprocess
import sys
import urllib.parse

from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from types import MappingProxyType

from typing_extensions import TYPE_CHECKING

from celeste_host.disk import Entry, entries_from_tree

from celeste_django.catalog import catalog, catalog_dumps

if TYPE_CHECKING:
    from celeste_django.project import Project


DRIVERS = frozenset(('psycopg', 'psycopg-binary', 'psycopg2', 'psycopg2-binary'))
EXCLUDED = frozenset(('celeste', 'celeste-django'))
GUEST_CELESTE_DJANGO = '/opt/celeste-django'
GUEST_PROJECT = '/opt/project'
GUEST_PYTHON = '/opt/python'
GUEST_SITE = '/opt/site-packages'
GUEST_SOURCE = '/opt/project/source'
PACKAGE = Path(__file__).resolve().parent
PLATFORM = 'x86_64-manylinux_2_40'
SOURCE_FILES_MAX = 200_000
WHEEL_TWINS = MappingProxyType({'psycopg2': 'psycopg2-binary'})


class PayloadError(RuntimeError):
    pass


@dataclass(frozen=True)
class Requirement:
    name: str
    url: str | None
    version: str

    @property
    def pinned(self) -> str:
        if self.url is not None:
            return f'{self.name} @ {self.url}'

        return f'{self.name}=={self.version}'


def _directories(paths: list[str], root: str) -> list[Entry]:
    assert len(paths) <= SOURCE_FILES_MAX
    assert root.endswith('/')

    created = set()
    entries = []

    for path in paths:
        parent = PurePosixPath(path).parent

        for ancestor in reversed([parent, *parent.parents]):
            text = str(ancestor)

            if not text.startswith(root):
                continue

            if text in created:
                continue

            created.add(text)
            entries.append(Entry(path=text, mode=0o755))

    return entries


def _environment(project: Project) -> str:
    assert len(project.settings) > 0

    variables = {
        'CELESTE_DJANGO_BROKER': project.broker,
        'CELESTE_DJANGO_CATALOG': f'{GUEST_CELESTE_DJANGO}/catalog.json',
        'CELESTE_DJANGO_CELERY': project.celery,
        'CELESTE_DJANGO_DATABASES': ' '.join(project.databases),
        'CELESTE_DJANGO_SERVICES': ' '.join(project.services),
        'CELESTE_DJANGO_SETTINGS': project.settings,
        'CELESTE_DJANGO_SOURCE': GUEST_SOURCE,
        'CELESTE_DJANGO_WSGI': project.wsgi,
        'DJANGO_SETTINGS_MODULE': 'celeste_settings',
        'PATH': f'{GUEST_PYTHON}/bin:$PATH',
        'PYTHONPATH': f'{GUEST_SITE}:{GUEST_CELESTE_DJANGO}:{GUEST_SOURCE}:$PYTHONPATH',
    }

    lines = []

    for name, value in variables.items():
        quoted = value if '$' in value else shlex.quote(value)
        lines.append(f'export {name}={quoted}')

    return '\n'.join(lines) + '\n'


def _canonical(name: str) -> str:
    assert len(name) > 0

    parts = name.lower().replace('_', '-').replace('.', '-').split('-')

    return '-'.join(part for part in parts if part)


def _installed(project: Project) -> list[Requirement]:
    assert project.source.is_absolute()

    requirements: dict[str, Requirement] = {}
    unbuilt = []

    for distribution in importlib.metadata.distributions():
        name = _canonical(distribution.metadata['Name'])

        if name in EXCLUDED:
            continue

        if _project_part(project, distribution):
            continue

        requirement = _requirement(name, distribution)

        if requirement.name in requirements:
            continue

        if requirement.url is not None:
            if not urllib.parse.urlsplit(requirement.url).path.endswith('.whl'):
                unbuilt.append(name)

                continue

        requirements[requirement.name] = requirement

    if unbuilt:
        names = ', '.join(sorted(unbuilt))
        message = f'{project.name} installs {names} from source, and the guest receives only wheels'
        raise PayloadError(message)

    return sorted(requirements.values(), key=lambda requirement: requirement.name)


def _project_part(project: Project, distribution: importlib.metadata.Distribution) -> bool:
    assert project.source.is_absolute()
    assert distribution.version is not None

    origin = distribution.read_text('direct_url.json')

    if origin is None:
        location = Path(str(distribution.locate_file(''))).resolve()
    else:
        url = urllib.parse.urlsplit(json.loads(origin)['url'])

        if url.scheme != 'file':
            return False

        location = Path(urllib.parse.unquote(url.path)).resolve()

    prefix = Path(sys.prefix).resolve()

    if location.is_relative_to(prefix):
        return False

    return location.is_relative_to(project.source)


def _requirement(name: str, distribution: importlib.metadata.Distribution) -> Requirement:
    assert len(name) > 0
    assert distribution.version is not None

    origin = distribution.read_text('direct_url.json')

    if origin is None:
        twin = WHEEL_TWINS.get(name, name)
        return Requirement(name=twin, url=None, version=distribution.version)

    direct = json.loads(origin)

    return Requirement(name=name, url=str(direct['url']), version=distribution.version)


def _python(version: str, directory: Path) -> Path:
    assert version.count('.') == 1
    assert directory.is_absolute()

    _run(['uv', 'python', 'install', '--no-bin', '--install-dir', str(directory), version])

    pattern = f'cpython-{version}.*-linux-x86_64-gnu/bin/python{version}'
    installs = sorted(interpreter.parents[1] for interpreter in directory.glob(pattern))

    if not installs:
        message = f'uv installed no CPython {version} for x86_64 Linux into {directory}'
        raise PayloadError(message)

    return installs[-1]


def _executable(name: str) -> str:
    assert len(name) > 0

    executable = shutil.which(name)

    if executable is None:
        message = f'{name} is not on PATH'
        raise PayloadError(message)

    return executable


def _run(arguments: list[str]) -> str:
    assert len(arguments) > 0

    executable = _executable(arguments[0])

    completed = subprocess.run(
        [executable, *arguments[1:]],
        capture_output=True,
        check=False,
        text=True,
    )

    if completed.returncode != 0:
        command = ' '.join(arguments)
        message = f'{command} exited {completed.returncode}: {completed.stderr.strip()[-2000:]}'
        raise PayloadError(message)

    return completed.stdout


def _site_packages(project: Project, cache: Path) -> Path:
    assert project.source.is_absolute()
    assert cache.is_absolute()

    installed = _installed(project)
    names = {requirement.name for requirement in installed}
    pinned = [requirement.pinned for requirement in installed]
    extras = [] if names & DRIVERS else ['psycopg[binary]']

    if 'gunicorn' not in names:
        extras.append('gunicorn')

    key = hashlib.sha256(
        '\n'.join([project.python, PLATFORM, *pinned, *extras]).encode()
    ).hexdigest()[:16]
    site = cache / f'site-{key}'

    if site.is_dir():
        _site_prune(cache, key)

        return site

    partial = cache / f'site-{key}.partial'
    requirements = cache / f'requirements-{key}.txt'

    shutil.rmtree(partial, ignore_errors=True)
    requirements.write_text('\n'.join(pinned) + '\n')

    install = [
        'uv',
        'pip',
        'install',
        '--target',
        str(partial),
        '--python-platform',
        PLATFORM,
        '--python-version',
        project.python,
        '--only-binary',
        ':all:',
    ]

    _run([*install, '--no-deps', '-r', str(requirements)])

    if extras:
        _run([*install, *extras])

    partial.replace(site)
    _site_prune(cache, key)

    return site


def _site_prune(cache: Path, kept: str) -> None:
    assert cache.is_dir()
    assert len(kept) > 0

    for path in sorted(cache.glob('site-*')):
        if path.name != f'site-{kept}':
            shutil.rmtree(path)

    for path in sorted(cache.glob('requirements-*.txt')):
        if path.name != f'requirements-{kept}.txt':
            path.unlink()


def _source_files(project: Project) -> list[Path]:
    assert project.source.is_absolute()

    completed = subprocess.run(
        [
            _executable('git'),
            '-C',
            str(project.source),
            'ls-files',
            '-z',
            '--cached',
            '--others',
            '--exclude-standard',
        ],
        capture_output=True,
        check=False,
    )

    if completed.returncode != 0:
        message = (
            f'{project.source} is not a git checkout; celeste-django copies the files git tracks'
        )

        raise PayloadError(message)

    names = sorted(name for name in completed.stdout.decode().split('\0') if name)

    if len(names) > SOURCE_FILES_MAX:
        message = f'{project.source} holds {len(names)} files, more than {SOURCE_FILES_MAX}'
        raise PayloadError(message)

    return [project.source / name for name in names if (project.source / name).is_file()]


def payload_build(project: Project, cache: Path) -> list[Entry]:
    assert project.source.is_absolute()
    assert cache.is_absolute()

    cache.mkdir(parents=True, exist_ok=True)

    python = _python(project.python, cache / 'python')
    site = _site_packages(project, cache)
    files = _source_files(project)
    catalogued = cache / 'catalog.json'
    environment = cache / 'env'
    harness = PACKAGE / 'guest' / 'harness'

    catalogued.write_text(catalog_dumps(catalog(files)))
    environment.write_text(_environment(project))

    entries = entries_from_tree(python, GUEST_PYTHON)
    entries += entries_from_tree(site, GUEST_SITE)
    entries.append(Entry(path=GUEST_CELESTE_DJANGO, mode=0o755))
    entries += entries_from_tree(PACKAGE, f'{GUEST_CELESTE_DJANGO}/celeste_django')
    entries.append(
        Entry(
            path=f'{GUEST_CELESTE_DJANGO}/celeste_settings.py',
            source=PACKAGE / 'guest' / 'celeste_settings.py',
        )
    )
    entries.append(Entry(path=f'{GUEST_CELESTE_DJANGO}/catalog.json', source=catalogued))
    entries.append(Entry(path=GUEST_PROJECT, mode=0o755))
    entries += entries_from_tree(harness, f'{GUEST_PROJECT}/harness')
    entries.append(Entry(path=f'{GUEST_PROJECT}/harness/env', source=environment))

    guest_paths = [
        f'{GUEST_SOURCE}/{path.relative_to(project.source).as_posix()}' for path in files
    ]

    entries.append(Entry(path=GUEST_SOURCE, mode=0o755))
    entries += _directories(guest_paths, GUEST_SOURCE + '/')

    for path, guest in zip(files, guest_paths, strict=True):
        mode = 0o755 if path.stat().st_mode & 0o111 else 0o644
        entries.append(Entry(path=guest, mode=mode, source=path))

    return [entry for entry in entries if '__pycache__' not in entry.path]
