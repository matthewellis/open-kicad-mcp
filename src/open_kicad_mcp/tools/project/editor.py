# SPDX-License-Identifier: Apache-2.0
"""The editor toolset: what KiCad's editors hold, and their selection (A-PRJ-08, A-PRJ-09)."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any, Literal

from kipy.errors import ApiError
from kipy.proto.common.envelope_pb2 import ApiStatusCode
from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad import editor as live
from open_kicad_mcp.kicad.editor import Editor, Identity, SavedDocument, SavedObject
from open_kicad_mcp.kicad.ipc import IpcFailure, IpcFailureKind, KiCadIpc, OpenDocument, unavailable
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

CAPABILITIES = (
    "observe_documents",
    "observe_active_context",
    "read_selection",
    "mutate_selection",
    "cross_probe",
    "activate_document",
    "activate_sheet",
    "reveal_object",
    "center_object",
    "fit_view",
)
NO_COMMAND = "KiCad's API has no typed command for this."
ACTIVE_NOTE = (
    "KiCad's API does not say which window or sheet is in front, and the order of its document "
    "list does not mean that either."
)

Kiid = Annotated[str, Field(min_length=1)]
SheetInstancePath = Annotated[
    list[Kiid] | None,
    Field(
        description="Schematic only: sheet UUIDs from the root to the sheet; the root is [root]."
    ),
]


class IdentityInput(ToolInput):
    editor: Editor
    project_name: Annotated[str, Field(description="As get_editor_state reports it.")]
    project_path: Annotated[str, Field(description="As get_editor_state reports it.")]
    sheet_instance_path: SheetInstancePath = None
    sheet_path_display: Annotated[str | None, Field(description="Shown only.")] = None

    def identity(self, *, document: bool, sheet: bool) -> Identity:
        path = self.sheet_instance_path
        found = Identity(
            self.editor,
            self.project_name,
            self.project_path,
            getattr(self, "document_path", None),
            None if path is None else tuple(path),
        )
        found.check(document=document, sheet=sheet)
        return found


DocumentPath = Annotated[str, Field(description="The saved .kicad_pcb or .kicad_sch.")]


class SelectedItem(Record):
    kiid: str
    kind: str
    reference: str | None
    sheet_instance_path: list[str] | None = None


def _ipc(ctx: ToolContext) -> KiCadIpc:
    ipc = ctx.kicad.ipc()
    if not ipc.endpoint.configured:
        failure = IpcFailure(IpcFailureKind.NOT_CONFIGURED, "No KiCad API socket was found.")
        raise unavailable(failure)
    return ipc


def _saved_path(ctx: ToolContext, raw: str) -> Path:
    path = resolve_path(raw, ctx.settings)
    if not path.is_file():
        raise OkmError(
            ErrorKind.NOT_FOUND, f"There is no saved {path.name}.", what="document", path=str(path)
        )
    return path


def _instance(path: list[str] | tuple[str, ...] | None) -> str | None:
    return None if not path else "/" + "/".join(path)


def _saved(ctx: ToolContext, identity: Identity) -> SavedDocument:
    assert identity.document_path is not None
    path = _saved_path(ctx, identity.document_path)
    sheet = _instance(identity.sheet_instance_path)
    return live.read_saved(path, identity.editor, identity.project_name, sheet)


# get_editor_state -------------------------------------------------------------------------------


class EditorStateInput(ToolInput):
    timeout_seconds: Annotated[int, Field(ge=1, le=60)] = 5


class EditorEntry(Record):
    editor: Editor
    addressable: bool
    unavailable_reason: str | None
    documents: list[dict[str, Any]]
    capabilities: dict[str, dict[str, Any]]


class EditorStateOutput(ToolOutput):
    kicad_version: dict[str, Any]
    evidence_source: Literal["kicad_ipc"] = "kicad_ipc"
    editors: list[EditorEntry]
    capabilities: dict[str, dict[str, Any]]
    active_editor: None = None
    active_document: None = None
    active_sheet_instance: None = None
    active_context_note: str = ACTIVE_NOTE


def _capability(available: bool, reason: str | None = None) -> dict[str, Any]:
    found: dict[str, Any] = {"available": available, "evidence_source": "kicad_ipc"}
    return found if reason is None else {**found, "reason": reason}


async def get_editor_state(args: EditorStateInput, ctx: ToolContext) -> EditorStateOutput:
    ipc = _ipc(ctx)
    ping = await ipc.ping(args.timeout_seconds)
    if not ping.responsive:
        failure = ping.ipc_failure or IpcFailure(
            IpcFailureKind.REQUEST_FAILED, f"KiCad did not answer within {args.timeout_seconds} s"
        )
        raise unavailable(failure)
    version = await ipc.version()
    editors: list[EditorEntry] = []
    for editor in ("pcb", "schematic"):
        try:
            documents = await ipc.open_documents(editor)
            reason = None
        except ApiError as exc:
            if exc.code not in (ApiStatusCode.AS_UNHANDLED, ApiStatusCode.AS_UNIMPLEMENTED):
                raise unavailable(IpcFailure(IpcFailureKind.REQUEST_FAILED, str(exc))) from exc
            documents, reason = (), f"This KiCad's API cannot list the {editor} editor's documents."
        editors.append(
            EditorEntry(
                editor=editor,
                addressable=reason is None,
                unavailable_reason=reason,
                documents=[live.document_entry(d) for d in documents],
                capabilities={},
            )
        )
    pcb, schematic = editors
    selection = None
    if pcb.addressable and pcb.documents:
        probe = (await ipc.capabilities(refresh=True)).get("ipc_selection")
        selection = probe.available if probe else False
    selection_reason = None
    if selection is None:
        selection_reason = "It can only be learnt while a board is open in the PCB editor."
    elif not selection:
        selection_reason = "This KiCad's API has no selection commands."
    for entry in editors:
        usable = bool(selection) and entry.editor == "pcb"
        reason = selection_reason if entry.editor == "pcb" else entry.unavailable_reason
        entry.capabilities = {
            "observe_documents": _capability(entry.addressable, entry.unavailable_reason),
            "read_selection": _capability(usable, None if usable else reason),
            "mutate_selection": _capability(usable, None if usable else reason),
        }
    both = pcb.addressable and schematic.addressable
    shared = {
        name: _capability(False, NO_COMMAND)
        for name in CAPABILITIES
        if name not in ("observe_documents", "read_selection", "mutate_selection", "cross_probe")
    }
    shared["observe_active_context"] = _capability(False, ACTIVE_NOTE)
    return EditorStateOutput(
        kicad_version={
            "full": version.full,
            "major": version.major,
            "minor": version.minor,
            "patch": version.patch,
        },
        editors=editors,
        capabilities={
            "observe_documents": _capability(
                pcb.addressable or schematic.addressable, pcb.unavailable_reason
            ),
            "read_selection": pcb.capabilities["read_selection"],
            "mutate_selection": pcb.capabilities["mutate_selection"],
            "cross_probe": _capability(
                both, None if both else "Both editors must be able to list their documents."
            ),
            **shared,
        },
    )


# get_editor_selection ---------------------------------------------------------------------------


class SelectionInput(IdentityInput):
    document_path: Annotated[
        str | None, Field(description="The saved .kicad_pcb; needed for the pcb editor.")
    ] = None


class SelectionOutput(ToolOutput):
    document: dict[str, Any]
    items: list[SelectedItem]
    count: int
    freshness: dict[str, Any]


async def get_editor_selection(args: SelectionInput, ctx: ToolContext) -> SelectionOutput:
    identity = args.identity(document=args.editor == "pcb", sheet=args.editor == "schematic")
    ipc = _ipc(ctx)
    before = await live.open_documents(ipc, identity.editor)
    document = live.match(identity, before)
    items = await live.selection(ipc, document)
    after = await live.open_documents(ipc, identity.editor)
    listed = [[live.document_entry(d) for d in documents] for documents in (before, after)]
    if listed[0] != listed[1]:
        raise OkmError(
            ErrorKind.STALE_TARGET,
            "KiCad's open documents changed while the selection was read.",
            reason="documents_changed",
        )
    saved = None
    path = identity.document_path or document.path
    if path:
        try:
            sheet = _instance(identity.sheet_instance_path)
            saved = live.read_saved(Path(path), identity.editor, identity.project_name, sheet)
        except OkmError:
            ctx.warn("saved_document_unreadable", "References come from the saved document.")
    found = [
        SelectedItem(
            kiid=item.kiid,
            kind=item.kind,
            reference=_reference_of(saved, item.kiid),
            sheet_instance_path=list(identity.sheet_instance_path or []) or None,
        )
        for item in items
        if item.kiid is not None
    ]
    if len(found) < len(items):
        ctx.warn(
            "fields_not_reported",
            f"{len(items) - len(found)} selected field(s) are left out: KiCad's API does not "
            "give a field's KIID.",
        )
    return SelectionOutput(
        document=live.document_entry(document),
        items=found,
        count=len(found),
        freshness={
            "open_documents_before": len(before),
            "open_documents_after": len(after),
            "consistent": True,
        },
    )


def _reference_of(saved: SavedDocument | None, kiid: str) -> str | None:
    found = saved.objects.get(kiid) if saved else None
    return found.reference if found else None


# set_editor_selection ---------------------------------------------------------------------------


class SetSelectionInput(IdentityInput):
    document_path: DocumentPath
    operation: Annotated[
        live.Operation, Field(description="replace is clear then add, checked as one change.")
    ]
    object_kiids: Annotated[
        list[str], Field(max_length=500, description="Empty for clear; otherwise 1 to 500 KIIDs.")
    ]


class SetSelectionOutput(ToolOutput):
    resolved_targets: list[SelectedItem]
    mutation: dict[str, Any]
    changed: bool


async def set_editor_selection(args: SetSelectionInput, ctx: ToolContext) -> SetSelectionOutput:
    identity = args.identity(document=True, sheet=args.editor == "schematic")
    kiids = args.object_kiids
    if (args.operation == "clear") != (not kiids):
        raise live_invalid("object_kiids", "Give KIIDs for every operation except clear.")
    if any(not k.strip() for k in kiids) or len(set(kiids)) != len(kiids):
        raise live_invalid("object_kiids", "KIIDs must be unique and not empty.")
    saved = _saved(ctx, identity)
    missing = [k for k in kiids if k not in saved.objects]
    if missing:
        raise OkmError(
            ErrorKind.STALE_TARGET,
            f"{saved.path.name} has no object {missing[0]}. Save the document in KiCad first.",
            reason="not_in_saved_document",
            kiids=missing,
        )
    targets = [saved.objects[k] for k in kiids]
    ipc = _ipc(ctx)
    document = live.match(identity, await live.open_documents(ipc, identity.editor))
    _refuse_unsafe(targets, await _version(ipc))
    before = await _selected(ipc, document)
    await live.change_selection(ipc, document, args.operation, kiids)
    after = await _selected(ipc, document)
    expected = {
        "clear": set[str](),
        "add": set(before) | set(kiids),
        "remove": set(before) - set(kiids),
        "replace": set(kiids),
    }[args.operation]
    if set(after) != expected:
        raise OkmError(
            ErrorKind.READBACK_MISMATCH,
            "KiCad's selection afterwards is not the one asked for.",
            operation="set_editor_selection",
            requested_kiids=kiids,
            before_kiids=before,
            after_kiids=after,
        )
    return SetSelectionOutput(
        resolved_targets=[SelectedItem(**t.record()) for t in targets],
        mutation={"operation": args.operation, "before": before, "after": after, "verified": True},
        changed=set(before) != set(after),
    )


async def _selected(ipc: KiCadIpc, document: OpenDocument) -> list[str]:
    """The selected KIIDs. A selected field has none, so it is shown as "field"."""
    return [s.kiid or "field" for s in await live.selection(ipc, document)]


def live_invalid(field: str, message: str) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=field, reason="object_kiids")


async def _version(ipc: KiCadIpc) -> tuple[int, int, int] | None:
    try:
        found = await ipc.version()
    except OkmError:
        return None
    return found.major, found.minor, found.patch


def _refuse_unsafe(targets: list[SavedObject], version: tuple[int, int, int] | None) -> None:
    fields = [t for t in targets if t.kind == "field"]
    if fields:
        raise OkmError(
            ErrorKind.UNSUPPORTED_CAPABILITY,
            "KiCad's API reports a selected field without its KIID, so the change could not "
            "be checked. Select the footprint or symbol instead.",
            capability="mutate_selection",
            required_version=None,
            kiids=[t.kiid for t in fields],
        )
    unsafe = [t for t in targets if live.kinds_unsafe_on(version)(t)]
    if unsafe:
        raise OkmError(
            ErrorKind.UNSUPPORTED_CAPABILITY,
            f"Selecting a {unsafe[0].kind} through the API leaves KiCad 9 busy, so it is refused.",
            capability="mutate_selection",
            required_version="10",
            kiids=[t.kiid for t in unsafe],
        )


# resolve_navigation_target ----------------------------------------------------------------------


class NavigationInput(IdentityInput):
    document_path: DocumentPath
    object_kiid: Annotated[str | None, Field(min_length=1)] = None
    reference: Annotated[
        str | None, Field(min_length=1, description="A designator such as C10.")
    ] = None


class NavigationOutput(ToolOutput):
    target: dict[str, Any]
    matched_by: Literal["kiid", "reference"]
    live_context_evidence: dict[str, Any]
    saved_evidence: dict[str, Any]


async def resolve_navigation_target(args: NavigationInput, ctx: ToolContext) -> NavigationOutput:
    identity = args.identity(document=True, sheet=args.editor == "schematic")
    if args.object_kiid is None and args.reference is None:
        raise live_invalid("object_kiid", "Give object_kiid, reference or both.")
    saved = _saved(ctx, identity)
    ipc = _ipc(ctx)
    document = live.match(identity, await live.open_documents(ipc, identity.editor))
    owner_kind = "footprint" if identity.editor == "pcb" else "symbol"
    by_reference = None
    if args.reference is not None:
        found = [
            o
            for o in saved.objects.values()
            if o.kind == owner_kind
            and o.node.parent is saved.root
            and o.reference == args.reference
        ]
        if len(found) > 1:
            raise OkmError(
                ErrorKind.AMBIGUOUS_TARGET,
                f"{len(found)} objects are {args.reference}.",
                candidates=[o.record() for o in found],
            )
        by_reference = found[0] if found else None
    target = saved.objects.get(args.object_kiid) if args.object_kiid else by_reference
    if target is None:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"{saved.path.name} has no such object.",
            what="object",
            name=args.object_kiid or args.reference,
        )
    if args.reference is not None and by_reference is not target:
        raise OkmError(
            ErrorKind.STALE_TARGET,
            f"{args.object_kiid} is not {args.reference} in the saved document.",
            reason="kiid_reference_mismatch",
        )
    return NavigationOutput(
        target={
            **target.record(),
            "document_path": str(saved.path),
            "sheet_instance_path": args.sheet_instance_path,
        },
        matched_by="kiid" if args.object_kiid else "reference",
        live_context_evidence={
            "source": "kicad_ipc_open_documents",
            "document": live.document_entry(document),
        },
        saved_evidence={
            "source": "saved_file",
            "path": str(saved.path),
            "revision": saved.revision,
        },
    )


# resolve_cross_probe_target ---------------------------------------------------------------------


class CrossProbeInput(ToolInput):
    source_editor: Editor
    project_name: str
    project_path: str
    schematic_document_path: Annotated[str, Field(description="The .kicad_sch with the symbol.")]
    pcb_document_path: Annotated[str, Field(description="The .kicad_pcb.")]
    schematic_sheet_instance_path: Annotated[
        list[Kiid], Field(min_length=1, description="The sheet instance of the symbol.")
    ]
    source_object_kiid: Annotated[
        str, Field(min_length=1, description="Symbol UUID, or footprint KIID for a pcb source.")
    ]
    sheet_path_display: str | None = None


class CrossProbeOutput(ToolOutput):
    resolution: dict[str, Any]
    live_context_evidence: dict[str, Any]
    destination_navigation: dict[str, Any] = {
        "attempted": False,
        "status": "not_attempted",
        "reason": "KiCad's API has no typed command to show an object.",
    }


async def resolve_cross_probe_target(args: CrossProbeInput, ctx: ToolContext) -> CrossProbeOutput:
    sheet = tuple(args.schematic_sheet_instance_path)
    schematic = Identity(
        "schematic", args.project_name, args.project_path, args.schematic_document_path, sheet
    )
    board = Identity("pcb", args.project_name, args.project_path, args.pcb_document_path)
    schematic.check(document=True, sheet=True)
    board.check(document=True, sheet=False)
    symbols, footprints = _saved(ctx, schematic), _saved(ctx, board)
    ipc = _ipc(ctx)
    documents = {}
    for identity in (schematic, board):
        try:
            listed = await live.open_documents(ipc, identity.editor)
        except OkmError as exc:
            if exc.kind is ErrorKind.UNSUPPORTED_CAPABILITY:
                exc.fields["capability"] = "cross_probe"
            raise
        documents[identity.editor] = live.document_entry(live.match(identity, listed))

    def missing(reason: str, message: str) -> OkmError:
        return OkmError(
            ErrorKind.NOT_FOUND,
            message,
            what="cross_probe_destination",
            source_kiid=args.source_object_kiid,
            reason=reason,
        )

    def source_of(saved: SavedDocument, kind: str) -> SavedObject:
        found = saved.objects.get(args.source_object_kiid)
        if found is None or found.kind != kind or found.node.parent is not saved.root:
            raise OkmError(
                ErrorKind.NOT_FOUND,
                f"{saved.path.name} has no {kind} {args.source_object_kiid}.",
                what=kind,
                name=args.source_object_kiid,
            )
        return found

    if args.source_editor == "schematic":
        source = source_of(symbols, "symbol")
        link = "/" + "/".join([*sheet[1:], source.kiid])
        found = [
            o
            for o in footprints.objects.values()
            if o.kind == "footprint" and o.node.value_of("path") == link
        ]
        if len(found) > 1:
            raise OkmError(
                ErrorKind.AMBIGUOUS_TARGET,
                f"{len(found)} footprints come from this symbol.",
                candidates=[o.record() for o in found],
            )
        if not found:
            raise missing("missing_link", "No footprint on the board comes from this symbol.")
        destination = found[0]
    else:
        source = source_of(footprints, "footprint")
        link = source.node.value_of("path") or ""
        parts = link.split("/")
        if not link:
            raise missing("missing_link", "The footprint is linked to no symbol.")
        if parts[0] != "" or len(parts) < 2 or not all(parts[1:]):
            raise missing("malformed_link", f"The footprint's link {link!r} is not a path.")
        if parts[1:-1] != list(sheet[1:]):
            raise missing("instance_mismatch", "The footprint comes from another sheet instance.")
        destination = symbols.objects.get(parts[-1])
        if destination is None or destination.kind != "symbol":
            raise missing("missing_link", "The schematic has no symbol of the footprint's link.")
    if source.reference != destination.reference:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"The symbol is {source.reference} but the footprint {destination.reference}.",
            what="cross_probe_destination",
            source_kiid=args.source_object_kiid,
            reason="reference_mismatch",
            references=[source.reference, destination.reference],
        )
    symbol = source if args.source_editor == "schematic" else destination
    other = "pcb" if args.source_editor == "schematic" else "schematic"
    return CrossProbeOutput(
        resolution={
            "source": source.record(),
            "destination": destination.record(),
            "symbol_path": [*sheet, symbol.kiid],
        },
        live_context_evidence={
            "source_document": documents[args.source_editor],
            "destination_document": documents[other],
        },
    )
