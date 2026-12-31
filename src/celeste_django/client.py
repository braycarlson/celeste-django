from __future__ import annotations

import hashlib
import http.client
import time
import urllib.parse

from dataclasses import dataclass
from http.cookies import SimpleCookie
from importlib import import_module
from json import dumps, loads

from typing_extensions import TYPE_CHECKING, Any

from django.conf import settings
from django.contrib.auth import (
    BACKEND_SESSION_KEY,
    HASH_SESSION_KEY,
    SESSION_KEY,
    get_user_model,
)

if TYPE_CHECKING:
    from django.contrib.auth.base_user import AbstractBaseUser


ATTEMPTS = 4
BODY_BYTES_MAX = 16 << 20
BODY_SHOWN = 200
FORM_NAME_FORBIDDEN = frozenset('"\r\n')
HOST = '127.0.0.1'
METHODS = frozenset(('DELETE', 'GET', 'PATCH', 'POST', 'PUT'))
PORT = 8000
PORT_MAX = 65535
RETRY_INTERVAL = 0.1
SERVER_ERROR = 500
TIMEOUT = 30


class UnreachableError(ConnectionError):
    pass


@dataclass(frozen=True)
class Upload:
    content: bytes
    name: str
    content_type: str = 'application/octet-stream'


@dataclass(frozen=True)
class Response:
    body: bytes
    headers: dict[str, str]
    status: int

    @property
    def ok(self) -> bool:
        return self.status < 400

    @property
    def server_error(self) -> bool:
        return self.status >= SERVER_ERROR

    @property
    def text(self) -> str:
        return self.body.decode(errors='replace')

    def json(self) -> Any:
        return loads(self.body)


def _encoded(
    method: str,
    path: str,
    *,
    data: dict[str, Any] | None,
    files: dict[str, Upload] | None,
    json: Any,
) -> tuple[bytes, str]:
    assert method in METHODS
    assert path.startswith('/')
    assert isinstance(data, (dict, type(None)))
    assert isinstance(files, (dict, type(None)))
    assert not isinstance(json, bytes)

    if data is not None:
        if json is not None:
            message = f'{method} {path} sends a form or JSON, not both'
            raise ValueError(message)

    if files is not None:
        if json is not None:
            message = f'{method} {path} sends files in a form, not beside JSON'
            raise ValueError(message)

        return _multipart(data or {}, files)

    if json is not None:
        return dumps(json, default=str).encode(), 'application/json'

    if data is not None:
        form = urllib.parse.urlencode(data, doseq=True).encode()
        return form, 'application/x-www-form-urlencoded'

    return b'', ''


def _form_name_check(name: str) -> None:
    assert isinstance(name, str)

    if not name:
        message = 'a form field or file name is empty'
        raise ValueError(message)

    if FORM_NAME_FORBIDDEN.intersection(name):
        message = f'the form name {name!r} holds a quote or a line break'
        raise ValueError(message)


def _multipart(data: dict[str, Any], files: dict[str, Upload]) -> tuple[bytes, str]:
    assert isinstance(data, dict)
    assert isinstance(files, dict)

    parts = []

    for name, value in data.items():
        _form_name_check(name)

        values = value if isinstance(value, (list, tuple)) else [value]

        for item in values:
            head = f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
            parts.append(head.encode() + str(item).encode())

    for name, upload in files.items():
        _form_name_check(name)
        _form_name_check(upload.name)

        if FORM_NAME_FORBIDDEN.intersection(upload.content_type):
            message = f'the content type {upload.content_type!r} holds a quote or a line break'
            raise ValueError(message)

        head = (
            f'Content-Disposition: form-data; name="{name}"; filename="{upload.name}"\r\n'
            f'Content-Type: {upload.content_type}\r\n\r\n'
        )

        parts.append(head.encode() + upload.content)

    boundary = hashlib.sha256(b'\0'.join(parts)).hexdigest()
    delimiter = f'--{boundary}'.encode()

    assert not any(delimiter in part for part in parts)

    body = b''.join(delimiter + b'\r\n' + part + b'\r\n' for part in parts)

    return body + delimiter + b'--\r\n', f'multipart/form-data; boundary={boundary}'


class Client:
    def __init__(self, host: str = HOST, port: int = PORT) -> None:
        assert len(host) > 0
        assert 0 < port <= PORT_MAX

        self.cookies: dict[str, str] = {}
        self.host = host
        self.last: dict[str, Any] = {}
        self.port = port
        self.server_errors: list[str] = []

    def _send(self, method: str, path: str, body: bytes, headers: dict[str, str]) -> Response:
        assert method in METHODS
        assert path.startswith('/')
        assert isinstance(body, bytes)
        assert 'Host' in headers

        connection = http.client.HTTPConnection(self.host, self.port, timeout=TIMEOUT)

        try:
            connection.request(method, path, body, headers)
            raw = connection.getresponse()
            payload = raw.read(BODY_BYTES_MAX + 1)
            received = {key.lower(): value for key, value in raw.getheaders()}
            cookies = raw.headers.get_all('Set-Cookie') or []
        finally:
            connection.close()

        if len(payload) > BODY_BYTES_MAX:
            message = f'{method} {path} answered more than {BODY_BYTES_MAX} bytes'
            raise ValueError(message)

        for header in cookies:
            jar = SimpleCookie()

            jar.load(header)

            for name, morsel in jar.items():
                self.cookies[name] = morsel.value

        return Response(body=payload, headers=received, status=raw.status)

    def delete(self, path: str, *, headers: dict[str, str] | None = None) -> Response:
        assert path.startswith('/')
        assert isinstance(headers, (dict, type(None)))

        return self.request('DELETE', path, headers=headers)

    def force_login(self, user: AbstractBaseUser) -> None:
        assert user.pk is not None

        engine = import_module(settings.SESSION_ENGINE)
        session = engine.SessionStore()
        session[SESSION_KEY] = user._meta.pk.value_to_string(user)
        session[BACKEND_SESSION_KEY] = settings.AUTHENTICATION_BACKENDS[0]
        session[HASH_SESSION_KEY] = user.get_session_auth_hash()

        session.save()

        self.cookies[settings.SESSION_COOKIE_NAME] = session.session_key

    def get(
        self,
        path: str,
        data: dict[str, Any] | None = None,
        *,
        headers: dict[str, str] | None = None,
    ) -> Response:
        assert path.startswith('/')
        assert isinstance(data, (dict, type(None)))
        assert isinstance(headers, (dict, type(None)))

        query = f'?{urllib.parse.urlencode(data, doseq=True)}' if data else ''
        return self.request('GET', path + query, headers=headers)

    def login(self, **lookup: Any) -> None:
        user = get_user_model()._default_manager.get(**lookup)
        self.force_login(user)

    def patch(
        self,
        path: str,
        data: dict[str, Any] | None = None,
        *,
        headers: dict[str, str] | None = None,
        json: Any = None,
    ) -> Response:
        assert path.startswith('/')
        assert isinstance(data, (dict, type(None)))
        assert isinstance(headers, (dict, type(None)))
        assert not isinstance(json, bytes)

        return self.request('PATCH', path, data=data, headers=headers, json=json)

    def post(
        self,
        path: str,
        data: dict[str, Any] | None = None,
        *,
        files: dict[str, Upload] | None = None,
        headers: dict[str, str] | None = None,
        json: Any = None,
    ) -> Response:
        assert path.startswith('/')
        assert isinstance(data, (dict, type(None)))
        assert isinstance(files, (dict, type(None)))
        assert isinstance(headers, (dict, type(None)))
        assert not isinstance(json, bytes)

        return self.request('POST', path, data=data, files=files, headers=headers, json=json)

    def put(
        self,
        path: str,
        data: dict[str, Any] | None = None,
        *,
        headers: dict[str, str] | None = None,
        json: Any = None,
    ) -> Response:
        assert path.startswith('/')
        assert isinstance(data, (dict, type(None)))
        assert isinstance(headers, (dict, type(None)))
        assert not isinstance(json, bytes)

        return self.request('PUT', path, data=data, headers=headers, json=json)

    def request(
        self,
        method: str,
        path: str,
        *,
        data: dict[str, Any] | None = None,
        files: dict[str, Upload] | None = None,
        headers: dict[str, str] | None = None,
        json: Any = None,
    ) -> Response:
        assert method in METHODS
        assert path.startswith('/')
        assert isinstance(data, (dict, type(None)))
        assert isinstance(files, (dict, type(None)))
        assert isinstance(headers, (dict, type(None)))
        assert not isinstance(json, bytes)

        body, content_type = _encoded(method, path, data=data, files=files, json=json)
        sent = {'Host': 'localhost'}

        if content_type:
            sent['Content-Type'] = content_type

        sent.update(headers or {})

        failure = None

        for attempt in range(ATTEMPTS):
            if self.cookies:
                sent['Cookie'] = '; '.join(
                    f'{name}={value}' for name, value in self.cookies.items()
                )

            try:
                response = self._send(method, path, body, sent)
            except (OSError, http.client.HTTPException) as error:
                failure = error
                time.sleep(RETRY_INTERVAL * (attempt + 1))

                continue

            if response.server_error:
                self.server_errors.append(f'{method} {path} answered {response.status}')

            self.last = {
                'body': response.text[:BODY_SHOWN],
                'request': f'{method} {path}',
                'status': response.status,
            }

            return response

        message = f'{method} {path} failed {ATTEMPTS} times, last with {failure!r}'
        raise UnreachableError(message)
