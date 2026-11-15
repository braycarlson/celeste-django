from __future__ import annotations

import http.server
import json
import socket
import threading

import pytest

from typing_extensions import TYPE_CHECKING, ClassVar

from celeste_django import client as client_module
from celeste_django.client import Client, UnreachableError

if TYPE_CHECKING:
    from collections.abc import Iterator


class Recorder(http.server.BaseHTTPRequestHandler):
    headers_seen: ClassVar[list[dict[str, str]]] = []
    requests: ClassVar[list[tuple[str, str, str, str, str]]] = []

    def _answer(self) -> None:
        length = int(self.headers.get('Content-Length') or 0)
        body = self.rfile.read(length).decode()

        recorded = (
            self.command,
            self.path,
            self.headers.get('Content-Type') or '',
            self.headers.get('Cookie') or '',
            body,
        )

        Recorder.headers_seen.append(dict(self.headers))
        Recorder.requests.append(recorded)

        status = 500 if self.path == '/boom' else 200
        payload = json.dumps({'path': self.path}).encode()

        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(payload)))
        self.send_header('Set-Cookie', 'visit=1; Path=/')
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self) -> None:
        self._answer()

    def do_POST(self) -> None:
        self._answer()


@pytest.fixture
def server() -> Iterator[int]:
    Recorder.headers_seen.clear()
    Recorder.requests.clear()
    instance = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Recorder)
    thread = threading.Thread(target=instance.serve_forever, daemon=True)

    thread.start()

    yield instance.server_address[1]

    instance.shutdown()
    instance.server_close()


def test_a_client_sends_forms_and_json_and_carries_cookies_between_requests(server: int) -> None:
    assert server > 0

    client = Client(port=server)
    first = client.post('/orders/', {'sku': 'A1', 'quantity': 2})
    second = client.post('/orders/', json={'sku': 'B2'})
    third = client.get('/orders/', {'page': 2})

    assert first.status == 200
    assert first.json() == {'path': '/orders/'}
    assert third.json() == {'path': '/orders/?page=2'}
    assert second.ok

    assert Recorder.requests == [
        ('POST', '/orders/', 'application/x-www-form-urlencoded', '', 'sku=A1&quantity=2'),
        ('POST', '/orders/', 'application/json', 'visit=1', '{"sku": "B2"}'),
        ('GET', '/orders/?page=2', '', 'visit=1', ''),
    ]


def test_a_header_the_caller_names_reaches_the_server_beside_the_body(server: int) -> None:
    assert server > 0

    client = Client(port=server)
    key = {'X-API-Key': 'test-key'}

    client.get('/products/', headers=key)
    client.post('/newsletter/', json={'email': 'a@b.c'}, headers=key)

    assert [seen.get('X-API-Key') for seen in Recorder.headers_seen] == ['test-key', 'test-key']
    assert Recorder.requests[1][2] == 'application/json'
    assert Recorder.requests[1][4] == '{"email": "a@b.c"}'


def test_a_server_error_is_returned_and_remembered_not_raised(server: int) -> None:
    assert server > 0

    client = Client(port=server)
    response = client.get('/boom')

    assert response.status == 500
    assert response.server_error
    assert client.server_errors == ['GET /boom answered 500']


def test_a_form_and_json_at_once_is_refused_before_anything_is_sent(server: int) -> None:
    assert server > 0

    client = Client(port=server)

    with pytest.raises(ValueError, match='not both'):
        client.post('/orders/', {'a': 1}, json={'a': 1})

    assert Recorder.requests == []


def test_a_server_that_never_answers_is_retried_then_reported_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert isinstance(monkeypatch, pytest.MonkeyPatch)

    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        port = probe.getsockname()[1]

    monkeypatch.setattr(client_module, 'RETRY_INTERVAL', 0.001)

    with pytest.raises(UnreachableError, match=f'failed {client_module.ATTEMPTS} times'):
        Client(port=port).get('/')
