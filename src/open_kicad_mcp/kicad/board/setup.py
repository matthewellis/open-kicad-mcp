# SPDX-License-Identifier: Apache-2.0
"""The sections of Board Setup and the one file that holds each (A-INV-PCB-04).

Checked with KiCad 9.0.6 and 10.0.6: ``solder_mask_to_copper_clearance`` is the exception. It
belongs to ``mask_paste`` but is in the project file, so it is set in a call of its own.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Annotated, Any, Literal

from google.protobuf.empty_pb2 import Empty
from kipy.board import Board
from kipy.proto.common.commands import editor_commands_pb2
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ...errors import ErrorKind, OkmError
from ..json_file import MISSING, Json, get_at, set_at
from ..sexpr import Node, build, sym
from .geometry import snap
from .items import is_yes
from .layers import LAYER_IDS
from .model import BoardDoc

Place = Literal["board_setup", "board_header", "project_file"]
Values = dict[str, Any]


# The values of each section -----------------------------------------------------------------------


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


Length = Annotated[float, Field(ge=0, allow_inf_nan=False)]
Signed = Annotated[float, Field(allow_inf_nan=False)]
Positive = Annotated[float, Field(gt=0, allow_inf_nan=False)]
Ratio = Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)]


class MaskPaste(_Model):
    solder_mask_expansion: Signed | None = None
    solder_mask_min_web: Length | None = None
    solder_mask_to_copper_clearance: Annotated[
        Length | None, Field(description="In the project file: set it in a call of its own.")
    ] = None
    allow_mask_bridges_in_footprints: bool | None = None
    paste_clearance: Signed | None = None
    paste_ratio: Annotated[float | None, Field(ge=-1, le=1, allow_inf_nan=False)] = None


class ViaTenting(_Model):
    front: bool | None = None
    back: bool | None = None


class Offset(_Model):
    x: Signed
    y: Signed


class TextClass(_Model):
    line_width: Positive | None = None
    text_size_x: Positive | None = None
    text_size_y: Positive | None = None
    text_thickness: Positive | None = None
    italic: bool | None = None
    keep_upright: bool | None = None


class LineClass(_Model):
    line_width: Positive | None = None


class TextDefaults(_Model):
    silkscreen: TextClass | None = None
    copper: TextClass | None = None
    edge_cuts: LineClass | None = None
    courtyard: LineClass | None = None
    fab: TextClass | None = None
    other: TextClass | None = None


class DimensionDefaults(_Model):
    units: Literal["inches", "mils", "mm", "automatic"] | None = None
    units_format: Literal["no_suffix", "bare_suffix", "wrap_suffix"] | None = None
    precision: Annotated[int | None, Field(ge=0, le=5)] = None
    suppress_trailing_zeros: bool | None = None
    text_position: Literal["outside", "inline"] | None = None
    keep_text_aligned: bool | None = None
    arrow_length: Positive | None = None
    extension_offset: Length | None = None


class Finish(_Model):
    copper_finish: Annotated[str | None, Field(min_length=1)] = None
    plated_board_edge: bool | None = None
    edge_connector: Literal["none", "yes", "bevelled"] | None = None
    castellated_pads: bool | None = None
    impedance_controlled: Annotated[
        bool | None, Field(description="KiCad keeps one flag for this and dielectric_constraints.")
    ] = None
    dielectric_constraints: bool | None = None


class ArcApproximation(_Model):
    max_error: Positive | None = None
    allow_fillets_outside_zones: bool | None = None
    min_thermal_spokes: Annotated[int | None, Field(ge=1)] = None
    stackup_height_in_lengths: bool | None = None


class Teardrop(_Model):
    enabled: bool | None = None
    best_length_ratio: Ratio | None = None
    max_length: Length | None = None
    best_width_ratio: Ratio | None = None
    max_width: Length | None = None
    curve_points: Annotated[int | None, Field(ge=0, le=50, description="0: straight.")] = None
    prefer_zone_connection: Annotated[
        bool | None, Field(description="The opposite of on_pads_in_zones.")
    ] = None
    allow_two_segments: bool | None = None
    on_pads_in_zones: bool | None = None


class TeardropDefaults(_Model):
    round_shapes: Teardrop | None = None
    rect_shapes: Teardrop | None = None
    track_to_track: Teardrop | None = None


PAPERS = (
    *(f"A{n}" for n in range(6)),
    *"ABCDE",
    "USLetter",
    "USLegal",
    "USLedger",
    "User",
)


class Page(_Model):
    paper: Annotated[str | None, Field(json_schema_extra={"enum": list(PAPERS)})] = None
    portrait: bool | None = None
    width: Annotated[Positive | None, Field(description="Only for User.")] = None
    height: Annotated[Positive | None, Field(description="Only for User.")] = None


class TitleBlock(_Model):
    title: str | None = None
    date: str | None = None
    revision: str | None = None
    company: str | None = None
    comments: Annotated[
        list[str] | None, Field(min_length=1, max_length=9, description="Replaces all comments.")
    ] = None


class PlotSettings(_Model):
    layers: list[str] | None = None
    output_directory: str | None = None
    plot_frame_ref: bool | None = None
    sketch_pads_on_fab: bool | None = None
    subtract_mask_from_silk: bool | None = None
    use_gerber_x2: bool | None = None
    use_gerber_attributes: Annotated[bool | None, Field(description="As use_gerber_x2.")] = None
    use_gerber_netlist_attributes: bool | None = None
    include_gerber_netlist_info: Annotated[
        bool | None, Field(description="As use_gerber_netlist_attributes.")
    ] = None
    disable_aperture_macros: bool | None = None
    use_aux_origin: bool | None = None
    gerber_precision: Literal[5, 6] | None = None
    dxf_units: Literal["inches", "mm"] | None = None
    svg_precision: Annotated[int | None, Field(ge=3, le=6)] = None
    mirror: bool | None = None
    negative: bool | None = None


SECTIONS: dict[str, tuple[Place, Any]] = {
    "mask_paste": ("board_setup", MaskPaste),
    "via_tenting": ("board_setup", ViaTenting),
    "zone_hatch_offsets": ("board_setup", dict[str, Offset]),
    "text_defaults": ("project_file", TextDefaults),
    "dimension_defaults": ("project_file", DimensionDefaults),
    "finish": ("board_setup", Finish),
    "arc_approximation": ("project_file", ArcApproximation),
    "teardrop_defaults": ("project_file", TeardropDefaults),
    "page": ("board_header", Page),
    "title_block": ("board_header", TitleBlock),
    "plot_settings": ("board_setup", PlotSettings),
}


def check_values(section: str, values: Values) -> Values:
    """The given values without those left out, or ``invalid_argument``."""
    if section == "zone_hatch_offsets":
        checked: Any = {name: _validated(Offset, v, name) for name, v in values.items()}
    else:
        checked = _validated(SECTIONS[section][1], values)
    if section == "title_block" and "comments" in checked:
        while checked["comments"] and not checked["comments"][-1]:
            checked["comments"].pop()
    if not checked:
        raise _bad("values", "no_value", "Give at least one value.")
    return checked


def _validated(model: type[BaseModel], values: Any, *where: str) -> Values:
    try:
        return model.model_validate(values).model_dump(exclude_none=True)
    except ValidationError as exc:
        first = exc.errors(include_url=False)[0]
        field = ".".join(("values", *where, *map(str, first["loc"])))
        raise _bad(field, "schema", f"{field}: {first['msg']}") from exc


def _bad(field: str, reason: str, message: str) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=field, reason=reason)


def _agree(values: Values, a: str, b: str, *, opposite: bool = False) -> bool | None:
    """One flag that two names stand for."""
    found = {
        value != (opposite and name == b)
        for name in (a, b)
        if (value := values.get(name)) is not None
    }
    if len(found) > 1:
        raise _bad(f"values.{b}", "contradiction", f"KiCad keeps one flag for {a} and {b}.")
    return found.pop() if found else None


# The board file -----------------------------------------------------------------------------------

# The order in which KiCad writes the parts of the setup block.
_ORDER = (
    "stackup",
    "pad_to_mask_clearance",
    "solder_mask_min_width",
    "pad_to_paste_clearance",
    "pad_to_paste_clearance_ratio",
    "allow_soldermask_bridges_in_footprints",
    "tenting",
    "covering",
    "plugging",
    "capping",
    "filling",
    "zone_defaults",
    "aux_axis_origin",
    "grid_origin",
    "pcbplotparams",
)
#: Section key -> token and the value of a board that does not have it.
_MASK: dict[str, tuple[str, Any]] = {
    "solder_mask_expansion": ("pad_to_mask_clearance", 0.0),
    "solder_mask_min_web": ("solder_mask_min_width", 0.0),
    "allow_mask_bridges_in_footprints": ("allow_soldermask_bridges_in_footprints", False),
    "paste_clearance": ("pad_to_paste_clearance", 0.0),
    "paste_ratio": ("pad_to_paste_clearance_ratio", 0.0),
}
_PLOT: dict[str, tuple[str, Any]] = {
    "output_directory": ("outputdirectory", ""),
    "plot_frame_ref": ("plotframeref", False),
    "sketch_pads_on_fab": ("sketchpadsonfab", False),
    "subtract_mask_from_silk": ("subtractmaskfromsilk", False),
    "use_gerber_x2": ("usegerberattributes", True),
    "use_gerber_attributes": ("usegerberattributes", True),
    "use_gerber_netlist_attributes": ("usegerberadvancedattributes", True),
    "include_gerber_netlist_info": ("usegerberadvancedattributes", True),
    "disable_aperture_macros": ("disableapertmacros", False),
    "use_aux_origin": ("useauxorigin", False),
    "gerber_precision": ("gerberprecision", 6),
    "svg_precision": ("svgprecision", 4),
    "mirror": ("mirror", False),
    "negative": ("psnegative", False),
}
_TITLE = {"title": "title", "date": "date", "revision": "rev", "company": "company"}


def _read(node: Node | None, token: str, default: Any) -> Any:
    if isinstance(default, bool):
        return is_yes(node, token, default)
    raw = node.value_of(token) if node is not None else None
    return default if raw is None else type(default)(raw)


def _swap(parent: Node, old: Node, new: Node) -> None:
    """Replace a child, unless it says the same: an unchanged file is not written."""

    def words(node: Node) -> list[str]:
        return [word for n in node.walk() for word in (n.head, *(a.value for a in n.atoms()))]

    if words(old) != words(new):
        parent.replace(old, new)


def _put(parent: Node, new: Node, order: tuple[str, ...]) -> None:
    """Replace or add a child, where KiCad would write it."""
    if (old := parent.find(new.head)) is not None:
        _swap(parent, old, new)
        return
    later = order[order.index(new.head) + 1 :]
    anchor = next((n for n in parent.nodes() if n.head in later), None)
    if anchor is None:
        parent.append(new)
    else:
        parent.insert_before(anchor, new)


def _setup_block(root: Node) -> Node:
    found = root.find("setup")
    if found is not None:
        return found
    table = root.find("layers")
    assert table is not None
    return root.insert_after(table, build("setup"))


def unknown_tokens(board: BoardDoc) -> list[str]:
    """Setup tokens that no section covers."""
    setup = board.root.find("setup")
    return [n.head for n in setup.nodes() if n.head not in _ORDER] if setup is not None else []


def read_board_section(board: BoardDoc, section: str) -> Values:
    return _READERS[section](board)


def write_board_section(board: BoardDoc, section: str, values: Values) -> None:
    _WRITERS[section](board, values)


def _read_mask(board: BoardDoc) -> Values:
    setup = board.root.find("setup")
    return {name: _read(setup, token, default) for name, (token, default) in _MASK.items()}


def _write_mask(board: BoardDoc, values: Values) -> None:
    setup = _setup_block(board.root)
    for name, value in values.items():
        stored = value if isinstance(value, bool) or name == "paste_ratio" else snap(value)
        _put(setup, build(_MASK[name][0], stored), _ORDER)


def _read_tenting(board: BoardDoc) -> Values:
    setup = board.root.find("setup")
    node = setup.find("tenting") if setup is not None else None
    if node is None:
        return {"front": True, "back": True}
    words = {a.raw for a in node.atoms()}  # KiCad 9 lists the tented sides
    return {side: side in words or is_yes(node, side) for side in ("front", "back")}


def _write_tenting(board: BoardDoc, values: Values) -> None:
    now = _read_tenting(board) | values
    if board.info.supports("fmt_via_protection"):
        node = build("tenting", *(build(side, now[side]) for side in ("front", "back")))
    else:
        node = build("tenting", *(map(sym, [s for s in now if now[s]] or ["none"])))
    _put(_setup_block(board.root), node, _ORDER)


def _hatch_rows(board: BoardDoc) -> dict[str, Node]:
    setup = board.root.find("setup")
    defaults = setup.find("zone_defaults") if setup is not None else None
    rows = defaults.find_all("property") if defaults is not None else ()
    return {row.value_of("layer") or "": row for row in rows}


def _read_hatch(board: BoardDoc) -> Values:
    found: Values = {}
    for layer, row in _hatch_rows(board).items():
        position = row.find("hatch_position")
        xy = position.find("xy") if position is not None else None
        if xy is not None:
            found[layer] = {"x": xy.get_float(0) or 0.0, "y": xy.get_float(1) or 0.0}
    return found


def _write_hatch(board: BoardDoc, values: Values) -> None:
    board.info.require("fmt_zone_hatch_offsets")
    setup, rows = _setup_block(board.root), _hatch_rows(board)
    defaults = setup.find("zone_defaults")
    if defaults is None:
        _put(setup, defaults := build("zone_defaults"), _ORDER)
    for raw, at in values.items():
        layer = board.layers.resolve(raw, allowed=lambda n: n.endswith(".Cu"), field="values")
        offset = build("hatch_position", build("xy", snap(at["x"]), snap(at["y"])))
        row = rows.get(layer)
        if row is None:
            defaults.append(build("property", build("layer", layer), offset))
        elif (old := row.find("hatch_position")) is not None:
            _swap(row, old, offset)
        else:
            row.append(offset)


_FINISH = (
    "layer",
    "copper_finish",
    "dielectric_constraints",
    "edge_connector",
    "castellated_pads",
    "edge_plating",
)


def _stackup(board: BoardDoc) -> Node | None:
    setup = board.root.find("setup")
    return setup.find("stackup") if setup is not None else None


def _read_finish(board: BoardDoc) -> Values:
    node = _stackup(board)
    constrained = is_yes(node, "dielectric_constraints")
    connector = node.value_of("edge_connector") if node is not None else None
    return {
        "copper_finish": _read(node, "copper_finish", "None"),
        "plated_board_edge": is_yes(node, "edge_plating"),
        "edge_connector": connector if connector in ("yes", "bevelled") else "none",
        "castellated_pads": is_yes(node, "castellated_pads"),
        "impedance_controlled": constrained,
        "dielectric_constraints": constrained,
    }


def _write_finish(board: BoardDoc, values: Values) -> None:
    node = _stackup(board)
    if node is None:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            "The board file has no stackup section, which holds the finish.",
            what="stackup",
            hint="Open Board Setup > Physical Stackup in KiCad once and save to create it.",
        )
    constrained = _agree(values, "impedance_controlled", "dielectric_constraints")
    for token, value in (
        ("copper_finish", values.get("copper_finish")),
        ("dielectric_constraints", constrained),
        ("edge_connector", values.get("edge_connector")),
        ("castellated_pads", values.get("castellated_pads")),
        ("edge_plating", values.get("plated_board_edge")),
    ):
        # KiCad leaves these out when they are off.
        if value in (False, "none") and token != "dielectric_constraints":
            if (old := node.find(token)) is not None:
                node.remove(old)
        elif value is not None:
            _put(
                node, build(token, sym(str(value)) if token == "edge_connector" else value), _FINISH
            )


#: What KiCad 10.0.6 plots when a board names no layers (it writes this on save).
_DEFAULT_PLOT_LAYERS = 0x55555555_5755F5FF


def _read_plot(board: BoardDoc) -> Values:
    setup = board.root.find("setup")
    node = setup.find("pcbplotparams") if setup is not None else None
    raw = node.value_of("layerselection") if node is not None else None
    mask = _DEFAULT_PLOT_LAYERS if raw is None else int(raw.replace("_", ""), 16)
    return {
        "layers": [layer.name for layer in board.layers if mask >> LAYER_IDS[layer.name] & 1],
        **{name: _read(node, token, default) for name, (token, default) in _PLOT.items()},
        "dxf_units": "inches" if is_yes(node, "dxfimperialunits", True) else "mm",
    }


def _write_plot(board: BoardDoc, values: Values) -> None:
    setup = _setup_block(board.root)
    node = setup.find("pcbplotparams")
    if node is None:
        node = setup.append(build("pcbplotparams"))
    given = dict(values)
    for a, b in (
        ("use_gerber_x2", "use_gerber_attributes"),
        ("use_gerber_netlist_attributes", "include_gerber_netlist_info"),
    ):
        flag = _agree(given, a, b)
        given.pop(b, None)
        if flag is not None:
            given[a] = flag
    if "layers" in given:
        names = [board.layers.resolve(raw, field="values.layers") for raw in given.pop("layers")]
        digits = f"{sum(1 << LAYER_IDS[name] for name in set(names)):032x}"
        groups = "_".join(digits[i : i + 8] for i in range(0, 32, 8))
        node.set_child("layerselection", sym(f"0x{groups}"))
    if "dxf_units" in given:
        node.set_child("dxfimperialunits", given.pop("dxf_units") == "inches")
    for name, value in given.items():
        node.set_child(_PLOT[name][0], value)


_HEADER = ("general", "paper", "title_block", "layers", "setup")


def _read_page(board: BoardDoc) -> Values:
    node = board.root.find("paper")
    if node is None:
        return {"paper": "A4", "portrait": False, "width": None, "height": None}
    user = node.get(0) == "User"
    return {
        "paper": node.get(0),
        "portrait": any(a.raw == "portrait" for a in node.atoms()),
        "width": node.get_float(1) if user else None,
        "height": node.get_float(2) if user else None,
    }


def _write_page(board: BoardDoc, values: Values) -> None:
    now = _read_page(board) | values
    if now["paper"] not in PAPERS:
        raise _bad("values.paper", "unknown_paper", f"KiCad has no paper {now['paper']!r}.")
    size = (now["width"], now["height"])
    if now["paper"] != "User":
        if {"width", "height"} & values.keys():
            raise _bad("values.width", "not_applicable", "Only the paper User has its own size.")
        rest = [sym("portrait")] if now["portrait"] else []
    elif None in size:
        raise _bad("values.width", "missing", "The paper User needs a width and a height.")
    elif values.get("portrait"):
        raise _bad("values.portrait", "not_applicable", "Give User paper its width and height.")
    else:
        rest = [snap(side) for side in size]
    _put(board.root, build("paper", now["paper"], *rest), _HEADER)


def _read_title(board: BoardDoc) -> Values:
    node = board.root.find("title_block")
    found: Values = {name: _read(node, token, "") for name, token in _TITLE.items()}
    comments = [""] * 9
    for row in node.find_all("comment") if node is not None else ():
        number = int(row.get(0) or 0)
        if 1 <= number <= 9:
            comments[number - 1] = row.get(1) or ""
    while comments and not comments[-1]:
        comments.pop()
    return found | {"comments": comments}


def _write_title(board: BoardDoc, values: Values) -> None:
    now = _read_title(board) | values
    rows = [build(token, now[name]) for name, token in _TITLE.items() if now[name]]
    rows += [build("comment", i, text) for i, text in enumerate(now["comments"], 1) if text]
    old = board.root.find("title_block")
    if rows:
        _put(board.root, build("title_block", *rows), _HEADER)
    elif old is not None:
        board.root.remove(old)


def send_title_block(board: Board, values: Values) -> None:
    """Make the title block in KiCad 10 exactly ``values``, as the section is read."""
    request = editor_commands_pb2.SetTitleBlockInfo()
    request.document.CopyFrom(board.document)
    for name in _TITLE:
        setattr(request.title_block, name, values[name])
    for i, text in enumerate(values["comments"], 1):
        setattr(request.title_block, f"comment{i}", text)
    board.client.send(request, Empty)


_READERS: dict[str, Callable[[BoardDoc], Values]] = {
    "mask_paste": _read_mask,
    "via_tenting": _read_tenting,
    "zone_hatch_offsets": _read_hatch,
    "finish": _read_finish,
    "plot_settings": _read_plot,
    "page": _read_page,
    "title_block": _read_title,
}
_WRITERS: dict[str, Callable[[BoardDoc, Values], None]] = {
    "mask_paste": _write_mask,
    "via_tenting": _write_tenting,
    "zone_hatch_offsets": _write_hatch,
    "finish": _write_finish,
    "plot_settings": _write_plot,
    "page": _write_page,
    "title_block": _write_title,
}


# The project file ---------------------------------------------------------------------------------

_ROOT = ("board", "design_settings")
_DEFAULTS = (*_ROOT, "defaults")
MASK_TO_COPPER = "solder_mask_to_copper_clearance"
_CLASSES = {
    "silkscreen": "silk",
    "copper": "copper",
    "edge_cuts": "board_outline",
    "courtyard": "courtyard",
    "fab": "fab",
    "other": "other",
}
#: Key of a text class -> stored name and KiCad's default, which depends on the class.
_TEXT: dict[str, tuple[str, Any]] = {
    "text_size_x": ("text_size_h", 1.0),
    "text_size_y": ("text_size_v", 1.0),
    "text_thickness": ("text_thickness", 0.15),
    "italic": ("text_italic", False),
    "keep_upright": ("text_upright", False),
}
_TEXT_DEFAULTS = {
    "silk_line_width": 0.1,
    "silk_text_thickness": 0.1,
    "copper_line_width": 0.2,
    "copper_text_size_h": 1.5,
    "copper_text_size_v": 1.5,
    "copper_text_thickness": 0.3,
    "board_outline_line_width": 0.05,
    "courtyard_line_width": 0.05,
    "fab_line_width": 0.1,
    "other_line_width": 0.1,
}
_UNITS = ("inches", "mils", "mm", "automatic")
_FORMATS = ("no_suffix", "bare_suffix", "wrap_suffix")
_POSITIONS = ("outside", "inline")
_NM = 1_000_000
#: Key -> path below ``defaults``, default, and the choices or unit of the stored number.
_DIMENSIONS: dict[str, tuple[tuple[str, ...], Any, Any]] = {
    "units": (("dimension_units",), 3, _UNITS),
    "units_format": (("dimensions", "units_format"), 0, _FORMATS),
    "precision": (("dimension_precision",), 4, None),
    "suppress_trailing_zeros": (("dimensions", "suppress_zeroes"), True, None),
    "text_position": (("dimensions", "text_position"), 0, _POSITIONS),
    "keep_text_aligned": (("dimensions", "keep_text_aligned"), True, None),
    "arrow_length": (("dimensions", "arrow_length"), 1_270_000, _NM),
    "extension_offset": (("dimensions", "extension_offset"), 500_000, _NM),
}
_ARCS: dict[str, tuple[tuple[str, ...], Any]] = {
    "max_error": (("rules", "max_error"), 0.005),
    "allow_fillets_outside_zones": (("zones_allow_external_fillets",), False),
    "min_thermal_spokes": (("rules", "min_resolved_spokes"), 2),
    "stackup_height_in_lengths": (("rules", "use_height_for_length_calcs"), True),
}
_TEARDROP: dict[str, tuple[str, Any]] = {
    "best_length_ratio": ("td_length_ratio", 0.5),
    "max_length": ("td_maxlen", 1.0),
    "best_width_ratio": ("td_height_ratio", 1.0),
    "max_width": ("td_maxheight", 2.0),
    "curve_points": ("td_curve_segcount", 0),
    "allow_two_segments": ("td_allow_use_two_tracks", True),
    "on_pads_in_zones": ("td_on_pad_in_zone", False),
}
#: Shape class -> its name in the parameter list, and the targets that turn it on.
_TARGETS: dict[str, tuple[str, dict[str, bool]]] = {
    "round_shapes": ("td_round_shape", {"td_onvia": True, "td_onpthpad": True}),
    "rect_shapes": ("td_rect_shape", {"td_onsmdpad": True}),
    "track_to_track": ("td_track_end", {"td_ontrackend": False}),
}


def _stored(project: Json, path: Iterable[str], default: Any) -> Any:
    found = get_at(project, tuple(path))
    return default if found is MISSING or found is None else found


def read_project_section(project: Json, section: str) -> Values:
    """A section as KiCad would use it: KiCad's default where the file has no value."""
    if section == "mask_paste":
        return {MASK_TO_COPPER: _stored(project, (*_ROOT, "rules", MASK_TO_COPPER), 0.0)}
    if section == "text_defaults":
        return {name: _read_text(project, stored) for name, stored in _CLASSES.items()}
    if section == "arc_approximation":
        return {
            name: _stored(project, (*_ROOT, *path), default)
            for name, (path, default) in _ARCS.items()
        }
    if section == "teardrop_defaults":
        return {name: _read_teardrop(project, name) for name in _TARGETS}
    found: Values = {}
    for name, (path, default, kind) in _DIMENSIONS.items():
        value = _stored(project, (*_DEFAULTS, *path), default)
        if isinstance(kind, tuple):  # an unknown number stays a number
            value = kind[value] if value in range(len(kind)) else value  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]
        found[name] = value / _NM if kind == _NM else value
    return found


def _read_text(project: Json, stored: str) -> Values:
    def value(key: str, default: Any) -> Any:
        key = f"{stored}_{key}"
        return _stored(project, (*_DEFAULTS, key), _TEXT_DEFAULTS.get(key, default))

    found = {"line_width": value("line_width", 0.1)}
    if stored not in ("board_outline", "courtyard"):
        found |= {name: value(key, default) for name, (key, default) in _TEXT.items()}
    return found


def _teardrop_row(project: Json, shape: str) -> tuple[str, ...] | None:
    rows = _stored(project, (*_ROOT, "teardrop_parameters"), [])
    wanted = _TARGETS[shape][0]
    for i, row in enumerate(rows):
        if row.get("td_target_name") == wanted:
            return (*_ROOT, "teardrop_parameters", str(i))
    return None


def _read_teardrop(project: Json, shape: str) -> Values:
    row = _teardrop_row(project, shape)
    found: Values = {
        "enabled": all(
            _stored(project, (*_ROOT, "teardrop_options", "0", key), default)
            for key, default in _TARGETS[shape][1].items()
        )
    }
    for name, (key, default) in _TEARDROP.items():
        found[name] = default if row is None else _stored(project, (*row, key), default)
    return found | {"prefer_zone_connection": not found["on_pads_in_zones"]}


def write_project_section(project: Json, section: str, values: Values) -> None:
    if section == "mask_paste":
        set_at(project, (*_ROOT, "rules", MASK_TO_COPPER), values[MASK_TO_COPPER])
    elif section == "arc_approximation":
        for name, value in values.items():
            set_at(project, (*_ROOT, *_ARCS[name][0]), value)
    elif section == "dimension_defaults":
        for name, given in values.items():
            path, _, kind = _DIMENSIONS[name]
            value = given
            if isinstance(kind, tuple):
                value = kind.index(given)  # pyright: ignore[reportUnknownVariableType, reportUnknownMemberType]
            set_at(project, (*_DEFAULTS, *path), round(value * _NM) if kind == _NM else value)
    elif section == "text_defaults":
        for name, given in values.items():
            for key, value in given.items():
                stored = "line_width" if key == "line_width" else _TEXT[key][0]
                set_at(project, (*_DEFAULTS, f"{_CLASSES[name]}_{stored}"), value)
    else:
        for shape, given in values.items():
            _write_teardrop(project, shape, dict(given))


def _write_teardrop(project: Json, shape: str, values: Values) -> None:
    prefer = _agree(values, "on_pads_in_zones", "prefer_zone_connection", opposite=True)
    values.pop("prefer_zone_connection", None)
    if prefer is not None:
        values["on_pads_in_zones"] = prefer
    if (enabled := values.pop("enabled", None)) is not None:
        options = (*_ROOT, "teardrop_options")
        if not _stored(project, options, []):
            set_at(project, options, [{}])
        for key in _TARGETS[shape][1]:
            set_at(project, (*options, "0", key), enabled)
    if not values:
        return
    row = _teardrop_row(project, shape)
    if row is None:
        rows = list(_stored(project, (*_ROOT, "teardrop_parameters"), []))
        new: Json = dict(_TEARDROP.values())
        rows.append(new | {"td_target_name": _TARGETS[shape][0]})
        set_at(project, (*_ROOT, "teardrop_parameters"), rows)
        row = (*_ROOT, "teardrop_parameters", str(len(rows) - 1))
    for name, value in values.items():
        set_at(project, (*row, _TEARDROP[name][0]), value)
