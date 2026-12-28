# SPDX-License-Identifier: Apache-2.0
"""``set_board_view``: what the PCB editor shows. Never changes design data."""

from __future__ import annotations

from collections.abc import Awaitable
from pathlib import Path
from typing import Annotated, Any, Literal

from google.protobuf.empty_pb2 import Empty
from kipy.errors import ApiError
from kipy.proto.board import board_commands_pb2
from kipy.proto.common.commands import editor_commands_pb2
from kipy.proto.common.types import base_types_pb2
from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import file_revision
from open_kicad_mcp.kicad.board import BoardDoc, board_path, item_id, open_live_board, read_board
from open_kicad_mcp.kicad.board.access import LiveBoard
from open_kicad_mcp.kicad.board.footprint_model import reference_of
from open_kicad_mcp.kicad.board.layers import layer_from_ipc, layer_to_ipc
from open_kicad_mcp.kicad.ipc import IpcTransportError
from open_kicad_mcp.kicad.json_file import dump_json, parse_json
from open_kicad_mcp.kicad.safety import atomic_write, check_not_open_in_kicad
from open_kicad_mcp.kicad.sexpr import read_bytes
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

Fraction = Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)]

_NET_COLOURS = {
    "all": board_commands_pb2.NetColorDisplayMode.NCDM_ALL,
    "ratsnest": board_commands_pb2.NetColorDisplayMode.NCDM_RATSNEST,
    "off": board_commands_pb2.NetColorDisplayMode.NCDM_OFF,
}
_RATSNEST = {
    "all": board_commands_pb2.RatsnestDisplayMode.RDM_ALL_LAYERS,
    "visible_layers": board_commands_pb2.RatsnestDisplayMode.RDM_VISIBLE_LAYERS,
}
_FLIP = {
    True: board_commands_pb2.BoardFlipMode.BFM_FLIPPED_X,
    False: board_commands_pb2.BoardFlipMode.BFM_NORMAL,
}
#: Tool actions tried in turn; KiCad says which names it knows.
CLEAR_HIGHLIGHT = ("pcbnew.EditorControl.clearHighlight",)
ZOOM_TO_SELECTION = ("common.Control.zoomFitSelection", "pcbnew.Control.zoomFitSelection")
#: Kept in the project file. KiCad 10.0.6 kept presets and viewports written this way on a save;
#: it dropped every layer pair format tried, so those are not written.
PRESETS = ("layer_presets", "viewports", "layer_pair_presets")
STORED = ("layer_presets", "viewports")
EDITOR = (
    "visible_layers",
    "active_layer",
    "flip_view",
    "opacity",
    "net_color_mode",
    "ratsnest_display",
    "highlight_nets",
    "focus_items",
    "refresh",
)


class Opacity(ToolInput):
    tracks: Fraction | None = None
    vias: Fraction | None = None
    pads: Fraction | None = None
    zones: Fraction | None = None
    images: Fraction | None = None
    filled_shapes: Fraction | None = None


class LayerPreset(ToolInput):
    name: Annotated[str, Field(min_length=1)]
    layers: list[str]


class Viewport(ToolInput):
    name: Annotated[str, Field(min_length=1)]
    x: float
    y: float
    width: Annotated[float, Field(gt=0)]
    height: Annotated[float, Field(gt=0)]


class LayerPair(ToolInput):
    top: str
    bottom: str
    enabled: bool = True


class SetBoardViewInput(ToolInput):
    board: str
    visible_layers: Annotated[
        list[str] | None, Field(description="Exactly these layers are shown.")
    ] = None
    active_layer: str | None = None
    flip_view: Annotated[bool | None, Field(description="View the board from below.")] = None
    opacity: Opacity | None = None
    net_color_mode: Literal["all", "ratsnest", "off"] | None = None
    ratsnest_display: Literal["all", "visible_layers", "none"] | None = None
    highlight_nets: Annotated[list[str] | None, Field(description="[] clears.")] = None
    focus_items: Annotated[
        list[str] | None,
        Field(min_length=1, description="UUIDs or footprint references to select and zoom to."),
    ] = None
    layer_presets: list[LayerPreset] | None = None
    viewports: list[Viewport] | None = None
    layer_pair_presets: list[LayerPair] | None = None
    refresh: Annotated[bool, Field(description="Redraw the editor.")] = False


class Unsupported(Record):
    field: str
    capability: str


class SetBoardViewOutput(ToolOutput):
    applied: Annotated[list[str], Field(description="Fields set in the running KiCad.")]
    stored: Annotated[list[str], Field(description="Fields written to the project's files.")]
    unsupported: list[Unsupported]
    source: Literal["live", "file"]


def _requested(args: SetBoardViewInput) -> list[str]:
    asked = [n for n in (*EDITOR, *PRESETS) if getattr(args, n) not in (None, False)]
    if args.opacity is not None and not args.opacity.model_dump(exclude_none=True):
        asked.remove("opacity")
    return asked


def _all_unsupported(unsupported: list[Unsupported]) -> OkmError:
    return OkmError(
        ErrorKind.UNSUPPORTED_CAPABILITY,
        "KiCad cannot apply any of the requested view settings: "
        + ", ".join(u.field for u in unsupported)
        + ".",
        capability=unsupported[0].capability,
        unsupported=[u.model_dump() for u in unsupported],
    )


def _mismatch(field: str, wanted: object, found: object) -> OkmError:
    return OkmError(
        ErrorKind.READBACK_MISMATCH,
        f"KiCad shows {field} as {found}, not {wanted}.",
        operation="set_board_view",
        details=[field],
    )


class _View:
    """One request to the running KiCad, collecting what it did."""

    def __init__(self, ctx: ToolContext, live: LiveBoard, board: BoardDoc) -> None:
        self.ctx, self.live, self.board = ctx, live, board
        self.applied: list[str] = []
        self.unsupported: list[Unsupported] = []

    def skip(self, field: str, capability: str) -> None:
        self.unsupported.append(Unsupported(field=field, capability=capability))

    async def send(self, message: Any, reply: Any, capability: str) -> Any:
        """One request. A command this KiCad lacks is ``unsupported_capability``."""
        try:
            return await self.live.ipc.read(lambda c: c.send(message, reply))
        except (ApiError, IpcTransportError) as exc:
            raise LiveBoard.failure(exc, capability) from exc

    async def step(self, fields: list[str], work: Awaitable[object]) -> None:
        """Run some fields; when KiCad lacks a command for them, list them as unsupported."""
        try:
            await work
        except OkmError as exc:
            if exc.kind is not ErrorKind.UNSUPPORTED_CAPABILITY:
                raise
            for field in fields:
                self.skip(field, str(exc.fields.get("capability") or "ipc_" + field))

    async def action(self, names: tuple[str, ...]) -> str | None:
        """Run the first of ``names`` that KiCad knows; None when it knows none."""
        for name in names:
            command = editor_commands_pb2.RunAction()
            command.action = name
            answer = await self.send(
                command, editor_commands_pb2.RunActionResponse, "ipc_run_action"
            )
            if answer.status == editor_commands_pb2.RunActionStatus.RAS_OK:
                return name
        return None

    async def visible_layers(self, wanted: list[str]) -> None:
        ids = [layer_to_ipc(n) for n in wanted]
        await self.live.command(
            lambda b: b.set_visible_layers(ids),
            operation="set_board_view",
            capability="ipc_visible_layers",
        )
        shown: Any = await self.live.query(
            lambda b: b.get_visible_layers(), capability="ipc_visible_layers"
        )
        found = sorted({layer_from_ipc(x) for x in shown})
        if found != wanted:
            raise _mismatch("visible_layers", wanted, found)
        self.applied.append("visible_layers")

    async def active_layer(self, layer: str) -> None:
        await self.live.command(
            lambda b: b.set_active_layer(layer_to_ipc(layer)),
            operation="set_board_view",
            capability="ipc_active_layer",
        )
        now: Any = await self.live.query(
            lambda b: b.get_active_layer(), capability="ipc_active_layer"
        )
        if layer_from_ipc(now) != layer:
            raise _mismatch("active_layer", layer, layer_from_ipc(now))
        self.applied.append("active_layer")

    async def appearance(self, args: SetBoardViewInput) -> None:
        changes: dict[str, int] = {}
        if args.flip_view is not None:
            changes["board_flip"] = _FLIP[args.flip_view]
        if args.net_color_mode is not None:
            changes["net_color_display"] = _NET_COLOURS[args.net_color_mode]
        if args.ratsnest_display == "none":
            self.skip("ratsnest_display", "ipc_ratsnest_hidden")
        elif args.ratsnest_display is not None:
            changes["ratsnest_display"] = _RATSNEST[args.ratsnest_display]
        if not changes:
            return
        settings: Any = await self.live.query(
            lambda b: b.get_editor_appearance_settings(),
            capability="ipc_board_editor_appearance",
        )
        for name, value in changes.items():
            setattr(settings.proto, name, value)
        await self.live.command(
            lambda b: b.set_editor_appearance_settings(settings),
            operation="set_board_view",
            capability="ipc_board_editor_appearance",
        )
        after: Any = await self.live.query(
            lambda b: b.get_editor_appearance_settings(),
            capability="ipc_board_editor_appearance",
        )
        for name, value in changes.items():
            if getattr(after.proto, name) != value:
                raise _mismatch(name, value, getattr(after.proto, name))
        fields = {
            "board_flip": "flip_view",
            "net_color_display": "net_color_mode",
            "ratsnest_display": "ratsnest_display",
        }
        self.applied += [fields[n] for n in changes]

    async def highlight(self, nets: list[str]) -> None:
        if nets:
            # KiCad's highlight action works on what is under the cursor, not on named nets.
            self.skip("highlight_nets", "ipc_highlight_nets")
            return
        if await self.action(CLEAR_HIGHLIGHT) is None:
            self.skip("highlight_nets", "ipc_run_action")
            return
        self.ctx.warn(
            "run_action_unverified",
            "The highlight was cleared with a KiCad tool action, whose effect cannot be read back.",
        )
        self.applied.append("highlight_nets")

    async def focus(self, ids: list[str]) -> None:
        footprints = {item_id(f) for f in self.board.footprints()}
        if not footprints.issuperset(ids) and (await self.live.ipc.version()).major < 10:
            # Selecting anything but a footprint leaves KiCad 9 busy for good (kinds_unsafe_on).
            self.skip("focus_items", "ipc_focus_items")
            return
        header = self.live.document.specifier
        clear = editor_commands_pb2.ClearSelection()
        clear.header.document.CopyFrom(header)
        select = editor_commands_pb2.AddToSelection()
        select.header.document.CopyFrom(header)
        for uuid in ids:
            select.items.add().value = uuid
        await self.send(clear, Empty, "ipc_selection")
        await self.send(select, editor_commands_pb2.SelectionResponse, "ipc_selection")
        name = await self.action(ZOOM_TO_SELECTION)
        if name is None:
            self.skip("focus_items", "ipc_focus_items")
            return
        self.ctx.warn(
            "run_action_unverified",
            f"The items were selected and KiCad's tool action {name} zoomed to the selection; "
            "the zoom cannot be read back. The editor's selection now holds these items.",
        )
        self.applied.append("focus_items")

    def resolve(self, wanted: list[str]) -> list[str]:
        by_reference = {reference_of(f): item_id(f) for f in self.board.footprints()}
        ids: list[str] = []
        for name in wanted:
            uuid = by_reference.get(name)
            if uuid is None and self.board.item(name) is not None:
                uuid = name
            if uuid is None:
                raise OkmError(
                    ErrorKind.NOT_FOUND,
                    f"The board has no item or footprint {name}.",
                    what="item",
                    name=name,
                    field="focus_items",
                )
            ids.append(uuid)
        return ids

    async def refresh(self) -> None:
        command = editor_commands_pb2.RefreshEditor()
        command.frame = base_types_pb2.FrameType.FT_PCB_EDITOR
        await self.send(command, Empty, "ipc_refresh_editor")
        self.applied.append("refresh")


async def _closed(ctx: ToolContext, raw: str, editor: list[str]) -> OkmError:
    """Why the editor fields cannot be set: the board is not open in a reachable KiCad."""
    try:
        await open_live_board(ctx, raw)
    except OkmError as exc:
        exc.fields.setdefault("fields", editor)
        return exc
    raise AssertionError("the board was open after all")  # checked just before


def _project_of(path: Path) -> Path:
    project = path.with_suffix(".kicad_pro")
    if not project.is_file():
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"{path.name} has no project file {project.name} to keep presets in.",
            what="project",
            path=str(project),
        )
    return project


def _upsert(entries: list[Any], name: str, values: dict[str, Any]) -> None:
    for entry in entries:
        if isinstance(entry, dict) and entry.get("name") == name:
            entry.update(values)  # pyright: ignore[reportUnknownMemberType]
            return
    entries.append({"name": name, **values})


async def _store(ctx: ToolContext, args: SetBoardViewInput, path: Path) -> None:
    """Upsert layer presets and viewports into the board's project file, in one write."""
    check_not_open_in_kicad(path)
    project = _project_of(path)
    layers = (await read_board(ctx, args.board, "saved")).board.layers
    data = read_bytes(project)
    value = parse_json(data, project)
    if not isinstance(value, dict):
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"{project.name} is not a KiCad project file.",
            reason="bad_project_file",
            path=str(project),
        )
    board: Any = value.setdefault("board", {})
    for preset in args.layer_presets or ():
        ids = []
        for name in preset.layers:
            layer = layers.get(layers.resolve(name))
            assert layer is not None
            ids.append(layer.id)
        entries = board.setdefault("layer_presets", [])
        is_new = not any(isinstance(e, dict) and e.get("name") == preset.name for e in entries)
        extra = {"activeLayer": -2, "flipBoard": False} if is_new else {}
        _upsert(entries, preset.name, {"layers": sorted(set(ids)), **extra})
    for view in args.viewports or ():
        rect = {"x": view.x, "y": view.y, "w": view.width, "h": view.height}
        # KiCad keeps a viewport in its internal unit, the nanometre.
        _upsert(
            board.setdefault("viewports", []),
            view.name,
            {k: float(round(v * 1_000_000)) for k, v in rect.items()},
        )
    atomic_write(project, dump_json(value, data), expected_revision=file_revision(data))


async def set_board_view(args: SetBoardViewInput, ctx: ToolContext) -> SetBoardViewOutput:
    asked = _requested(args)
    if not asked:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "Give at least one view setting to change.",
            reason="empty_request",
            field="board",
        )
    pairs = [
        Unsupported(field=n, capability="prj_" + n)
        for n in PRESETS
        if n in asked and n not in STORED
    ]
    stored = [n for n in STORED if n in asked]
    editor = [n for n in asked if n in EDITOR]
    if stored:
        path = board_path(ctx, args.board)
        identity = await ctx.kicad.ipc().identify_board(path)
        if identity.document is not None:
            raise OkmError(
                ErrorKind.NOT_PERMITTED,
                "KiCad has this board open and would overwrite the project's presets when it "
                "saves; its API cannot set them.",
                reason="file_open_in_kicad",
                hint="Close the board in KiCad and retry, or set them in KiCad.",
                fields=stored,
            )
        if editor:
            raise await _closed(ctx, args.board, editor)
        await _store(ctx, args, path)
        return SetBoardViewOutput(applied=[], stored=stored, unsupported=pairs, source="file")
    if not editor:
        raise _all_unsupported(pairs)
    presets = pairs
    live = await open_live_board(ctx, args.board)
    view = _View(ctx, live, await live.snapshot())
    view.unsupported += presets
    if args.opacity is not None and "opacity" in asked:
        view.skip("opacity", "ipc_layer_opacity")
    # Check every name before KiCad is told anything.
    layers = view.board.layers
    visible = None
    if args.visible_layers is not None:
        visible = sorted({layers.resolve(n) for n in args.visible_layers})
    active = None if args.active_layer is None else layers.resolve(args.active_layer)
    focus = None if args.focus_items is None else view.resolve(args.focus_items)
    if visible is not None:
        await view.step(["visible_layers"], view.visible_layers(visible))
    if active is not None:
        await view.step(["active_layer"], view.active_layer(active))
    looks = [n for n in ("flip_view", "net_color_mode", "ratsnest_display") if n in asked]
    await view.step(looks, view.appearance(args))
    if args.highlight_nets is not None:
        await view.step(["highlight_nets"], view.highlight(args.highlight_nets))
    if focus is not None:
        await view.step(["focus_items"], view.focus(focus))
    if args.refresh:
        await view.step(["refresh"], view.refresh())
    if not view.applied:
        raise _all_unsupported(view.unsupported)
    return SetBoardViewOutput(
        applied=view.applied, stored=[], unsupported=view.unsupported, source="live"
    )
