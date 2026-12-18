# SPDX-License-Identifier: Apache-2.0
"""The sch_hierarchy tools against kicad-cli 9 and 10."""

from __future__ import annotations

import csv
import io
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.cli import CliRunner, Output, run_erc
from open_kicad_mcp.kicad.netlist import Netlist, export_netlist
from tests.helpers import Tools
from tests.kicad.schematic.oracle import kicad_nets
from tests.kicad.schematic.test_sheet_uses import amplifier, uses_of

from .builder import Design, write_library
from .conftest import KiCadTools
from .test_hierarchy import linked_amplifiers, mismatched, with_variants

pytestmark = pytest.mark.kicad

Json = dict[str, Any]


def runner(tools: Tools) -> CliRunner:
    return CliRunner(str(tools.server.settings.kicad_cli), timeout_s=90)


async def netlist(tools: Tools, root: Path) -> Netlist:
    return await export_netlist(runner(tools), root)


async def rules(tools: Tools, root: Path) -> set[str]:
    report, _ = await run_erc(runner(tools), root)
    return {v.rule for v in report.violations}


async def bom(tools: Tools, root: Path, *flags: str) -> dict[str, str]:
    """Reference and DNP column of every part that the BOM lists."""
    out = Output("bom.csv")
    args = ["sch", "export", "bom", "--fields", "Reference,${DNP}", "--labels", "Ref,DNP"]
    result = await runner(tools).run([*args, "--group-by", "", *flags, "-o", out, root])
    rows = csv.DictReader(io.StringIO(result.contents[out.name].decode()))
    return {row["Ref"]: row["DNP"] for row in rows}


def placed(listed: Netlist) -> dict[str, str]:
    return {part.reference: part.sheet_path for part in listed.components}


async def test_new_files_load(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    """SC-SCH-540 and SC-SCH-541: what we create is in a format that this KiCad reads."""
    root = Design(tmp_path / "p", major=kicad_tools.major).write()
    args = {"schematic": str(root)}
    for name in ("a", "b"):
        await kicad_tools.ok("add_hierarchical_sheet", **args, sheet_file=f"{name}.kicad_sch")
    for paper in ("A3", "B", "User"):
        size = {"width_mm": 200, "height_mm": 100} if paper == "User" else {"portrait": True}
        await kicad_tools.ok("set_schematic_page", **args, paper=paper, **size)
        await rules(kicad_tools, root)
    new = tmp_path / "p" / "c.kicad_sch"
    await kicad_tools.ok("create_schematic", path=str(new), title="T")
    await rules(kicad_tools, new)


FRAME = (
    "(kicad_wks (version 20231118) (generator pl_editor)"
    " (setup (textsize 1.5 1.5) (linewidth 0.15) (textlinewidth 0.15)"
    " (left_margin 10) (right_margin 10) (top_margin 10) (bottom_margin 10))"
    ' (rect (name "") (start 100 100) (end 33 33)))'
)


async def plots(tools: Tools, root: Path) -> list[int]:
    """The size of the plot of every sheet. KiCad's own drawing sheet makes it much larger."""
    svg = Output("out", kind="directory")
    result = await runner(tools).run(["sch", "export", "svg", "-o", svg, root])
    return sorted(len(data) for name, data in result.contents.items() if "svg" in name)


@pytest.mark.parametrize("embed", [False, True])
async def test_drawing_sheet_is_used(kicad_tools: KiCadTools, tmp_path: Path, embed: bool) -> None:
    """SC-INV-SCH-045: our drawing sheet replaces KiCad's on the root and on the child."""
    design = Design(tmp_path / "p", major=kicad_tools.major)
    design.root.box("C", design.sheet("c.kicad_sch"), (50.8, 50.8))
    root = design.write()
    frame = root.parent / "frame.kicad_wks"
    frame.write_text(FRAME)
    before = await plots(kicad_tools, root)
    args = {"schematic": str(root), "drawing_sheet": frame.name, "embed_drawing_sheet": embed}
    await kicad_tools.ok("set_schematic_page", **args)
    if embed:
        frame.unlink()
    after = await plots(kicad_tools, root)
    assert len(before) == len(after) == 2
    assert all(new < old / 2 for new, old in zip(after, before, strict=True)), (before, after)
    if not embed:
        frame.unlink()
        assert await plots(kicad_tools, root) != after


async def test_linked_and_copied_sheets(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    """SC-SCH-542, 544 and 545."""
    root = linked_amplifiers(tmp_path / "p", kicad_tools.major)
    write_library(root.parent, ["R"], major=kicad_tools.major)
    args = {"schematic": str(root)}
    child = {**args, "sheet_file": "amp.kicad_sch"}
    await kicad_tools.ok("add_hierarchical_sheet", **child, sheet_name="Amp")
    await kicad_tools.ok("add_hierarchical_sheet", **child, sheet_name="Amp2", y=127)
    assert placed(await netlist(kicad_tools, root)) == {"R1": "/Amp/", "R2": "/Amp2/"}
    for name in ("Amp", "Amp2"):
        await kicad_tools.ok("import_sheet_pins", **args, sheet_name=name)
    found = await rules(kicad_tools, root)
    assert not found & {"hier_label_mismatch", "unannotated", "duplicate_reference"}

    copy = {"source_sheet_name": "Amp", "new_sheet_name": "AmpB", "new_file": "amp2.kicad_sch"}
    await kicad_tools.ok("duplicate_hierarchical_sheet", **args, **copy, x=152.4, y=25.4)
    await kicad_tools.ok("delete_hierarchical_sheet", **args, sheet_name="Amp2")
    listed = await netlist(kicad_tools, root)
    assert placed(listed) == {"R1": "/Amp/", "R3": "/AmpB/"}
    assert len(kicad_nets(listed)) == 4
    found = await rules(kicad_tools, root)
    assert not found & {"hier_label_mismatch", "unannotated", "duplicate_reference"}
    await kicad_tools.ok("renumber_sheet_pages", **args)
    assert placed(await netlist(kicad_tools, root)) == {"R1": "/Amp/", "R3": "/AmpB/"}


async def test_moving_a_sheet_back_keeps_the_nets(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    """SC-SCH-543: pins keep their nets when the box returns, and lose only their own when not."""
    root = amplifier(tmp_path / "p", kicad_tools.major).write()
    write_library(root.parent, ["R", "OPAMP2", "GND"], major=kicad_tools.major)
    before = kicad_nets(await netlist(kicad_tools, root))
    args = {"schematic": str(root), "sheet_name": "A"}
    await kicad_tools.ok("move_hierarchical_sheet", **args, x=101.6, y=40.64)
    apart = kicad_nets(await netlist(kicad_tools, root))
    assert frozenset({("R1", "1")}) in apart
    assert apart != before
    await kicad_tools.ok("move_hierarchical_sheet", **args, x=50.8, y=40.64)
    await kicad_tools.ok(
        "edit_hierarchical_sheet", **args, properties={"Cell": "A1"}, page_number="A-1"
    )
    assert kicad_nets(await netlist(kicad_tools, root)) == before


async def test_pins_join_what_the_labels_join(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    """SC-SCH-548 and 549: a pin that we add connects the wire outside to the child."""
    root = linked_amplifiers(tmp_path / "p", kicad_tools.major)
    write_library(root.parent, ["R"], major=kicad_tools.major)
    other = Design(tmp_path / "x", name="p", major=kicad_tools.major)
    other.root.symbol("R", "R9", (152.4, 57.15))
    other.root.wire((132.08, 53.34), (152.4, 53.34))
    (tmp_path / "x").mkdir()
    root.write_bytes(other.write().read_bytes())
    args = {"schematic": str(root), "sheet_name": "Amp"}
    await kicad_tools.ok("add_hierarchical_sheet", **args, sheet_file="amp.kicad_sch")
    point = {"x": 132.08, "y": 53.34}
    await kicad_tools.ok("add_sheet_pin", **args, pin_name="IN", pin_type="input", **point)
    nets = kicad_nets(await netlist(kicad_tools, root))
    assert frozenset({("R9", "1"), ("R1", "1")}) in nets
    await kicad_tools.ok("edit_sheet_pin", **args, pin_name="IN", new_name="OUT")
    nets = kicad_nets(await netlist(kicad_tools, root))
    assert frozenset({("R9", "1"), ("R1", "2")}) in nets
    await kicad_tools.ok("delete_sheet_pin", **args, pin_name="OUT")
    nets = kicad_nets(await netlist(kicad_tools, root))
    assert frozenset({("R9", "1")}) in nets


async def test_scn_sc_sch_058_sheet_pin_for_a_new_label(
    kicad_tools: KiCadTools, tmp_path: Path
) -> None:
    """Part B: KiCad reports the new hierarchical label until the box has a pin for it."""
    design = Design(tmp_path / "p", major=kicad_tools.major)
    child = design.sheet("c.kicad_sch")
    child.wire((50.8, 50.8), (60.96, 50.8))
    design.root.box("C", child, (101.6, 50.8))
    root = design.write()
    label = {"net": "SD_CLK", "label_type": "hierarchical_label", "shape": "input"}
    await kicad_tools.ok(
        "add_schematic_net_label",
        schematic=str(child.path),
        x=60.96,
        y=50.8,
        **label,
    )
    assert "hier_label_mismatch" in await rules(kicad_tools, root)
    pin = {"pin_name": "SD_CLK", "pin_type": "input", "x": 101.6, "y": 55.88}
    await kicad_tools.ok("add_sheet_pin", schematic=str(root), sheet_name="C", **pin)
    assert "hier_label_mismatch" not in await rules(kicad_tools, root)


async def test_kicad_agrees_on_unmatched_pins(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    """SC-SCH-550."""
    root = mismatched(tmp_path / "p", kicad_tools.major)
    report, _ = await run_erc(runner(kicad_tools), root)
    texts = " ".join(v.description for v in report.violations if v.rule == "hier_label_mismatch")
    body = await kicad_tools.ok("validate_sheet_pins", schematic=str(root))
    issue = body["issues"][0]
    for name in issue["labels_without_pins"] + issue["pins_without_labels"]:
        assert name in texts
    assert "CLK" not in texts


async def test_scn_sc_inv_sch_043_sheet_attributes_and_page_numbers(
    kicad_tools: KiCadTools, tmp_path: Path
) -> None:
    root = amplifier(tmp_path / "p", kicad_tools.major).write()
    write_library(root.parent, ["R", "OPAMP2", "GND"], major=kicad_tools.major)
    before = await bom(kicad_tools, root)
    second = uses_of(root, "amp.kicad_sch")[1]
    body = await kicad_tools.ok(
        "edit_hierarchical_sheet",
        schematic=str(root),
        sheet_name="B",
        attributes={"in_bom": False},
        page_number="7",
        sheet_instance_path=second,
    )
    assert body["attributes"]["in_bom"] is False
    assert body["sheet"]["page"] == "7"
    after = await bom(kicad_tools, root)
    assert set(before) - set(after) == {"R4", "U2", "R5", "R9"}
    tree = await kicad_tools.ok("get_sheet_hierarchy", schematic=str(root))
    assert [c["page"] for c in tree["root"]["children"]] == ["2", "7"]


async def test_variants_in_kicad(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    """SC-SCH-552 and SC-INV-SCH-044. Variant data does not change the base design."""
    root = amplifier(tmp_path / "p", kicad_tools.major).write()
    write_library(root.parent, ["R", "OPAMP2", "GND"], major=kicad_tools.major)
    if kicad_tools.major < 10:
        error = await kicad_tools.fail("create_variant", project=str(root.parent), name="LITE")
        assert error["kind"] == "unsupported_capability"
        return
    await kicad_tools.ok("create_variant", project=str(root.parent), name="LITE")
    args = {"project": str(root.parent), "variant": "LITE"}
    own = {**args, "schematic": str(root), "reference": "R1"}
    base = await bom(kicad_tools, root, "--exclude-dnp")

    async def same(*, without: set[str]) -> None:
        """KiCad's BOM of the variant, and what list_variants says, leave out these parts."""
        shown = await bom(kicad_tools, root, "--variant", "LITE", "--exclude-dnp")
        assert set(base) - set(shown) == without
        body = await kicad_tools.ok("list_variants", project=str(root.parent), variant="LITE")
        ours = {p["reference"] for p in body["components"] if p["dnp"] or not p["in_bom"]}
        assert ours == without
        assert await bom(kicad_tools, root, "--exclude-dnp") == base

    await kicad_tools.ok("set_component_variant", **own, dnp=True)
    await same(without={"R1"})
    await kicad_tools.ok("set_component_variant", **own, dnp=False, in_bom=False)
    await same(without={"R1"})
    await kicad_tools.ok("set_component_variant", **own, reset=True)
    box = {**args, "schematic": str(root), "sheet_name": "B"}
    await kicad_tools.ok("set_component_variant", **box, dnp=True)
    await same(without={"R4", "U2", "R5", "R9"})
    await kicad_tools.ok("set_component_variant", **box, dnp=False, in_bom=False)
    await same(without={"R4", "U2", "R5", "R9"})


async def test_variant_fields_in_kicad(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    if kicad_tools.major < 10:
        pytest.skip("variants came with KiCad 10")
    design = Design(tmp_path / "p")
    design.root.symbol("R", "R1", (50.8, 50.8), value="10k")
    root = design.write()
    with_variants(root, "Lite")
    await kicad_tools.ok(
        "set_component_variant",
        project=str(root.parent),
        schematic=str(root),
        reference="R1",
        variant="Lite",
        fields={"Value": "4k7"},
    )
    out = Output("bom.csv")
    args = ["sch", "export", "bom", "--fields", "Reference,Value", "--variant", "Lite"]
    result = await runner(kicad_tools).run([*args, "-o", out, root])
    assert "4k7" in result.contents[out.name].decode()
    # KiCad saves the same clause.
    await runner(kicad_tools).run(["sch", "upgrade", "--force", root])
    body = await kicad_tools.ok("list_variants", project=str(root.parent), variant="Lite")
    assert body["components"][0]["value"] == "4k7"


#: Flags that KiCad can print in a BOM, with the value that makes it print something.
_PRINTED = {
    "dnp": ("${DNP}", True),
    "in_bom": ("${EXCLUDE_FROM_BOM}", False),
    "on_board": ("${EXCLUDE_FROM_BOARD}", False),
    "exclude_from_sim": ("${EXCLUDE_FROM_SIM}", True),
}


@pytest.mark.parametrize("flag", list(_PRINTED))
async def test_variant_flags_in_kicad(kicad_tools: KiCadTools, tmp_path: Path, flag: str) -> None:
    """Set on a part, on a sheet in the base design, and on a sheet in the variant."""
    if kicad_tools.major < 10:
        pytest.skip("variants came with KiCad 10")
    root = amplifier(tmp_path / "p").write()
    with_variants(root, "L")
    field, value = _PRINTED[flag]
    args = {"project": str(root.parent), "schematic": str(root), "variant": "L"}

    async def agreed() -> set[str]:
        out = Output("bom.csv")
        command = ["sch", "export", "bom", "--fields", f"Reference,{field}", "--labels", "Ref,Flag"]
        command += ["--group-by", "", "--include-excluded-from-bom", "--variant", "L"]
        result = await runner(kicad_tools).run([*command, "-o", out, root])
        rows = list(csv.DictReader(io.StringIO(result.contents[out.name].decode())))
        body = await kicad_tools.ok("list_variants", project=str(root.parent), variant="L")
        ours = {p["reference"] for p in body["components"] if p[flag] == value}
        listed = {row["Ref"] for row in rows}
        if flag == "in_bom":  # the BOM leaves these parts out whatever it is asked
            assert {p["reference"] for p in body["components"]} - listed == ours
        else:
            assert {row["Ref"] for row in rows if row["Flag"]} == ours
        return ours

    second = {"R4", "U2", "R5", "R9"}
    await kicad_tools.ok("set_component_variant", **args, reference="R1", **{flag: value})
    assert await agreed() == {"R1"}
    await kicad_tools.ok("set_component_variant", **args, sheet_name="B", **{flag: value})
    assert await agreed() == {"R1"} | (second if flag != "on_board" else set())
    await kicad_tools.ok("set_component_variant", **args, sheet_name="B", reset=True)
    box = {"schematic": str(root), "sheet_name": "B"}
    await kicad_tools.ok("edit_hierarchical_sheet", **box, attributes={flag: value})
    assert await agreed() == {"R1"} | second
    await kicad_tools.ok("set_component_variant", **args, sheet_name="B", **{flag: not value})
    assert await agreed() == {"R1"} | (second if flag == "on_board" else set())
