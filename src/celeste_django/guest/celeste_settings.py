import os

from importlib import import_module


OPTIONS_REPLACED = (
    'channel_binding',
    'dbname',
    'gss',
    'host',
    'krb',
    'load_balance',
    'pass',
    'port',
    'require',
    'service',
    'ssl',
    'target_session',
    'user',
)

_project = import_module(os.environ['CELESTE_DJANGO_SETTINGS'])

globals().update({name: value for name, value in vars(_project).items() if name.isupper()})


def _cache(configuration: dict) -> dict:
    assert isinstance(configuration, dict)

    if 'redis' not in configuration.get('BACKEND', '').lower():
        return configuration

    return {**configuration, 'LOCATION': 'redis://127.0.0.1:6379/1'}


def _database(alias: str, configuration: dict) -> dict:
    assert len(alias) > 0
    assert isinstance(configuration, dict)

    kept = {
        key: value
        for key, value in configuration.items()
        if key not in ('ENGINE', 'HOST', 'NAME', 'OPTIONS', 'PASSWORD', 'PORT', 'TEST', 'USER')
    }

    postgres = 'postgresql' in configuration.get('ENGINE', '')
    project_options = configuration.get('OPTIONS', {}) if postgres else {}

    options = {
        key: value for key, value in project_options.items() if not key.startswith(OPTIONS_REPLACED)
    }

    return {
        **kept,
        'ENGINE': 'django.db.backends.postgresql',
        'HOST': '127.0.0.1',
        'NAME': f'celeste_{alias}',
        'OPTIONS': options,
        'PORT': '5432',
        'USER': 'celeste',
    }


ALLOWED_HOSTS = ['*']

DATABASES = {
    alias: _database(alias, configuration) for alias, configuration in _project.DATABASES.items()
}

DEBUG = False
MIDDLEWARE = [
    middleware
    for middleware in getattr(_project, 'MIDDLEWARE', [])
    if middleware != 'django.middleware.csrf.CsrfViewMiddleware'
]

if hasattr(_project, 'CACHES'):
    CACHES = {alias: _cache(configuration) for alias, configuration in _project.CACHES.items()}

if os.environ.get('CELESTE_DJANGO_BROKER'):
    CELERY_BROKER_URL = os.environ['CELESTE_DJANGO_BROKER']
