# SPDX-License-Identifier: Apache-2.0
"""The Digi-Key tools against a loopback stub of the token and keyword-search endpoints."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.sandbox import SandboxInstall
from open_kicad_mcp.providers import digikey
from open_kicad_mcp.tools.parts_sourcing.digikey import PROBE
from tests.helpers import Tools

from .stubs import Answer, Request, StubServer, reply, stub_server

CLIENT_ID = "client-id-1234"
SECRET = "client-secret-5678"
CREDENTIALS = {"OKM_DIGIKEY_CLIENT_ID": CLIENT_ID, "OKM_DIGIKEY_CLIENT_SECRET": SECRET}
SEARCH = digikey.SEARCH_PATH
TOKEN = digikey.TOKEN_PATH


def variation(number: str, packaging: str = "Cut Tape (CT)") -> dict[str, Any]:
    return {
        "DigiKeyProductNumber": number,
        "PackageType": {"Id": 2, "Name": packaging},
        "MinimumOrderQuantity": 1,
        "MarketPlace": False,
        "StandardPricing": [
            {"BreakQuantity": 1, "UnitPrice": 0.1, "TotalPrice": 0.1},
            {"BreakQuantity": 10, "UnitPrice": 0.05, "TotalPrice": 0.5},
        ],
    }


def product(
    mpn: str, *, status: int = 0, stock: int = 100, variations: Any = None
) -> dict[str, Any]:
    return {
        "ManufacturerProductNumber": mpn,
        "Manufacturer": {"Id": 1, "Name": "Example"},
        "Description": {"ProductDescription": f"Part {mpn}", "DetailedDescription": "Long"},
        "ProductStatus": {"Id": status, "Status": "Aktiv" if status == 0 else "Obsolete"},
        "QuantityAvailable": stock,
        "UnitPrice": 0.1,
        "DatasheetUrl": f"https://example.invalid/{mpn}.pdf",
        "ProductUrl": f"https://example.invalid/{mpn}",
        "Parameters": [{"ParameterId": 1, "ParameterText": "Resistance", "ValueText": "10k"}],
        "ProductVariations": [variation(f"{mpn}-ND")] if variations is None else variations,
    }


CATALOGUE: dict[str, list[dict[str, Any]]] = {
    PROBE: [product(PROBE)],
    "DK-A": [product("MPN-A", variations=[variation("DK-A")])],
    "MPN-B": [product("MPN-B")],
    "DK-OLD": [],
    "MPN-D": [product("MPN-D", stock=0)],
    "MPN-E": [product("MPN-E", variations=[])],
    "MPN-OBS": [product("MPN-OBS", status=1)],
    "REELS": [
        product(
            "REELS",
            variations=[
                variation("R-TR", "Tape & Reel (TR)"),
                variation("R-CT", "Cut Tape (CT)"),
                variation("R-DKR", "Digi-Reel®"),
            ],
        )
    ],
}


class DigiKeyStub:
    def __init__(self, server: StubServer) -> None:
        self.server = server
        self.tokens = 0
        self.failures: list[Answer] = []
        server.route("POST", TOKEN, self.token)
        server.route("POST", SEARCH, self.search)

    def token(self, request: Request) -> Answer:
        form = request.form()
        if (form.get("client_id"), form.get("client_secret")) != (CLIENT_ID, SECRET):
            return reply(401, {"error": "invalid_client"})
        assert form["grant_type"] == "client_credentials"
        self.tokens += 1
        return reply(200, {"access_token": f"token-{self.tokens}", "expires_in": 599})

    def search(self, request: Request) -> Answer:
        headers = {k.lower(): v for k, v in request.headers.items()}
        if not all(f"x-digikey-locale-{k}" in headers for k in ("site", "language", "currency")):
            return reply(404, {"detail": "locale"})
        assert headers["x-digikey-client-id"] == CLIENT_ID
        assert headers["authorization"] == f"Bearer token-{self.tokens}"
        if self.failures:
            return self.failures.pop(0)
        body = request.json()
        found = CATALOGUE.get(body["Keywords"], [])
        if body["Keywords"] == "FAIL":
            return reply(500, b"broken")
        return reply(
            200,
            {
                "Products": found[: body["Limit"]],
                "ProductsCount": len(found),
                "ExactMatches": found[:1],
            },
        )

    def searches(self) -> list[Request]:
        return [r for r in self.server.requests if r.path == SEARCH]


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    seen: list[float] = []
    monkeypatch.setattr(digikey, "pause", seen.append)
    return seen


@pytest.fixture
def stub(waits: list[float]) -> Iterator[DigiKeyStub]:
    with stub_server() as server:
        yield DigiKeyStub(server)


def online(tmp_path: Path, stub: DigiKeyStub, **settings: Any) -> Tools:
    values: dict[str, Any] = {
        "providers": frozenset({"digikey"}),
        "credentials": CREDENTIALS,
        "digikey_api_url": stub.server.url,
        **settings,
    }
    return Tools(tmp_path, **values)


LIBRARY = """(kicad_symbol_lib (version 20231120) (generator "test")
  (symbol "A" (property "Reference" "R" (at 0 0 0)) (property "DigiKey" "DK-A" (at 0 0 0)))
  (symbol "B" (property "Reference" "R" (at 0 0 0))
    (property "MANUFACTURER PART NUMBER" "MPN-B" (at 0 0 0)))
  (symbol "C" (property "Reference" "R" (at 0 0 0)) (property "MPN" "~" (at 0 0 0)))
  (symbol "D" (property "Reference" "U" (at 0 0 0)) (property "Digi-Key_PN" "DK-OLD" (at 0 0 0))
    (property "MPN" "MPN-D" (at 0 0 0)))
  (symbol "E" (property "Reference" "U" (at 0 0 0)) (property "MPN" "MPN-E" (at 0 0 0)))
)
"""


def library(tmp_path: Path, text: str = LIBRARY) -> str:
    path = tmp_path / "parts.kicad_sym"
    path.write_text(text)
    return str(path)


async def test_switched_off_makes_no_request(tmp_path: Path, stub: DigiKeyStub) -> None:
    tools = Tools(tmp_path, credentials=CREDENTIALS, digikey_api_url=stub.server.url)
    for name, args in [
        ("digikey_test_connection", {}),
        ("digikey_search_parts", {"keywords": "x"}),
        ("digikey_check_library_availability", {"library": library(tmp_path)}),
    ]:
        error = await tools.fail(name, **args)
        assert (error["reason"], error["config_key"]) == ("provider_disabled", "OKM_ENABLE_DIGIKEY")
    assert stub.server.requests == []


async def test_scn_sc_prt_028(tmp_path: Path, stub: DigiKeyStub) -> None:
    tools = online(tmp_path, stub, credentials={})
    for name, args in [
        ("digikey_test_connection", {}),
        ("digikey_search_parts", {"keywords": "x"}),
        ("digikey_check_library_availability", {"library": str(tmp_path / "missing.kicad_sym")}),
    ]:
        error = await tools.fail(name, **args)
        assert error["kind"] == "credentials_missing"
        assert error["missing"] == ["OKM_DIGIKEY_CLIENT_ID", "OKM_DIGIKEY_CLIENT_SECRET"]
    short = online(tmp_path, stub, credentials={**CREDENTIALS, "OKM_DIGIKEY_CLIENT_ID": "abc"})
    error = await short.fail("digikey_test_connection")
    assert (error["kind"], error["reason"]) == ("credentials_missing", "too_short")
    assert stub.server.requests == []


async def test_scn_sc_prt_029(tmp_path: Path, stub: DigiKeyStub) -> None:
    failed, body = await online(tmp_path, stub).raw(
        "digikey_search_parts", keywords="x", clientSecret="s3cr3t"
    )
    assert failed
    assert body["error"]["reason"] == "credential_in_arguments"
    assert body["error"]["field"] == "clientSecret"
    assert "s3cr3t" not in str(body)
    assert stub.server.requests == []


async def test_connection_and_rejection(tmp_path: Path, stub: DigiKeyStub) -> None:
    body = await online(tmp_path, stub).ok("digikey_test_connection")
    assert body["ok"]
    assert body["products_returned"] == 1
    assert body["token_expires_in_s"] == 599
    assert body["locale"] == {"site": "US", "language": "en", "currency": "USD"}
    wrong = {**CREDENTIALS, "OKM_DIGIKEY_CLIENT_SECRET": "wrong-secret"}
    error = await online(tmp_path, stub, credentials=wrong).fail("digikey_test_connection")
    assert (error["kind"], error["reason"]) == ("credentials_missing", "rejected")
    assert "Product Information v4" in error["hint"]
    assert "wrong-secret" not in str(error)


async def test_scn_sc_prt_030(tmp_path: Path, stub: DigiKeyStub) -> None:
    tools = online(tmp_path, stub, digikey_locale_site="DE", digikey_locale_language="de")
    body = await tools.ok(
        "digikey_search_parts", keywords="REELS", prefer_packaging="CT", locale={"currency": "EUR"}
    )
    assert body["locale"] == {"site": "DE", "language": "de", "currency": "EUR"}
    sent = {k.lower(): v for k, v in stub.searches()[-1].headers.items()}
    assert sent["x-digikey-locale-site"] == "DE"
    assert sent["x-digikey-locale-currency"] == "EUR"
    found = body["products"][0]
    assert found["digikey_part_number"] == "R-CT"
    assert found["packaging"] == "Cut Tape (CT)"
    assert found["active"]
    assert found["status"] == "Aktiv"
    assert found["status_id"] == 0
    assert [v["digikey_part_number"] for v in found["variations"]] == ["R-TR", "R-CT", "R-DKR"]
    assert found["variations"][0]["pricing"][1] == {"quantity": 10, "unit_price": 0.05}
    assert found["parameters"] == [{"name": "Resistance", "value": "10k"}]
    assert body["exact_matches"] == 1
    assert body["products_count"] == 1
    reel = await tools.ok("digikey_search_parts", keywords="REELS", prefer_packaging="DKR")
    assert reel["products"][0]["digikey_part_number"] == "R-DKR"
    plain = await tools.ok("digikey_search_parts", keywords="REELS")
    assert plain["products"][0]["digikey_part_number"] == "R-TR"
    old = await tools.ok("digikey_search_parts", keywords="MPN-OBS", limit=500)
    assert old["products"][0]["active"] is False
    assert stub.searches()[-1].json() == {"Keywords": "MPN-OBS", "Limit": 50, "Offset": 0}
    error = await tools.fail("digikey_search_parts", keywords="  ")
    assert (error["kind"], error["field"]) == ("invalid_argument", "keywords")


async def test_scn_sc_prt_031(tmp_path: Path, stub: DigiKeyStub, waits: list[float]) -> None:
    tools = online(tmp_path, stub)
    for _ in range(3):
        await tools.ok("digikey_search_parts", keywords="MPN-B")
    assert stub.tokens == 1
    stub.failures.append(reply(429, {}, **{"Retry-After": "86400"}))
    await tools.ok("digikey_search_parts", keywords="MPN-B")
    assert max(waits) == 30
    assert all(0 <= w <= 30 for w in waits)
    stub.failures.append(reply(429, {}))
    waits.clear()
    await tools.ok("digikey_search_parts", keywords="MPN-B")
    assert digikey.BUSY_WAIT_S in waits
    stub.failures.append(reply(400, f"bad client {CLIENT_ID} with {SECRET}".encode()))
    error = await tools.fail("digikey_search_parts", keywords="MPN-B")
    assert error["kind"] == "external_tool_failed"
    assert "***" in error["message"]
    assert CLIENT_ID not in str(error)
    assert SECRET not in str(error)
    # A refused token is dropped and fetched again, once.
    stub.failures.append(reply(401, {}))
    await tools.ok("digikey_search_parts", keywords="MPN-B")
    assert stub.tokens == 2
    stub.failures.extend([reply(503, {}), reply(503, {})])
    error = await tools.fail("digikey_search_parts", keywords="MPN-B")
    assert (error["kind"], error["status"]) == ("network_error", 503)


async def test_locale_rejection_is_explained(tmp_path: Path, stub: DigiKeyStub) -> None:
    stub.failures.append(reply(404, {}))
    error = await online(tmp_path, stub).fail("digikey_search_parts", keywords="MPN-B")
    assert (error["kind"], error["reason"]) == ("external_tool_failed", "locale_rejected")
    assert "US/en/USD" in error["message"]


async def test_scn_sc_prt_032(tmp_path: Path, stub: DigiKeyStub) -> None:
    tools = online(tmp_path, stub)
    path = library(tmp_path)
    body = await tools.ok("digikey_check_library_availability", library=path)
    states = {r["symbol"]: (r["state"], r["searched_by"]) for r in body["results"]}
    assert states == {
        "A": ("available", "supplier_part_number"),
        "B": ("available", "mpn"),
        "C": ("no_part_number", None),
        "D": ("no_stock", "mpn"),
        "E": ("not_orderable", "mpn"),
    }
    assert body["needs_attention"] == ["C", "D", "E"]
    assert body["outcome"] == "complete"
    assert body["counts"] == {
        "available": 2,
        "no_part_number": 1,
        "no_stock": 1,
        "not_orderable": 1,
    }
    assert body["results"][0]["digikey_part_number"] == "DK-A"
    assert not any(r.json()["Keywords"] == "~" for r in stub.searches())
    body = await tools.ok("digikey_check_library_availability", library=path, max_symbols=2)
    assert body["truncated"]
    assert body["checked"] == 2
    first = await tools.ok(
        "digikey_check_library_availability", library=path, symbols=["D"], search_by_mpn_first=True
    )
    assert first["results"][0]["search_term"] == "MPN-D"

    failing = "".join(f'  (symbol "F{i}" (property "MPN" "FAIL" (at 0 0 0)))\n' for i in range(7))
    mixed = library(tmp_path, LIBRARY.replace('  (symbol "B"', failing + '  (symbol "B"', 1))
    body = await tools.ok("digikey_check_library_availability", library=mixed, max_symbols=10)
    assert body["errors"] == 5
    assert body["checked"] == 6
    assert body["outcome"] == "partial"
    assert body["aborted"]
    assert "4 symbols not checked" in body["aborted"]
    error = await tools.fail("digikey_check_library_availability", library=mixed, symbols=["F0"])
    assert (error["kind"], error["outcome"]) == ("network_error", "failed")
    partial = await tools.ok(
        "digikey_check_library_availability", library=mixed, symbols=["F0", "A"]
    )
    assert partial["outcome"] == "partial"
    assert partial["errors"] == 1


async def test_scn_sc_prt_033(tmp_path: Path, stub: DigiKeyStub) -> None:
    sheet = tmp_path / "board.kicad_sch"
    sheet.write_text('(kicad_sch (version 20231120) (generator "eeschema"))\n')
    error = await online(tmp_path, stub).fail(
        "digikey_check_library_availability", library=str(sheet)
    )
    assert error["kind"] == "invalid_argument"
    assert error["root"] == "kicad_sch"
    error = await online(tmp_path, stub).fail(
        "digikey_check_library_availability", library=str(tmp_path / "none.kicad_sym")
    )
    assert error["kind"] == "not_found"


@pytest.mark.kicad
async def test_a_stock_library_by_nickname(
    tmp_path: Path,
    stub: DigiKeyStub,
    kicad_install: SandboxInstall,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in [n for n in os.environ if n.startswith("KICAD")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("KICAD_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("KICAD_DOCUMENTS_HOME", str(tmp_path / "documents"))
    tools = online(tmp_path, stub, kicad_cli=Path(kicad_install.cli))
    body = await tools.ok(
        "digikey_check_library_availability", library="Amplifier_Operational", symbols=["LM358"]
    )
    assert Path(body["library"]).stem == "Amplifier_Operational"
    assert [(r["symbol"], r["state"]) for r in body["results"]] == [("LM358", "no_part_number")]
    assert stub.searches() == []
