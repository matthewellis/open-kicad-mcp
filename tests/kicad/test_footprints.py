# SPDX-License-Identifier: Apache-2.0
"""Footprint transforms and library placement, on files and against KiCad itself."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from kipy.proto.board import board_commands_pb2, board_types_pb2
from kipy.proto.common import ApiStatusCode
from kipy.proto.common.commands import base_commands_pb2, editor_commands_pb2

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad import ipc
from open_kicad_mcp.kicad.board import (
    BoardDoc,
    BoardEdit,
    access,
    edit_board,
    facts_of,
    item_id,
    read_board,
)
from open_kicad_mcp.kicad.board.footprint_messages import build_message, lost_by_api
from open_kicad_mcp.kicad.board.footprint_model import (
    field_node,
    fields_of,
    flip,
    flip_layer,
    flip_problem,
    place,
    read_footprint,
    reference_of,
)
from open_kicad_mcp.kicad.board.footprints import (
    duplicate,
    flip_footprint,
    instantiate,
    require_flip,
)
from open_kicad_mcp.kicad.board.items import Facts, differences
from open_kicad_mcp.kicad.libraries import share_of
from open_kicad_mcp.kicad.sandbox import KiCadSandbox, SandboxInstall
from open_kicad_mcp.kicad.sexpr import Node, build, parse, parse_file, sym
from tests.fixtures.generator import write_divider_project
from tests.kicad.board_fakes import context, live_board, serve_board
from tests.kicad.test_ipc import FakeKiCad, fake

__all__ = ["fake", "live_board"]

#: A part with no symmetry: every child would show a wrong mirror or a wrong turn.
PART = """(footprint "Part" (version 20241229) (generator "pcbnew") (layer "F.Cu")
  (property "Reference" "REF**" (at 1 -3 0) (layer "F.SilkS")
    (uuid "00000000-0000-0000-0000-000000000001")
    (effects (font (size 1 1) (thickness 0.15)) (justify left top)))
  (property "Value" "Part" (at 0 3 90) (layer "F.Fab")
    (uuid "00000000-0000-0000-0000-000000000002")
    (effects (font (size 1 1) (thickness 0.15))))
  (attr smd)
  (fp_text user "${REFERENCE}" (at 0.5 0.25 180) (layer "F.Fab")
    (uuid "00000000-0000-0000-0000-000000000003")
    (effects (font (size 0.5 0.5) (thickness 0.08)) (justify right)))
  (fp_line (start -2 -1) (end 2 -1.5) (stroke (width 0.12) (type solid)) (layer "F.SilkS")
    (uuid "00000000-0000-0000-0000-000000000004"))
  (fp_arc (start -1 0) (mid 0 -0.6) (end 1 0) (stroke (width 0.1) (type solid)) (layer "F.Fab")
    (uuid "00000000-0000-0000-0000-000000000005"))
  (pad "1" smd roundrect (at -1.5 0.5 90) (size 1 0.6) (layers "F.Cu" "F.Paste" "F.Mask")
    (roundrect_rratio 0.25) (chamfer_ratio 0.3) (chamfer top_left)
    (uuid "00000000-0000-0000-0000-000000000006"))
  (pad "2" smd rect (at 1.5 -0.25) (size 0.8 1.2) (layers "F.Cu" "F.Mask")
    (uuid "00000000-0000-0000-0000-000000000007"))
  (pad "3" thru_hole circle (at 0 1.5) (size 1.2 1.2) (drill 0.6) (layers "*.Cu" "*.Mask")
    (remove_unused_layers no) (uuid "00000000-0000-0000-0000-000000000008"))
  (embedded_fonts no)
)"""


@pytest.fixture(autouse=True)
def _fresh_latch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(access, "SEEN_LIVE", ipc.SeenLiveLatch())


@pytest.fixture(params=[9, 10])
def board(request: pytest.FixtureRequest, tmp_path: Path) -> Path:
    return write_divider_project(tmp_path, major=request.param).board


def part(text: str = PART) -> Node:
    return parse(text).root


def placed(at: str = "10 20") -> Node:
    node = part()
    node.insert_before(next(node.nodes()), build("at", *map(float, at.split())))
    return node


def adder(library: Node, **options: Any) -> Callable[[BoardEdit], Node]:
    wanted = {"lib_id": "Lib:Part", "reference": "Z1", "at": (30.0, 40.0), **options}
    return lambda edit: edit.add(*instantiate(library, edit, **wanted))


# --- Transforms ---------------------------------------------------------------------------------


def test_rotation_turns_angles_and_keeps_local_positions() -> None:
    node = placed()
    place(node, (12, 21), 90)
    facts = read_footprint(node)
    assert (facts["position"], facts["rotation"]) == ((12.0, 21.0), 90)
    assert [(p["number"], p["rotation"]) for p in facts["pads"]] == [
        ("1", 180),
        ("2", 90),
        ("3", 90),
    ]
    # Local (-1.5, 0.5) turned a quarter anticlockwise on the screen.
    assert facts["pads"][0]["position"] == pytest.approx((12.5, 22.5))
    pad = node.find("pad")
    assert pad is not None
    assert pad.find("at").atoms()[2].value == "180"  # type: ignore[union-attr]


def test_texts_stay_readable_when_turned() -> None:
    node = placed()
    place(node, rotation=180)
    reference = read_footprint(node)["fields"]["Reference"]
    assert (reference["rotation"], reference["justify"]) == (0, ["right", "bottom"])
    unlocked = placed()
    field_node(unlocked, "Reference").set_child("unlocked", True)  # type: ignore[union-attr]
    place(unlocked, rotation=180)
    assert read_footprint(unlocked)["fields"]["Reference"]["rotation"] == 180


def test_flip_mirrors_about_the_horizontal_axis() -> None:
    node = placed("10 20 30")
    flip(node, 0)
    facts = read_footprint(node)
    assert (facts["position"], facts["rotation"], facts["layer"]) == ((10.0, 20.0), -30, "B.Cu")
    assert facts["pads"][0]["layers"] == ["B.Cu", "B.Mask", "B.Paste"]
    reference = facts["fields"]["Reference"]
    assert (reference["layer"], reference["mirrored"]) == ("B.SilkS", True)
    chamfer = node.find("pad").find("chamfer")  # type: ignore[union-attr]
    assert chamfer is not None
    assert chamfer.get(0) == "bottom_left"
    flip(node, 0)
    assert differences(read_footprint(placed("10 20 30")), read_footprint(node)) == []


def test_fields_without_a_position_pass_through_turns_and_flips() -> None:
    """KiCad writes some fields, such as ki_fp_filters, with no (at); stickhub has 86 of them."""
    node = placed("10 20 30")
    field = '(property "ki_fp_filters" "R_*" (layer "F.Fab") (hide yes))'
    node.append(parse(field).root)
    place(node, rotation=90)
    flip(node, 0)
    place(node, rotation=-45)
    [kept] = [p for p in node.find_all("property") if p.get(0) == "ki_fp_filters"]
    assert kept.find("at") is None
    assert kept.value_of("layer") == "B.Fab"


def test_inner_layers_swap_from_the_outside_in() -> None:
    assert [flip_layer(f"In{i}.Cu", 4) for i in (1, 2, 3, 4)] == [f"In{i}.Cu" for i in (4, 3, 2, 1)]
    assert [flip_layer(n, 0) for n in ("F.CrtYd", "*.Cu", "Dwgs.User")] == [
        "B.CrtYd",
        "*.Cu",
        "Dwgs.User",
    ]


@pytest.mark.parametrize(
    ("child", "code"),
    [
        ('(private_layers "Cmts.User")', "private_layers"),
        ("(dimension (type aligned))", "footprint_dimension"),
        ('(fp_line (layer "In7.Cu"))', "layer_not_enabled"),
    ],
)
def test_flips_that_cannot_be_exact_are_refused(board: Path, child: str, code: str) -> None:
    node = placed()
    layers = BoardDoc.parse(board.read_bytes(), lambda _: "r").layers
    assert flip_problem(node, layers) is None
    node.append(parse(child).root)
    problem = flip_problem(node, layers)
    assert problem is not None
    assert problem[0] == code


def test_text_boxes_only_turn_by_right_angles() -> None:
    node = placed()
    node.append(parse('(fp_text_box "a" (start 0 0) (end 2 1) (layer "F.Fab"))').root)
    place(node, rotation=90)
    with pytest.raises(OkmError) as caught:
        place(node, rotation=45)
    assert caught.value.reason == "text_box_angle"


# --- Files --------------------------------------------------------------------------------------


async def test_library_footprint_gets_fresh_ids_and_its_place(board: Path) -> None:
    options = {"value": "V", "rotation": 90.0, "side": "B.Cu", "locked": True}
    result = await edit_board(
        context(board.parent), str(board), adder(part(), **options), operation="p"
    )
    node = result.item(result.value)
    facts = facts_of(node)
    assert {k: facts[k] for k in ("footprint", "position", "rotation", "layer", "locked")} == {
        "footprint": "Lib:Part",
        "position": (30.0, 40.0),
        "rotation": -90,
        "layer": "B.Cu",
        "locked": True,
    }
    assert [facts["fields"][n]["value"] for n in ("Reference", "Value")] == ["Z1", "V"]
    assert "version" not in {n.head for n in node.nodes()}
    ids = [n.get(0) or "" for n in node.walk() if n.head == "uuid"]
    assert len(ids) == len(set(ids)) == 9
    assert not any(i.startswith("00000000") for i in ids)


async def test_missing_fields_are_created_on_the_front(board: Path) -> None:
    library = part()
    for name in ("Reference", "Value"):
        library.remove(field_node(library, name))  # type: ignore[arg-type]
    result = await edit_board(context(board.parent), str(board), adder(library), operation="p")
    facts = facts_of(result.item(result.value))
    assert facts["layer"] == "F.Cu"
    assert [facts["fields"][n]["layer"] for n in ("Reference", "Value")] == ["F.SilkS", "F.Fab"]


async def test_kicad_9_boards_refuse_kicad_10_footprints(board: Path) -> None:
    library = part()
    library.append(parse('(units (unit (name "A") (pins "1")))').root)
    before = board.read_bytes()
    if "20241229" in board.read_text()[:80]:
        with pytest.raises(OkmError) as caught:
            await edit_board(context(board.parent), str(board), adder(library), operation="p")
        assert caught.value.kind == ErrorKind.UNSUPPORTED_CAPABILITY
        assert caught.value.fields["required_version"] == "10.0"
        assert board.read_bytes() == before
    else:
        await edit_board(context(board.parent), str(board), adder(library), operation="p")


async def test_duplicates_have_no_schematic_link(board: Path) -> None:
    def plan(edit: BoardEdit) -> Node:
        source = next(f for f in edit.board.footprints() if reference_of(f) == "R1")
        return edit.add(*duplicate(source, edit, reference="R9", at=(50, 50)))

    result = await edit_board(context(board.parent), str(board), plan, operation="duplicate")
    source = next(f for f in result.board.footprints() if reference_of(f) == "R1")
    copy = result.item(result.value)
    assert facts_of(source)["symbol_link"][0]
    assert facts_of(copy)["symbol_link"] == ["", "", ""]
    assert item_id(copy) != item_id(source)
    assert lost_by_api(source, (9, 0, 6)) == "its link to the schematic"
    assert lost_by_api(source, None) == "its link to the schematic"
    assert lost_by_api(source, (10, 0, 6)) is None


async def test_facts_are_written_and_read_back(board: Path) -> None:
    changes: dict[str, Any] = {}

    def plan(edit: BoardEdit) -> Node:
        node = edit.board.footprints()[0]
        facts = read_footprint(node)
        fields = facts["fields"]
        reference = {
            **fields["Reference"],
            "visible": False,
            "size": 2.0,
            "justify": ["left", "top"],
        }
        changes.update(
            locked=True,
            attributes={**facts["attributes"], "dnp": True, "mounting_type": "through_hole"},
            overrides={**facts["overrides"], "clearance": 0.3, "zone_connection": "solid"},
            fields={**fields, "Reference": reference},
        )
        edit.update(node, changes)
        return node

    result = await edit_board(context(board.parent), str(board), plan, operation="edit")
    assert differences(changes, facts_of(result.item(result.value))) == []


def test_flip_needs_the_command() -> None:
    require_flip((10, 0, 6))
    for version in ((10, 0, 5), (9, 0, 6), None):
        with pytest.raises(OkmError) as caught:
            require_flip(version)
        assert caught.value.fields["capability"] == "flip_items"


# --- A KiCad that does not do as it is told -----------------------------------------------------


@pytest.mark.parametrize("failure", ["command", "status", "readback"])
async def test_failed_flip_drops_the_commit(
    fake: FakeKiCad, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failure: str
) -> None:
    text = write_divider_project(tmp_path, major=10).board.read_text()
    serve_board(fake, monkeypatch, text)

    def answer(_: Any) -> Any:
        if failure == "command":
            return ApiStatusCode.AS_BAD_REQUEST
        reply = board_commands_pb2.FlipItemsResponse()
        codes = editor_commands_pb2.ItemStatusCode
        code = codes.ISC_OK if failure == "readback" else codes.ISC_INVALID_DATA
        reply.flipped_items.add().status.code = code
        return reply

    fake.handlers["FlipItems"] = answer
    saved = fake.board.read_bytes()
    with pytest.raises(OkmError) as caught:
        await edit_board(
            context(fake.board.parent),
            str(fake.board),
            lambda e: flip_footprint(e, e.board.footprints()[0]),
            operation="flip_footprint",
        )
    assert fake.log[-1] == "Drop"
    assert "Commit" not in fake.log
    assert "othing was changed" in caught.value.message
    assert fake.board.read_bytes() == saved


# --- KiCad itself -------------------------------------------------------------------------------


def stock(install: SandboxInstall, library: str, name: str) -> Node:
    found = share_of(str(install.cli)) / f"footprints/{library}.pretty/{name}.kicad_mod"
    if found.is_file():
        return parse_file(found).root
    pytest.skip("this KiCad has no footprint libraries")


def by_text(facts: Facts) -> Facts:
    """A footprint's own texts listed by their text: their UUIDs differ from board to board."""
    texts = facts.get("texts", {}).values()
    order = sorted(texts, key=lambda t: (t["value"], t["layer"], round(t["position"][0], 3)))
    return {**facts, "texts": order}


STOCK = [
    ("Package_TO_SOT_SMD", "SOT-23-5"),
    ("Package_TO_SOT_THT", "TO-220-3_Vertical"),
    ("Package_LGA", "Nordic_nRF9160-SIxx_LGA-102-59EP_16.0x10.5mm_P0.5mm"),
    ("RF_Antenna", "Texas_SWRA416_868MHz_915MHz"),
]


async def delete_all(path: Path) -> None:
    await edit_board(
        context(path.parent),
        str(path),
        lambda edit: edit.delete(edit.board.footprints()),
        operation="clean_up",
    )


@pytest.mark.kicad
@pytest.mark.parametrize("side", ["F.Cu", "B.Cu"])
async def test_live_placement_matches_the_file_route(
    live_board: Path, tmp_path: Path, kicad_install: SandboxInstall, side: str
) -> None:
    version = tuple(int(n) for n in kicad_install.version.split("."))
    file = write_divider_project(tmp_path, major=version[0]).board
    carried = 0
    try:
        for i, (library, name) in enumerate(STOCK):
            options = {"lib_id": f"{library}:{name}", "rotation": 45.0 * i, "side": side}
            definition = stock(kicad_install, library, name)
            plan = adder(definition, **options)
            if lost_by_api(definition, version):
                # Some library releases add items the API cannot carry: KiCad must not get them.
                with pytest.raises(OkmError) as refused:
                    await edit_board(
                        context(live_board.parent), str(live_board), plan, operation="p"
                    )
                assert refused.value.reason == "api_unrepresentable_item", name
                continue
            carried += 1
            live = await edit_board(
                context(live_board.parent), str(live_board), plan, operation="p"
            )
            saved = await edit_board(context(tmp_path), str(file), plan, operation="p")
            assert (live.fields()["source"], saved.fields()["source"]) == ("live", "file")
            a, b = facts_of(live.item(live.value)), facts_of(saved.item(saved.value))
            assert differences(by_text(b), by_text(a)) == [], name
    finally:
        await delete_all(live_board)
    if not carried:
        pytest.skip("this library release has no stock footprint here that the API can carry")


@pytest.mark.kicad
async def test_live_transforms_match_the_file_route(
    live_board: Path, tmp_path: Path, kicad_install: SandboxInstall
) -> None:
    """KiCad flips with its own command; the file route has to give the same footprint."""
    version = tuple(int(n) for n in kicad_install.version.split("."))
    file = write_divider_project(tmp_path, major=version[0]).board
    ids: dict[Path, str] = {}

    async def both(plan: Callable[[BoardEdit, Node], object]) -> None:
        found = []
        for path in (live_board, file):

            def change(edit: BoardEdit, path: Path = path) -> None:
                node = edit.board.item(ids[path])
                assert node is not None
                plan(edit, node)

            result = await edit_board(context(path.parent), str(path), change, operation="x")
            node = result.board.item(ids[path])
            assert node is not None
            found.append(by_text(facts_of(node)))
        assert differences(found[1], found[0]) == []

    try:
        for path in (live_board, file):
            made = await edit_board(context(path.parent), str(path), adder(part()), operation="p")
            ids[path] = item_id(made.value) or ""
        for angle in (90.0, 225.0, 10.0):
            await both(
                lambda e, n, a=angle: e.update(n, {"position": (33.3, a / 10), "rotation": a})
            )
            if version >= (10, 0, 6):
                await both(flip_footprint)
    finally:
        await delete_all(live_board)


@pytest.mark.kicad
async def test_slotted_holes_need_kicad_10_while_live(
    live_board: Path, kicad_install: SandboxInstall
) -> None:
    library = part(PART.replace("(drill 0.6)", "(drill oval 0.9 0.6)"))
    place_it = edit_board(
        context(live_board.parent), str(live_board), adder(library), operation="p"
    )
    if kicad_install.version.startswith("9."):
        with pytest.raises(OkmError) as caught:
            await place_it
        assert caught.value.reason == "api_unrepresentable_item"
    else:
        try:
            result = await place_it
            drills = [p["drill"] for p in facts_of(result.item(result.value))["pads"]]
            assert [True, 0.9, 0.6] in drills
        finally:
            await delete_all(live_board)


LINKED = {"position": (44.0, 55.0)}


def move_linked(edit: BoardEdit) -> Node:
    node = next(f for f in edit.board.footprints() if reference_of(f) == "R1")
    edit.update(node, LINKED)
    return node


@pytest.mark.parametrize(
    ("version", "sent"), [("9.0.6", False), (None, False), ("10.0.6", True)], ids=str
)
async def test_lossy_updates_are_refused_before_anything_is_sent(
    fake: FakeKiCad,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    version: str | None,
    sent: bool,
) -> None:
    major = 9 if version == "9.0.6" else 10
    serve_board(fake, monkeypatch, write_divider_project(tmp_path, major=major).board.read_text())
    if version is not None:
        reply = base_commands_pb2.GetVersionResponse()
        numbers = map(int, version.split("."))
        reply.version.major, reply.version.minor, reply.version.patch = numbers
        fake.handlers["GetVersion"] = lambda _: reply
    with pytest.raises(OkmError) as caught:
        await edit_board(context(fake.board.parent), str(fake.board), move_linked, operation="m")
    # The pretend KiCad has no GetItems: being asked for them shows that the check let it through.
    assert ("GetItems" in fake.log) == sent
    assert "BeginCommit" not in fake.log
    if not sent:
        assert caught.value.reason == "api_unrepresentable_item"
        assert "link to the schematic" in caught.value.message


@pytest.mark.kicad
async def test_linked_footprints_keep_their_link_or_stay_as_they_are(
    kicad_install: SandboxInstall, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    major = int(kicad_install.version.split(".")[0])
    sandbox = KiCadSandbox(kicad_install, write_divider_project(tmp_path, major=major).board)
    path = sandbox.board
    try:
        sandbox.start()
        for name, value in sandbox.client_env.items():
            monkeypatch.setenv(name, value)
        assert (await ipc.KiCadIpc(ipc.resolve_endpoint()).ping(30)).responsive
        ctx = context(path.parent)
        read = await read_board(ctx, str(path))
        assert read.source == "live", read.detail
        before = read.board
        wanted = facts_of(next(f for f in before.footprints() if reference_of(f) == "R1"))
        assert wanted["symbol_link"][0]
        if major == 9:
            with pytest.raises(OkmError) as caught:
                await edit_board(ctx, str(path), move_linked, operation="move")
            assert caught.value.reason == "api_unrepresentable_item"
            assert (await read_board(ctx, str(path))).board.revision == before.revision
        else:
            moved = await edit_board(ctx, str(path), move_linked, operation="move")
            found = facts_of(moved.item(moved.value))
            assert found["position"] == LINKED["position"]
            assert found["symbol_link"] == wanted["symbol_link"]
    finally:
        sandbox.stop()


@pytest.mark.parametrize("version", [(9, 0, 6), (10, 0, 6), (10, 0, 8)])
def test_the_api_loses_the_fabrication_property_of_a_pad(version: tuple[int, ...]) -> None:
    plain = part(PART)
    assert lost_by_api(plain, version) is None
    next(plain.find_all("pad")).append(build("property", sym("pad_prop_castellated")))
    assert lost_by_api(plain, version) == "the fabrication property of its pads"


@pytest.mark.parametrize("board", [10], indirect=True)
def test_footprint_filters_are_not_a_field(board: Path) -> None:
    """KiCad keeps a symbol's filters as a property without a layer; the API has its own slot."""
    node = placed()
    attr = node.find("attr")
    assert attr is not None
    node.insert_before(attr, build("property", sym("ki_fp_filters"), "R_* Pin*"))
    assert "ki_fp_filters" not in fields_of(node)
    doc = BoardDoc.parse(board.read_bytes(), lambda _: "r")
    message = build_message(node, read_footprint(node), doc)
    assert message.symbol_footprint_filters == "R_* Pin*"  # pyright: ignore[reportAttributeAccessIssue]
    items = message.definition.items  # pyright: ignore[reportAttributeAccessIssue]
    assert not [p for p in items if p.Is(board_types_pb2.Field.DESCRIPTOR)]
    assert lost_by_api(node, (9, 0, 6)) == "its symbol's footprint filters"
    assert lost_by_api(node, (9, 0, 7)) is None
