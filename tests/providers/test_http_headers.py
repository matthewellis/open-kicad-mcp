# SPDX-License-Identifier: Apache-2.0
"""Request headers of HttpClient.get_text, which may carry a token."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from open_kicad_mcp.errors import OkmError
from open_kicad_mcp.providers.http import HttpClient
from open_kicad_mcp.settings import load_settings

TOKEN = "s3cret-token-value"
seen: list[tuple[int, str | None]] = []


class _Handler(BaseHTTPRequestHandler):
    target = ""

    def do_GET(self) -> None:
        port = self.connection.getsockname()[1]
        seen.append((port, self.headers.get("Authorization")))
        if self.path == "/move":
            self.send_response(302)
            self.send_header("Location", self.target)
            self.end_headers()
        elif self.path == "/same":
            self.send_response(302)
            self.send_header("Location", "/ok")
            self.end_headers()
        elif self.path == "/ok":
            body = b'["a"]'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, format: str, *args: object) -> None:
        pass


@contextmanager
def _server() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def client(tmp_path: Path) -> HttpClient:
    return HttpClient(load_settings(env={}, cwd=tmp_path), "test", sleep=lambda _: None)


def test_headers_are_sent_and_follow_same_origin_redirects(client: HttpClient) -> None:
    seen.clear()
    with _server() as url:
        headers = {"Authorization": f"Token {TOKEN}"}
        assert client.get_text(url + "/same", 100, headers) == '["a"]'
    assert [auth for _, auth in seen] == [f"Token {TOKEN}"] * 2
    with _server() as url:
        assert client.get_text(url + "/ok", 100) == '["a"]'


def test_no_cross_origin_redirect_with_headers(client: HttpClient) -> None:
    seen.clear()
    with _server() as first, _server() as second:
        _Handler.target = second + "/ok"
        with pytest.raises(OkmError) as caught:
            client.get_text(first + "/move", 100, {"Authorization": f"Token {TOKEN}"})
        assert caught.value.kind.value == "network_error"
        assert {port for port, _ in seen} == {int(first.rpartition(":")[2])}  # never the second
        assert client.get_text(first + "/move", 100) == '["a"]'  # without headers it may


def test_errors_never_show_header_values(client: HttpClient) -> None:
    with _server() as url, pytest.raises(OkmError) as caught:
        client.get_text(f"{url}/{TOKEN}", 100, {"Authorization": f"Token {TOKEN}"})
    text = str(caught.value.to_dict())
    assert TOKEN not in text
    assert "***" in text
