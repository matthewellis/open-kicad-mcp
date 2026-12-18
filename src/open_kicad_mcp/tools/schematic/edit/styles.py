# SPDX-License-Identifier: Apache-2.0
"""Colours, lines and points as the tools for drawn items take and report them."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.schematic.drawing import Colour, colour_of
from open_kicad_mcp.kicad.sexpr import Node
from open_kicad_mcp.toolsets import Record, ToolInput

from ..arguments import Millimetres

Channel = Annotated[int, Field(ge=0, le=255)]
LineStyle = Literal["solid", "dash", "dot", "dash_dot", "dash_dot_dot"]


class ColourIn(ToolInput):
    r: Channel
    g: Channel
    b: Channel
    a: Annotated[float, Field(ge=0, le=1, description="Opacity.")] = 1

    def channels(self) -> Colour:
        return (self.r, self.g, self.b, self.a)


class ColourOut(Record):
    r: int
    g: int
    b: int
    a: float

    @classmethod
    def of(cls, holder: Node | None) -> ColourOut | None:
        """None is the colour of the theme."""
        found = colour_of(holder)
        return None if found is None else cls(r=found[0], g=found[1], b=found[2], a=found[3])


class PointIn(ToolInput):
    x: Millimetres
    y: Millimetres

    def pair(self) -> tuple[float, float]:
        return self.x, self.y


class LineIn(ToolInput):
    width: Annotated[
        float | None, Field(ge=0, le=100, description="In mm; 0 is KiCad's default.")
    ] = None
    style: LineStyle | None = None
    color: Annotated[ColourIn | None, Field(description="null is the theme's colour.")] = None


class LineOut(Record):
    width: float
    style: str
    color: ColourOut | None

    @classmethod
    def of(cls, node: Node) -> LineOut:
        stroke = node.find("stroke")
        width = stroke.find("width") if stroke is not None else None
        return cls(
            width=(width.get_float(0) if width is not None else None) or 0,
            style=(stroke.value_of("type") if stroke is not None else None) or "default",
            color=ColourOut.of(stroke),
        )


def given(model: ToolInput, *names: str) -> dict[str, object]:
    """The arguments that the caller gave, also when null. Colours become their channels."""
    found: dict[str, object] = {}
    for name in names:
        if name in model.model_fields_set:
            value = getattr(model, name)
            found[name] = list(value.channels()) if isinstance(value, ColourIn) else value
    return found


def invalid(name: str, message: str, reason: str) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=name, reason=reason)


def check_target(model: ToolInput, uuid: str | None, delete: bool) -> None:
    """``delete`` goes with the UUID and nothing else; a change must change something."""
    rest = model.model_fields_set - {"schematic", "uuid", "delete", "expected_revision", "kind"}
    if delete:
        if uuid is None:
            raise invalid("uuid", "Give the uuid of the item to delete.", "missing_argument")
        if rest or "kind" in model.model_fields_set:
            raise invalid("delete", "delete goes with uuid alone.", "conflicting_arguments")
    elif uuid is not None and not rest:
        raise invalid("uuid", "Nothing was asked to change.", "no_change")


def require(model: ToolInput, what: str, *names: str) -> None:
    missing = [n for n in names if getattr(model, n) is None]
    if missing:
        raise invalid(missing[0], f"A new {what} needs {', '.join(names)}.", "missing_argument")


def refuse_fields(model: ToolInput, what: str, names: set[str]) -> None:
    if extra := sorted(model.model_fields_set & names):
        raise invalid(extra[0], f"{', '.join(extra)}: not for a {what}.", "not_applicable")
