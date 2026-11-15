from __future__ import annotations

import enum
import importlib.util
import os
import sys
import urllib.parse

from dataclasses import dataclass
from pathlib import Path

from django.conf import settings


AMQP_BROKER = 'amqp://guest:guest@127.0.0.1:5672//'
REDIS_BROKER = 'redis://127.0.0.1:6379/0'


class ProjectError(RuntimeError):
    pass


class Service(enum.StrEnum):
    POSTGRES = 'postgres'
    RABBITMQ = 'rabbitmq'
    REDIS = 'redis'


@dataclass(frozen=True)
class Project:
    broker: str
    celery: str
    databases: tuple[str, ...]
    name: str
    python: str
    services: tuple[Service, ...]
    settings: str
    source: Path
    wsgi: str


def _broker(url: str) -> tuple[str, Service | None]:
    assert isinstance(url, str)

    if not url:
        return '', None

    scheme = urllib.parse.urlsplit(url).scheme

    if scheme in ('redis', 'rediss'):
        return REDIS_BROKER, Service.REDIS

    if scheme in ('amqp', 'pyamqp'):
        return AMQP_BROKER, Service.RABBITMQ

    message = (
        f'CELERY_BROKER_URL {url!r} names a broker celeste-django cannot run; use redis or amqp'
    )

    raise ProjectError(message)


def _celery(settings_module: str, broker: str) -> str:
    assert len(settings_module) > 0
    assert isinstance(broker, str)

    if not broker:
        return ''

    package = settings_module.partition('.')[0]
    candidate = f'{package}.celery'

    if importlib.util.find_spec(candidate) is None:
        message = f'CELERY_BROKER_URL is set, but no {candidate} module defines the Celery app'
        raise ProjectError(message)

    return candidate


def _source(settings: object, settings_module: str) -> Path:
    assert settings is not None
    assert len(settings_module) > 0

    base = getattr(settings, 'BASE_DIR', None)
    source = Path(base).resolve() if base else Path.cwd().resolve()
    package = settings_module.partition('.')[0]
    spec = importlib.util.find_spec(package)

    found = spec.origin if spec is not None else None

    if found is None:
        message = f'the settings package {package} cannot be found on the import path'
        raise ProjectError(message)

    origin = Path(found).resolve()

    if source not in origin.parents:
        message = f'the settings package {package} at {origin} lies outside the project at {source}'
        raise ProjectError(message)

    return source


def _wsgi(settings: object) -> str:
    assert settings is not None

    application = getattr(settings, 'WSGI_APPLICATION', None)

    if not application:
        message = 'WSGI_APPLICATION is not set'
        raise ProjectError(message)

    if '.' not in application:
        message = 'WSGI_APPLICATION must name the WSGI callable, such as project.wsgi.application'
        raise ProjectError(message)

    module, _, callable_name = application.rpartition('.')

    return f'{module}:{callable_name}'


def project_detect() -> Project:
    settings_module = os.environ.get('DJANGO_SETTINGS_MODULE', '')

    if not settings_module:
        message = 'DJANGO_SETTINGS_MODULE is not set'
        raise ProjectError(message)

    broker, broker_service = _broker(getattr(settings, 'CELERY_BROKER_URL', '') or '')
    caches = getattr(settings, 'CACHES', {})
    cached = any('redis' in str(cache.get('BACKEND', '')).lower() for cache in caches.values())
    services = [Service.POSTGRES]

    if broker_service is Service.RABBITMQ:
        services.append(Service.RABBITMQ)

    if broker_service is Service.REDIS:
        cached = True

    if cached:
        services.append(Service.REDIS)

    source = _source(settings, settings_module)

    return Project(
        broker=broker,
        celery=_celery(settings_module, broker),
        databases=tuple(settings.DATABASES),
        name=source.name,
        python=f'{sys.version_info.major}.{sys.version_info.minor}',
        services=tuple(services),
        settings=settings_module,
        source=source,
        wsgi=_wsgi(settings),
    )
