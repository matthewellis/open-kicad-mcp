# SPDX-License-Identifier: Apache-2.0
"""What a via can have besides its size, as ``add_via`` and ``modify_vias`` take it."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.board import BoardDoc, Facts
from open_kicad_mcp.kicad.board.routing import copper_layer
from open_kicad_mcp.kicad.board.schemas import PositiveMm
from open_kicad_mcp.toolsets import ToolInput

from .common import bad

ViaType = Literal["through", "blind_buried", "micro"]
Choice = bool | Literal["default"]
Ratio = Annotated[float, Field(gt=0, le=1)]


class LayerPair(ToolInput):
    start: str
    end: str


class Padstack(ToolInput):
    """Copper diameters that differ by layer."""

    mode: Literal["normal", "front_inner_back", "custom"]
    diameters: Annotated[
        dict[str, PositiveMm] | None,
        Field(
            description="mm. front_inner_back: front, inner, back. custom: by copper layer name. "
            "What is left out has the via's diameter."
        ),
    ] = None


class Sides(ToolInput):
    front: Choice = "default"
    back: Choice = "default"


class Protection(ToolInput):
    """IPC-4761 protection; "default" follows the board."""

    tenting: Sides | None = None
    covering: Sides | None = None
    plugging: Sides | None = None
    filling: Choice = "default"
    capping: Choice = "default"


class Backdrill(ToolInput):
    side: Literal["top", "bottom", "both"]
    diameter: Annotated[PositiveMm, Field(description="Larger than the drill.")]
    must_cut_layer: Annotated[
        str | None, Field(description="Last layer to drill away from the top.")
    ] = None
    must_cut_layer_bottom: Annotated[
        str | None, Field(description="Last layer to drill away from the bottom.")
    ] = None


class Machining(ToolInput):
    mode: Literal["counterbore", "countersink"]
    diameter: PositiveMm
    depth: Annotated[PositiveMm | None, Field(description="mm, for a counterbore.")] = None
    angle: Annotated[
        float | None, Field(gt=0, lt=180, description="Degrees, for a countersink.")
    ] = None


class PostMachining(ToolInput):
    front: Machining | None = None
    back: Machining | None = None


class Teardrop(ToolInput):
    enabled: bool
    max_length: PositiveMm | None = None
    length_ratio: Ratio | None = None
    max_width_ratio: Ratio | None = None
    curve_points: Annotated[
        int | None, Field(ge=0, le=10, description="0: straight edges. More: curved edges.")
    ] = None
    prefer_zone_connection: bool | None = None
    allow_two_segments: bool | None = None


class ViaOptions(ToolInput):
    layer_pair: Annotated[
        LayerPair | None, Field(description="Required for blind_buried and micro.")
    ] = None
    padstack: Padstack | None = None
    protection: Annotated[Protection | None, Field(description="KiCad 10.")] = None
    backdrill: Annotated[Backdrill | None, Field(description="KiCad 10.")] = None
    post_machining: Annotated[PostMachining | None, Field(description="KiCad 10.")] = None
    teardrop: Annotated[
        Teardrop | None, Field(description="Only while the board is closed in KiCad.")
    ] = None


Rings = Literal["keep_all", "remove_unconnected", "keep_outer"]


def span(board: BoardDoc, via_type: str, pair: LayerPair | None) -> tuple[str, str]:
    """The first and last layer, from the front."""
    if via_type == "through":
        return "F.Cu", "B.Cu"
    if pair is None:
        raise bad("layer_pair", "layer_pair_required", f"A {via_type} via needs layer_pair.")
    copper = board.layers.copper
    ends = [
        copper.index(copper_layer(board, raw, field="layer_pair")) for raw in (pair.start, pair.end)
    ]
    first, last = sorted(ends)
    if first == last:
        raise bad("layer_pair", "same_layer", "The two layers of a via must differ.")
    if via_type == "micro" and (last - first != 1 or (first != 0 and last != len(copper) - 1)):
        raise bad(
            "layer_pair",
            "microvia_span",
            "A microvia joins an outer copper layer with the layer next to it.",
        )
    return copper[first], copper[last]


def _needs_10(board: BoardDoc, name: str) -> None:
    capability = "fmt_backdrill" if name == "backdrill" else f"fmt_via_{name}"
    if not board.info.supports(capability):
        raise OkmError(
            ErrorKind.UNSUPPORTED_CAPABILITY,
            f"KiCad 9 boards cannot hold a via's {name.replace('_', ' ')}.",
            capability=capability,
            required_version="10",
        )


def option_facts(board: BoardDoc, options: ViaOptions, given: set[str], via: Facts) -> Facts:
    """The facts for the options in ``given``. ``via`` has the size and span it will have."""
    facts: Facts = {}
    for name, convert in (
        ("padstack", _padstack),
        ("protection", _protection),
        ("backdrill", _backdrill),
        ("post_machining", _machining),
        ("teardrop", _teardrop),
    ):
        if name not in given:
            continue
        value = getattr(options, name)
        if value is not None and name in ("protection", "backdrill", "post_machining"):
            _needs_10(board, name)
        facts[name] = None if value is None else convert(board, value, via)
    return facts


def _padstack(board: BoardDoc, stack: Padstack, via: Facts) -> Facts | None:
    sizes = dict(stack.diameters or {})
    if stack.mode == "normal":
        if sizes:
            raise bad("padstack", "diameters_not_used", "A normal padstack has one diameter.")
        return None
    if stack.mode == "front_inner_back":
        names = ["front", "inner", "back"]
    else:
        names = list(board.layers.copper)
        sizes = {copper_layer(board, raw, field="padstack"): d for raw, d in sizes.items()}
    if unknown := sorted(sizes.keys() - set(names)):
        raise bad("padstack", "unknown_side", f"{unknown[0]} is not one of {', '.join(names)}.")
    for layer, size in sizes.items():
        if size <= via["drill"]:
            raise bad(
                "padstack", "drill_too_large", f"The {layer} diameter is not above the drill."
            )
    first = sizes.get(names[0])
    if first is not None and first != via["diameter"]:
        via["diameter"] = first  # the file keeps the front diameter as the via's own
    return {
        "mode": stack.mode,
        "diameters": {name: sizes.get(name, via["diameter"]) for name in names},
    }


def _protection(board: BoardDoc, protection: Protection, via: Facts) -> Facts | None:
    blank = Sides().model_dump()
    facts = {
        name: value.model_dump() if (value := getattr(protection, name)) else blank
        for name in ("tenting", "covering", "plugging")
    }
    facts |= {"filling": protection.filling, "capping": protection.capping}
    unset = all(v in ("default", blank) for v in facts.values())
    return None if unset else facts


def _backdrill(board: BoardDoc, cut: Backdrill, via: Facts) -> Facts:
    if cut.diameter <= via["drill"]:
        raise bad("backdrill", "backdrill_too_small", "A backdrill must be wider than the drill.")
    copper = board.layers.copper
    first, last = copper.index(via["start_layer"]), copper.index(via["end_layer"])
    reach: dict[str, int] = {}
    for side, field, outer, at_side in (
        ("top", "must_cut_layer", first, first == 0),
        ("bottom", "must_cut_layer_bottom", last, last == len(copper) - 1),
    ):
        raw = getattr(cut, field)
        if cut.side not in (side, "both"):
            if raw is not None:
                raise bad(f"backdrill.{field}", "side_not_drilled", f"The {side} is not drilled.")
            continue
        if raw is None:
            raise bad(f"backdrill.{field}", "must_cut_layer_required", f"Give {field}.")
        layer = copper.index(copper_layer(board, raw, field=f"backdrill.{field}"))
        far = last if outer == first else first
        if not at_side or not first <= layer <= last or layer == far:
            raise bad(
                f"backdrill.{field}",
                "layer_outside_span",
                f"A drill from the {side} cannot stop at {raw} in this via.",
            )
        reach[side] = layer
    if len(reach) == 2 and reach["top"] >= reach["bottom"]:
        raise bad("backdrill", "drills_meet", "The two backdrills leave no copper between them.")
    return {
        "side": cut.side,
        "diameter": cut.diameter,
        "must_cut_layer": copper[reach["top"]] if "top" in reach else None,
        "must_cut_layer_bottom": copper[reach["bottom"]] if "bottom" in reach else None,
    }


def _machining(board: BoardDoc, work: PostMachining, via: Facts) -> Facts | None:
    general = board.root.find("general")
    thickness = float((general.value_of("thickness") if general else None) or 1.6)
    facts: dict[str, Any] = {}
    for side in ("front", "back"):
        cut: Machining | None = getattr(work, side)
        if cut is None:
            continue
        field = f"post_machining.{side}"
        needed, other = ("depth", "angle") if cut.mode == "counterbore" else ("angle", "depth")
        value = getattr(cut, needed)
        if value is None or getattr(cut, other) is not None:
            raise bad(field, f"{needed}_required", f"A {cut.mode} has a {needed} and no {other}.")
        if cut.diameter <= via["drill"]:
            raise bad(field, "diameter_too_small", f"A {cut.mode} must be wider than the drill.")
        if needed == "depth" and value >= thickness:
            raise bad(field, "too_deep", f"The board is only {thickness:g} mm thick.")
        facts[side] = {"mode": cut.mode, "diameter": cut.diameter, needed: value}
    return facts or None


def _teardrop(board: BoardDoc, drop: Teardrop, via: Facts) -> Facts:
    facts = drop.model_dump(exclude_none=True)
    if "curve_points" in facts:
        facts["curved_edges"] = facts.pop("curve_points") > 0
    return facts
