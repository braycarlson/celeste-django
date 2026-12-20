from __future__ import annotations

import http.server
import io
import json
import socket
import threading

import pytest

from typing_extensions import TYPE_CHECKING, Any, ClassVar

from django.core.files.uploadhandler import MemoryFileUploadHandler
from django.http.multipartparser import MultiPartParser

from celeste_django import client as client_module
from celeste_django.client import Client, UnreachableError, Upload

if TYPE_CHECKING:
    from collections.abc import Iterator


class Recorder(http.server.BaseHTTPRequestHandler):
    bodies: ClassVar[list[bytes]] = []
    headers_seen: ClassVar[list[dict[str, str]]] = []
    requests: ClassVar[list[tuple[str, str, str, str, str]]] = []

    def _answer(self) -> None:
        length = int(self.headers.get('Content-Length') or 0)
        raw = self.rfile.read(length)
        body = raw.decode(errors='replace')

        recorded = (
            self.command,
            self.path,
            self.headers.get('Content-Type') or '',
            self.headers.get('Cookie') or '',
            body,
        )

        Recorder.bodies.append(raw)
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
    Recorder.bodies.clear()
    Recorder.headers_seen.clear()
    Recorder.requests.clear()
    instance = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Recorder)
    thread = threading.Thread(target=instance.serve_forever, daemon=True)

    thread.start()

    yield instance.server_address[1]

    instance.shutdown()
    instance.server_close()


def _form_parsed(body: bytes, content_type: str) -> tuple[Any, Any]:
    assert isinstance(body, bytes)
    assert content_type.startswith('multipart/form-data; boundary=')

    meta = {'CONTENT_LENGTH': str(len(body)), 'CONTENT_TYPE': content_type}
    handlers = [MemoryFileUploadHandler()]
    parser = MultiPartParser(meta, io.BytesIO(body), handlers)

    return parser.parse()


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


def test_a_client_sends_fields_and_files_as_a_form_django_reads_back_byte_for_byte(
    server: int,
) -> None:
    assert server > 0

    client = Client(port=server)
    content = b'\r\n' + bytes(range(256)) + b'\r\n--\r\n\r\n' + bytes(range(255, -1, -1)) + b'\r'
    photo = Upload(content=content, name='front.jpg', content_type='image/jpeg')
    fields = {'note': 'front', 'tag': ['a', 'b']}
    response = client.post('/upload/', fields, files={'photo': photo})
    content_type = Recorder.requests[0][2]
    parsed, files = _form_parsed(Recorder.bodies[0], content_type)
    uploaded = files['photo']
    uploaded_content = uploaded.read()

    assert response.ok
    assert parsed['note'] == 'front'
    assert parsed.getlist('tag') == ['a', 'b']
    assert uploaded.name == 'front.jpg'
    assert uploaded.content_type == 'image/jpeg'
    assert uploaded_content == content


def test_a_form_sent_again_carries_the_same_bytes_so_a_replay_matches(server: int) -> None:
    assert server > 0

    client = Client(port=server)
    photo = Upload(content=b'\xff\xd8\xff\xe0', name='side.jpg', content_type='image/jpeg')

    client.post('/upload/', {'step': 2}, files={'photo': photo})
    client.post('/upload/', {'step': 2}, files={'photo': photo})

    other = Upload(content=b'\xff\xd8\xff\xe1', name='side.jpg', content_type='image/jpeg')

    client.post('/upload/', {'step': 2}, files={'photo': other})

    assert Recorder.bodies[0] == Recorder.bodies[1]
    assert Recorder.requests[0][2] == Recorder.requests[1][2]
    assert Recorder.requests[2][2] != Recorder.requests[0][2]


def test_a_file_beside_json_is_refused_before_anything_is_sent(server: int) -> None:
    assert server > 0

    client = Client(port=server)
    photo = Upload(content=b'photo', name='front.jpg')

    with pytest.raises(ValueError, match='not beside JSON'):
        client.post('/upload/', files={'photo': photo}, json={'a': 1})

    assert Recorder.requests == []


@pytest.mark.parametrize(
    ('field', 'name', 'content_type', 'refusal'),
    [
        ('photo"', 'front.jpg', 'image/jpeg', 'quote or a line break'),
        ('photo', 'front\r\n.jpg', 'image/jpeg', 'quote or a line break'),
        ('photo', 'front.jpg', 'image/jpeg\r\nX-Injected: 1', 'quote or a line break'),
        ('', 'front.jpg', 'image/jpeg', 'is empty'),
    ],
)
def test_a_form_name_that_would_break_its_part_header_is_refused_before_anything_is_sent(
    server: int,
    field: str,
    name: str,
    content_type: str,
    refusal: str,
) -> None:
    assert server > 0
    assert isinstance(field, str)
    assert isinstance(name, str)
    assert isinstance(content_type, str)
    assert len(refusal) > 0

    client = Client(port=server)
    photo = Upload(content=b'photo', name=name, content_type=content_type)

    with pytest.raises(ValueError, match=refusal):
        client.post('/upload/', files={field: photo})

    assert Recorder.requests == []
