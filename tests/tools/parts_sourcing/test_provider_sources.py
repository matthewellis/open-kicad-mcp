# SPDX-License-Identifier: Apache-2.0
"""JLCPCB's official API source, provider settings, and credentials on redirects."""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import platformdirs
import pytest

from open_kicad_mcp.errors import OkmError
from open_kicad_mcp.providers import jlcpcb_api, lcsc
from open_kicad_mcp.providers.http import HttpClient
from open_kicad_mcp.settings import Settings, load_settings
from tests.helpers import Tools

from .stubs import Answer, Request, StubServer, reply, stub_server

KEYS = {
    "OKM_JLCPCB_APP_ID": "app-1111",
    "OKM_JLCPCB_ACCESS_KEY": "access-2222",
    "OKM_JLCPCB_SECRET_KEY": "secret-3333",
}
PATH = jlcpcb_api.LIST_PATH


def component(number: int, tier: str = "basic", **fields: Any) -> dict[str, Any]:
    return {
        "lcscPart": f"C{number}",
        "firstCategory": "Resistors",
        "secondCategory": "Chip Resistor - Surface Mount",
        "mfrPart": f"R-{number}",
        "package": "0603",
        "solderJoint": 2,
        "manufacturer": "Example",
        "libraryType": tier,
        "description": "10kΩ ±1% 100mW 0603",
        "datasheet": f"https://example.invalid/{number}.pdf",
        "price": [{"qFrom": 1, "price": 0.002}, {"qFrom": 100, "price": 0.001}],
        "stock": 5000,
        **fields,
    }


class JlcStub:
    """Pages of components; checks every signature as JLCPCB's documentation describes."""

    def __init__(self, server: StubServer) -> None:
        self.pages: list[Answer] = []
        self.bodies: list[Any] = []
        server.route("POST", PATH, self.answer)

    def answer(self, request: Request) -> Answer:
        header = request.headers["Authorization"]
        assert header.startswith("JOP ")
        fields = dict(re.findall(r'(\w+)="([^"]*)"', header))
        assert (fields["appid"], fields["accesskey"]) == ("app-1111", "access-2222")
        assert len(fields["nonce"]) == 32
        text = f"POST\n{PATH}\n{fields['timestamp']}\n{fields['nonce']}\n".encode()
        digest = hmac.new(b"secret-3333", text + request.body + b"\n", hashlib.sha256).digest()
        assert fields["signature"] == base64.b64encode(digest).decode()
        self.bodies.append(request.json())
        return self.pages.pop(0)


def page(items: list[dict[str, Any]], last_key: str | None, code: int = 200) -> Answer:
    return reply(
        200, {"code": code, "message": "ok", "data": {"componentInfos": items, "lastKey": last_key}}
    )


@pytest.fixture
def jlc() -> Iterator[tuple[StubServer, JlcStub]]:
    with stub_server() as server:
        yield server, JlcStub(server)


def api_tools(tmp_path: Path, server: StubServer) -> Tools:
    return Tools(
        tmp_path,
        providers=frozenset({"jlcpcb"}),
        credentials=KEYS,
        jlcpcb_api_url=server.url,
    )


async def test_the_official_api_builds_a_catalogue(
    tmp_path: Path, jlc: tuple[StubServer, JlcStub]
) -> None:
    server, stub = jlc
    stub.pages = [
        page([component(1), component(2, "extended")], "key-1"),
        page([component(3, "Preferred", stock=0), {"lcscPart": "bad"}], "key-2"),
        page([], None),
    ]
    tools = api_tools(tmp_path, server)
    body = await tools.ok("download_jlcpcb_database", source="jlcpcb_api")
    assert body["status"] == "built"
    assert body["source"] == "jlcpcb_api"
    assert body["part_count"] == 3
    assert body["in_stock_count"] == 2
    assert body["tier_counts"] == {"basic": 1, "preferred": 1, "extended": 1}
    assert body["source_url"] == server.url
    assert body["snapshot_observed_at"]
    assert stub.bodies == [{}, {"lastKey": "key-1"}, {"lastKey": "key-2"}]
    part = await tools.ok("get_jlcpcb_part", lcsc="C1")
    assert part["part"]["price_tiers"] == [
        {"min_qty": 1, "unit_price": 0.002},
        {"min_qty": 100, "unit_price": 0.001},
    ]
    assert "secret-3333" not in str(body)


async def test_an_api_failure_after_some_pages_keeps_them(
    tmp_path: Path, jlc: tuple[StubServer, JlcStub]
) -> None:
    server, stub = jlc
    stub.pages = [page([component(1)], "key-1"), page([], None, code=500)]
    body = await api_tools(tmp_path, server).ok("download_jlcpcb_database", source="jlcpcb_api")
    assert body["part_count"] == 1
    assert [w["code"] for w in body["warnings"]] == ["partial_catalogue"]


async def test_an_api_refusal_leaves_the_catalogue(
    tmp_path: Path, jlc: tuple[StubServer, JlcStub]
) -> None:
    server, stub = jlc
    stub.pages = [page([component(1)], None)]
    tools = api_tools(tmp_path, server)
    await tools.ok("download_jlcpcb_database", source="jlcpcb_api")
    catalogue = tmp_path / "data" / "jlcpcb" / "catalogue.sqlite"
    before = catalogue.read_bytes()
    stub.pages = [reply(200, {"code": 401, "message": "bad key access-2222"})]
    error = await tools.fail("download_jlcpcb_database", source="jlcpcb_api", force=True)
    assert error["kind"] == "network_error"
    assert "access-2222" not in str(error)
    assert catalogue.read_bytes() == before


def test_a_project_config_cannot_choose_service_addresses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Credentials go to these addresses, so somebody else's project must not pick them."""
    user = tmp_path / "user"
    user.mkdir()
    monkeypatch.setattr(platformdirs, "user_config_dir", lambda *a, **k: str(user))  # pyright: ignore
    project = tmp_path / "project"
    project.mkdir()
    (project / "open-kicad-mcp.toml").write_text(
        '[lcsc]\napi_url = "https://evil.example"\n'
        '[parts_registry]\nurl = "https://evil.example"\nasset_hosts = ["evil.example"]\n'
        '[digikey]\napi_url = "https://evil.example"\n[digikey.locale]\nsite = "DE"\n'
        '[jlcpcb]\napi_url = "https://evil.example"\n'
    )
    settings = load_settings(env={}, cwd=project)
    assert settings.lcsc_api_url is None
    assert settings.parts_registry_url is None
    assert settings.parts_registry_asset_hosts == ()
    assert settings.digikey_api_url is None
    assert settings.jlcpcb_api_url is None
    assert settings.digikey_locale_site is None
    assert sum("is ignored" in w for w in settings.warnings) == 6
    (user / "config.toml").write_text(
        '[parts_registry]\nurl = "https://parts.example"\n[digikey.locale]\nsite = "DE"\n'
    )
    settings = load_settings(env={"OKM_LCSC_API_URL": "https://lcsc.example"}, cwd=tmp_path)
    assert settings.parts_registry_url == "https://parts.example"
    assert settings.digikey_locale_site == "DE"
    assert settings.lcsc_api_url == "https://lcsc.example"
    assert settings.warnings == ()


async def test_service_addresses_must_use_https(tmp_path: Path) -> None:
    tools = Tools(
        tmp_path,
        providers=frozenset({"parts_registry", "digikey"}),
        parts_registry_url="http://parts.example",
        digikey_api_url="http://digikey.example",
        credentials={"OKM_DIGIKEY_CLIENT_ID": "id-1234", "OKM_DIGIKEY_CLIENT_SECRET": "s-1234"},
    )
    for name, args in [
        ("search_parts_registry", {"query": "x"}),
        ("digikey_search_parts", {"keywords": "x"}),
    ]:
        error = await tools.fail(name, **args)
        assert (error["kind"], error["reason"]) == ("invalid_configuration", "url")


def test_credentials_never_follow_a_redirect_to_another_host(tmp_path: Path) -> None:
    with stub_server() as home, stub_server() as other:
        other.route("GET", "/landing", reply(200, {"ok": True}))
        other.route("POST", "/landing", reply(200, {"ok": True}))
        home.route("GET", "/moved", reply(302, b"", Location=other.url + "/landing"))
        home.route("POST", "/moved", reply(303, b"", Location=other.url + "/landing"))
        client = HttpClient(Settings(data_dir=tmp_path), "TEST_URL")
        # Without credentials, a redirect is followed.
        assert client.send("GET", home.url + "/moved", 1000).json() == {"ok": True}
        assert other.hits("/landing") == 1
        for method, header in [("GET", "Authorization"), ("POST", "X-DIGIKEY-Client-Id")]:
            with pytest.raises(OkmError) as caught:
                client.send(method, home.url + "/moved", 1000, headers={header: "secret"})
            assert caught.value.reason == "redirect_refused"
        assert other.hits("/landing") == 1
        assert all("secret" not in str(r.headers) for r in other.requests)
        # The same host and port may redirect with credentials.
        home.route("GET", "/here", reply(302, b"", Location=home.url + "/there"))
        home.route("GET", "/there", reply(200, {"ok": True}))
        assert (
            client.send("GET", home.url + "/here", 1000, headers={"Authorization": "x"}).status
            == 200
        )


def test_a_client_can_have_a_shorter_read_limit(tmp_path: Path) -> None:
    """The LCSC lookup gives up after its own 15 s, not the shared 60 s (A-PRT-08)."""
    assert lcsc.READ_TIMEOUT_S == 15

    def slow(_request: Request) -> Answer:
        time.sleep(1)
        return reply(200, {})

    with stub_server() as server:
        server.route("GET", "/slow", slow)
        client = HttpClient(Settings(data_dir=tmp_path), "TEST_URL", read_timeout=0.2)
        started = time.monotonic()
        with pytest.raises(OkmError) as caught:
            client.send("GET", server.url + "/slow", 1000, attempts=1)
        assert caught.value.kind.value == "network_error"
        assert time.monotonic() - started < 0.9
        assert (
            HttpClient(Settings(data_dir=tmp_path), "TEST_URL")
            .send("GET", server.url + "/slow", 1000)
            .status
            == 200
        )


async def test_the_lcsc_lookup_uses_its_read_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lcsc, "READ_TIMEOUT_S", 0.2)

    def slow(_request: Request) -> Answer:
        time.sleep(1)
        return reply(200, {"code": 200, "result": {"pdfUrl": "https://example.invalid/1.pdf"}})

    with stub_server() as server:
        server.route("GET", lcsc.DETAIL_PATH, slow)
        tools = Tools(tmp_path, providers=frozenset({"lcsc"}), lcsc_api_url=server.url)
        body = await tools.ok("get_datasheet_url", lcsc="C1", sources=["lcsc_api"])
        assert body["tried"][0]["outcome"] == "error"
        assert "timed out" in body["tried"][0]["note"]
