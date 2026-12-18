# SPDX-License-Identifier: Apache-2.0
"""A loopback HTTP server for the online providers, answering by method and path.

Shapes follow the providers' public documentation; nothing here was copied from a live service.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit


@dataclass
class Request:
    method: str
    path: str
    query: dict[str, list[str]]
    headers: dict[str, str]
    body: bytes

    def json(self) -> Any:
        return json.loads(self.body)

    def form(self) -> dict[str, str]:
        return {k: v[0] for k, v in parse_qs(self.body.decode()).items()}


Answer = tuple[int, dict[str, str], bytes]
Route = Callable[[Request], Answer]


def reply(status: int = 200, data: Any = None, **headers: str) -> Answer:
    body = b"" if data is None else data if isinstance(data, bytes) else json.dumps(data).encode()
    return status, {"Content-Type": "application/json", **headers}, body


class StubServer:
    def __init__(self) -> None:
        self.routes: dict[tuple[str, str], Route] = {}
        self.requests: list[Request] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                outer.answer(self, "GET")

            def do_POST(self) -> None:
                outer.answer(self, "POST")

            def log_message(self, format: str, *args: Any) -> None: ...

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def route(self, method: str, path: str, answer: Route | Answer) -> None:
        self.routes[(method, path)] = answer if callable(answer) else (lambda _r: answer)

    def json(self, path: str, data: Any, method: str = "GET") -> None:
        self.route(method, path, reply(200, data))

    def hits(self, path: str) -> int:
        return sum(r.path == path for r in self.requests)

    def answer(self, handler: BaseHTTPRequestHandler, method: str) -> None:
        parts = urlsplit(handler.path)
        length = int(handler.headers.get("Content-Length") or 0)
        request = Request(
            method,
            parts.path,
            parse_qs(parts.query),
            dict(handler.headers),
            handler.rfile.read(length) if length else b"",
        )
        self.requests.append(request)
        route = self.routes.get((method, parts.path))
        status, headers, body = route(request) if route else reply(404, {"error": "no route"})
        handler.send_response(status)
        for name, value in {"Content-Length": str(len(body)), **headers}.items():
            handler.send_header(name, value)
        handler.end_headers()
        handler.wfile.write(body)


@contextmanager
def stub_server() -> Iterator[StubServer]:
    server = StubServer()
    try:
        yield server
    finally:
        server.server.shutdown()
        server.server.server_close()
