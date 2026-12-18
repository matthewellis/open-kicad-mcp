# SPDX-License-Identifier: Apache-2.0
"""The parts registry tools against a loopback stub registry."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.helpers import Tools

from .stubs import StubServer, reply, stub_server

REGISTRY = frozenset({"parts_registry"})
FOOTPRINT = b'(footprint "USB_C" (version 20240108))\n'


@pytest.fixture
def registry() -> Iterator[StubServer]:
    with stub_server() as running:
        yield running


def publish(server: StubServer, other: str = "") -> None:
    base = server.url
    server.json(
        "/parts.json",
        {
            "parts": [
                {
                    "id": "usb-c-16p",
                    "name": "USB C Receptacle 16P",
                    "category": "Connectors",
                    "family": "USB",
                    "manufacturer": "Example",
                    "keywords": ["USB-C", "connector"],
                    "verified": True,
                    "pins": 16,
                    "files": {"footprint": f"{base}/f/USB_C.kicad_mod"},
                },
                {
                    "id": "usb-c-6p",
                    "name": "USB C power only",
                    "category": "Conn",
                    "keywords": "usb-c power connector",
                    "verified": False,
                },
                {"id": "lm358", "name": "LM358", "category": "Amplifiers", "family": "Op amps"},
                "not a part",
            ]
        },
    )
    server.json(
        "/parts/usb-c-16p.json",
        {
            "id": "usb-c-16p",
            "name": "USB C Receptacle 16P",
            "files": {
                "footprint": f"{base}/f/USB_C.kicad_mod",
                "symbol": f"{base}/s/payload.ps1",
                "datasheet_pdf": "https://elsewhere.example/ds.pdf",
            },
            "provenance": {"source": "drawn from datasheet"},
            "parameters": {"pins": 16},
        },
    )
    server.json(
        "/parts/..%2F..%2Fevil.json",
        {"id": "../../evil", "files": {"footprint": f"{other or base}/x/../../.bashrc"}},
    )
    server.route("GET", "/f/USB_C.kicad_mod", reply(200, FOOTPRINT))
    server.route("GET", "/s/payload.ps1", reply(200, b"(kicad_symbol_lib)\n"))
    server.route("GET", "/x/../../.bashrc", reply(200, FOOTPRINT))


def online(tmp_path: Path, server: StubServer, **settings: Any) -> Tools:
    return Tools(tmp_path, providers=REGISTRY, parts_registry_url=server.url + "/", **settings)


async def test_switched_off_makes_no_request(tmp_path: Path, registry: StubServer) -> None:
    tools = Tools(tmp_path, parts_registry_url=registry.url)
    for name, args in [
        ("search_parts_registry", {"query": "usb"}),
        ("get_registry_part", {"id": "x"}),
        ("download_registry_part", {"id": "x", "format": "step", "dest_dir": str(tmp_path)}),
    ]:
        error = await tools.fail(name, **args)
        assert (error["kind"], error["reason"]) == ("not_permitted", "provider_disabled")
        assert error["config_key"] == "OKM_ENABLE_PARTS_REGISTRY"
    assert registry.requests == []


async def test_scn_sc_prt_024(tmp_path: Path, registry: StubServer) -> None:
    tools = Tools(tmp_path, providers=REGISTRY)
    for name, args in [
        ("search_parts_registry", {"query": "usb"}),
        ("get_registry_part", {"id": "x"}),
        ("download_registry_part", {"id": "x", "format": "step", "dest_dir": str(tmp_path)}),
    ]:
        error = await tools.fail(name, **args)
        assert error["kind"] == "credentials_missing"
        assert error["missing"] == ["OKM_PARTS_REGISTRY_URL"]
    assert registry.requests == []


async def test_scn_sc_prt_025(tmp_path: Path, registry: StubServer) -> None:
    publish(registry)
    tools = online(tmp_path, registry)
    body = await tools.ok("search_parts_registry", query="USB-C")
    assert [r["id"] for r in body["results"]] == ["usb-c-16p", "usb-c-6p"]
    assert body["parts_searched"] == 3
    assert body["registry"] == registry.url
    first = body["results"][0]
    assert first["verified"]
    assert first["pin_count"] == 16
    assert first["has_footprint"]
    assert not first["has_symbol"]
    assert first["page_url"] is None
    body = await tools.ok("search_parts_registry", query="usb", category="conn")
    assert body["total_matches"] == 2
    body = await tools.ok("search_parts_registry", query="connector usb", verified_only=True)
    assert [r["id"] for r in body["results"]] == ["usb-c-16p"]
    body = await tools.ok("search_parts_registry", query="lm358 usb")
    assert body["count"] == 0
    assert "custom" in body["hint"]
    body = await tools.ok("search_parts_registry", query="usb", limit=1)
    assert body["truncated"]
    assert body["count"] == 1
    assert body["total_matches"] == 2
    exact = await tools.ok("search_parts_registry", query="lm358")
    assert exact["results"][0]["id"] == "lm358"
    assert registry.hits("/parts.json") == 1
    # Another address is another cache entry.
    with stub_server() as other:
        publish(other)
        await online(tmp_path, other).ok("search_parts_registry", query="usb")
        assert other.hits("/parts.json") == 1

    part = await tools.ok("get_registry_part", id="usb-c-16p")
    assert part["license"] == "unknown"
    assert part["parameters"] == {"pins": 16}
    kinds = {f["kind"]: f["allowed"] for f in part["files"]}
    assert kinds == {"footprint": True, "symbol": True, "other": False}
    error = await tools.fail("get_registry_part", id="nothing")
    assert (error["kind"], error["what"]) == ("not_found", "registry_part")


async def test_a_malformed_index_is_refused(tmp_path: Path, registry: StubServer) -> None:
    registry.json("/parts.json", {"items": []})
    error = await online(tmp_path, registry).fail("search_parts_registry", query="x")
    assert (error["kind"], error["reason"]) == ("invalid_argument", "registry_shape")


async def test_scn_sc_prt_026(tmp_path: Path, registry: StubServer) -> None:
    publish(registry)
    tools = online(tmp_path, registry)
    dest = tmp_path / "Lib.pretty"
    dest.mkdir()
    args = {"id": "usb-c-16p", "dest_dir": str(dest)}
    body = await tools.ok("download_registry_part", format="kicad_mod", **args)
    assert body["path"] == str(dest / "USB_C.kicad_mod")
    assert body["bytes"] == len(FOOTPRINT)
    assert (dest / "USB_C.kicad_mod").read_bytes() == FOOTPRINT
    assert "register_footprint_library" in body["next_steps"][0]
    assert body["license"] == "unknown"
    body = await tools.ok("download_registry_part", format="kicad_sym", **args)
    assert Path(body["path"]).name == "usb-c-16p.kicad_sym"
    error = await tools.fail("download_registry_part", format="kicad_mod", **args)
    assert (error["kind"], error["reason"]) == ("conflict", "target_exists")
    await tools.ok("download_registry_part", format="kicad_mod", overwrite=True, **args)
    # A hostile id and path cannot leave the folder or make a dotfile.
    body = await tools.ok(
        "download_registry_part", id="../../evil", format="kicad_mod", dest_dir=str(dest)
    )
    assert body["path"] == str(dest / "_.._evil.kicad_mod")
    assert [p.name for p in dest.iterdir() if p.name.startswith(".")] == []


async def test_scn_sc_prt_027(tmp_path: Path, registry: StubServer) -> None:
    with stub_server() as foreign:
        foreign.route("GET", "/x/../../.bashrc", reply(200, b"x"))
        publish(registry, other=foreign.url.replace("127.0.0.1", "localhost"))
        dest = tmp_path / "out"
        dest.mkdir()
        args = {"id": "../../evil", "format": "kicad_mod", "dest_dir": str(dest)}
        error = await online(tmp_path, registry).fail("download_registry_part", **args)
        assert error["kind"] == "plan_blocked"
        assert "localhost" in error["reasons"][0]
        assert foreign.requests == []
        allowed = online(tmp_path, registry, parts_registry_asset_hosts=("LOCALHOST",))
        body = await allowed.ok("download_registry_part", **args)
        assert Path(body["path"]) == dest / "_.._evil.kicad_mod"
        assert foreign.hits("/x/../../.bashrc") == 1

        # A redirect to a foreign host is checked like the address itself.
        registry.json("/parts/hop.json", {"files": {"footprint": f"{registry.url}/hop.kicad_mod"}})
        target = foreign.url.replace("127.0.0.1", "localhost") + "/x/../../.bashrc"
        registry.route("GET", "/hop.kicad_mod", reply(302, b"", Location=target))
        foreign.requests.clear()
        error = await online(tmp_path, registry).fail(
            "download_registry_part", id="hop", format="kicad_mod", dest_dir=str(dest)
        )
        assert error["kind"] == "plan_blocked"
        assert foreign.requests == []

        registry.json("/parts/big.json", {"files": {"footprint": f"{registry.url}/big.kicad_mod"}})
        huge = {"Content-Length": str(60 << 20)}
        registry.route("GET", "/big.kicad_mod", reply(200, b"x", **huge))
        error = await online(tmp_path, registry).fail(
            "download_registry_part", id="big", format="kicad_mod", dest_dir=str(dest)
        )
        assert (error["kind"], error["reason"]) == ("invalid_argument", "file_too_large")
        assert not (dest / "big.kicad_mod").exists()

    registry.requests.clear()
    missing = {"id": "usb-c-16p", "format": "step", "dest_dir": str(tmp_path / "nope")}
    error = await online(tmp_path, registry).fail("download_registry_part", **missing)
    assert error["kind"] == "not_found"
    assert registry.requests == []
    error = await online(tmp_path, registry).fail(
        "download_registry_part", **{**missing, "dest_dir": str(dest)}
    )
    assert error["kind"] == "not_found"
    assert error["available"] == [
        "datasheet_pdf",
        "footprint",
        "symbol",
    ]
    error = await online(tmp_path, registry).fail(
        "download_registry_part", **{**missing, "dest_dir": "/"}
    )
    assert error["kind"] == "path_not_allowed"


def test_the_download_is_marked_destructive(tmp_path: Path) -> None:
    """Annotations are fixed per tool, and overwrite can replace a file."""
    spec = Tools(tmp_path).server.registry.tools["download_registry_part"][0]
    hints = spec.definition.annotations
    assert hints is not None
    assert hints.destructive_hint is True
    assert hints.read_only_hint is False
    assert "overwrite" in spec.description
