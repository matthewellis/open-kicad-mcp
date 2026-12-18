# SPDX-License-Identifier: Apache-2.0
"""KiCad's editors: which documents they hold, and their selection (A-PRJ-08, A-PRJ-09).

Live answers prove that a document is open; the saved file proves what an object is.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from google.protobuf.empty_pb2 import Empty
from google.protobuf.message import Message
from kipy.errors import ApiError
from kipy.proto.common.commands import editor_commands_pb2 as commands
from kipy.proto.common.envelope_pb2 import ApiStatusCode
from kipy.util.proto import unpack_any

from ..errors import ErrorKind, OkmError
from ..handles import file_revision
from .ipc import IpcTransportError, KiCadIpc, OpenDocument, canonical_path, classify, unavailable
from .schematic.hierarchy import node_property
from .schematic.instances import instance_entries
from .sexpr import Node, parse, read_bytes

Editor = Literal["schematic", "pcb"]
SUFFIX = {"schematic": ".kicad_sch", "pcb": ".kicad_pcb"}
#: Time limit of every request about the selection.
SELECTION_TIMEOUT_S = 10.0

#: KiCad's typed items by the kind this server reports.
_TYPES = {
    "FootprintInstance": "footprint",
    "Pad": "pad",
    "Field": "field",
    "Track": "track",
    "Arc": "arc",
    "Via": "via",
    "Zone": "zone",
    "BoardText": "text",
    "BoardTextBox": "text_box",
    "BoardGraphicShape": "shape",
    "Dimension": "dimension",
    "Group": "group",
    "ReferenceImage": "image",
    "Table": "table",
    "Barcode": "barcode",
    "ReferencePoint": "point",
}
_HEADS = {
    "footprint": "footprint",
    "pad": "pad",
    "property": "field",
    "segment": "track",
    "arc": "arc",
    "via": "via",
    "zone": "zone",
    "gr_text": "text",
    "fp_text": "text",
    "gr_text_box": "text_box",
    "fp_text_box": "text_box",
    "dimension": "dimension",
    "group": "group",
    "image": "image",
    "table": "table",
    "barcode": "barcode",
    "point": "point",
    "symbol": "symbol",
    "sheet": "sheet",
    "wire": "wire",
    "bus": "bus",
    "junction": "junction",
    "no_connect": "no_connect",
    "label": "label",
    "global_label": "global_label",
    "hierarchical_label": "hierarchical_label",
    "text": "text",
    "text_box": "text_box",
    "bus_entry": "bus_entry",
    **{
        f"{p}_{s}": "shape" for p in ("gr", "fp") for s in ("line", "rect", "circle", "arc", "poly")
    },
    **dict.fromkeys(("gr_curve", "fp_curve", "polyline", "rectangle", "circle"), "shape"),
}


@dataclass(frozen=True)
class Identity:
    editor: Editor
    project_name: str
    project_path: str
    document_path: str | None = None
    sheet_instance_path: tuple[str, ...] | None = None

    def check(self, *, document: bool, sheet: bool) -> None:
        """Arguments that cannot fit, refused before KiCad is asked anything."""
        if self.editor == "pcb" and self.sheet_instance_path is not None:
            raise _invalid("sheet_instance_path", "A board has no sheet instances.")
        if document and self.document_path is None:
            raise _invalid("document_path", f"The {self.editor} editor needs a document_path.")
        if (
            self.document_path is not None
            and Path(self.document_path).suffix != SUFFIX[self.editor]
        ):
            raise _invalid("document_path", f"Expected a {SUFFIX[self.editor]} file.")
        if self.editor == "schematic" and sheet and not self.sheet_instance_path:
            raise _invalid("sheet_instance_path", "The schematic editor needs the sheet instance.")
        if self.sheet_instance_path is not None and not all(self.sheet_instance_path):
            raise _invalid("sheet_instance_path", "Sheet UUIDs cannot be empty.")
        for name in ("project_name", "project_path"):
            if not getattr(self, name):
                raise _invalid(name, f"{name} cannot be empty.")


def _invalid(field: str, message: str) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=field, reason="identity")


# What KiCad has open ----------------------------------------------------------------------------


def document_entry(document: OpenDocument) -> dict[str, Any]:
    spec = document.specifier
    entry: dict[str, Any] = {
        "project_name": document.project_name or "",
        "project_path": spec.project.path,
        "document_path": document.path,
    }
    if document.type == "schematic":
        entry["sheet_instances"] = [_sheet_of(document)]
    return entry


def _sheet_of(document: OpenDocument) -> list[str]:
    return [k.value for k in document.specifier.sheet_path.path]


async def open_documents(ipc: KiCadIpc, editor: Editor) -> tuple[OpenDocument, ...]:
    """The documents of one editor, or the error for a KiCad that cannot list them."""
    try:
        return await ipc.open_documents(editor)
    except ApiError as exc:
        if exc.code in (ApiStatusCode.AS_UNHANDLED, ApiStatusCode.AS_UNIMPLEMENTED):
            raise unsupported(
                "observe_documents",
                f"This KiCad's API cannot list the {editor} editor's documents.",
            ) from exc
        raise unavailable(classify(exc)) from exc
    except IpcTransportError as exc:
        raise unavailable(exc.failure) from exc


def unsupported(capability: str, message: str, version: str = "10") -> OkmError:
    """KiCad 10.0.6 has no API for the schematic editor; kicad-python plans it for KiCad 11."""
    if "schematic" in message:
        version = "11"
    return OkmError(
        ErrorKind.UNSUPPORTED_CAPABILITY, message, capability=capability, required_version=version
    )


def match(identity: Identity, documents: Sequence[OpenDocument]) -> OpenDocument:
    """The one open document that the identity names (P3, A-PRJ-08)."""
    wanted = canonical_path(identity.project_path)
    projects = [
        d
        for d in documents
        if d.project_name == identity.project_name
        and canonical_path(d.specifier.project.path or "/") == wanted
    ]
    if not projects:
        seen = {(d.project_name, d.specifier.project.path) for d in documents}
        raise OkmError(
            ErrorKind.WRONG_DOCUMENT,
            f"KiCad's {identity.editor} editor does not have the project {identity.project_name}.",
            reason="project_not_open",
            open_projects=[{"name": n, "path": p} for n, p in sorted(seen, key=str)],
        )
    found = projects
    if identity.document_path is not None:
        path = canonical_path(identity.document_path)
        # KiCad names a schematic document by its sheet instance only, never by file.
        found = [
            d
            for d in found
            if (d.path and canonical_path(d.path) == path)
            or (d.path is None and d.type == "schematic")
        ]
        if not found:
            raise OkmError(
                ErrorKind.WRONG_DOCUMENT,
                f"KiCad does not have {Path(identity.document_path).name} open.",
                reason="document_not_open",
                open_documents=[d.path for d in projects],
            )
    if identity.sheet_instance_path is not None:
        sheet = list(identity.sheet_instance_path)
        within = found
        found = [d for d in within if _sheet_of(d) == sheet]
        if not found:
            raise OkmError(
                ErrorKind.WRONG_DOCUMENT,
                "KiCad does not have that sheet instance open.",
                reason="sheet_instance_not_open",
                open_sheet_instances=[
                    [k.value for k in d.specifier.sheet_path.path] for d in within
                ],
            )
    if len(found) > 1:
        raise OkmError(
            ErrorKind.AMBIGUOUS_TARGET,
            "Several open documents fit this identity.",
            candidates=[document_entry(d) for d in found],
        )
    return found[0]


# The saved document -----------------------------------------------------------------------------


@dataclass(frozen=True)
class SavedObject:
    kiid: str
    kind: str
    reference: str | None
    node: Node

    def record(self) -> dict[str, Any]:
        return {"kiid": self.kiid, "kind": self.kind, "reference": self.reference}


@dataclass(frozen=True)
class SavedDocument:
    path: Path
    revision: str
    objects: dict[str, SavedObject]
    root: Node


def read_saved(path: Path, editor: Editor, project: str, sheet: str | None) -> SavedDocument:
    """Every object of a saved document by KIID. A schematic's references are those of ``sheet``."""
    data = read_bytes(path)
    root = parse(data, path=path).root
    objects: dict[str, SavedObject] = {}
    for node, owner in _walk(root):
        kiid = node.value_of("uuid") or node.value_of("tstamp")
        kind = _HEADS.get(node.head)
        if not kiid or kind is None:
            continue
        reference = None
        if owner is not None:
            reference = _reference(owner, editor, project, sheet)
        elif node.head in ("footprint", "symbol"):
            reference = _reference(node, editor, project, sheet)
        objects.setdefault(kiid, SavedObject(kiid, kind, reference or None, node))
    return SavedDocument(path, file_revision(data), objects, root)


def _walk(root: Node) -> Iterator[tuple[Node, Node | None]]:
    """Each object with the footprint or symbol that it belongs to."""
    for node in root.nodes():
        if node.head in ("lib_symbols", "embedded_files", "setup"):
            continue
        yield node, None
        if node.head in ("footprint", "symbol"):
            for child in node.walk():
                if child is not node:
                    yield child, node


def _reference(owner: Node, editor: Editor, project: str, sheet: str | None) -> str:
    if editor == "pcb":
        return node_property(owner, "Reference")
    for path, entry in instance_entries(owner, project):
        if path == sheet:
            return entry.value_of("reference") or ""
    return ""


# The selection ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Selected:
    """A selected item. KiCad names a field by its number in its footprint, so it has no KIID."""

    kiid: str | None
    kind: str


def _header(message: Any, document: OpenDocument) -> None:
    message.header.document.CopyFrom(document.specifier)


def decode(items: Sequence[Any]) -> list[Selected]:
    """Every selected item. One that cannot be decoded fails the whole read."""
    found: list[Selected] = []
    for item in items:
        name = item.TypeName().rsplit(".", 1)[-1]
        try:
            message = unpack_any(item)
        except (ValueError, KeyError, TypeError) as exc:
            raise _undecodable(name or "an item without a type") from exc
        kind = _TYPES.get(name) or _snake(name)
        if kind == "field":
            found.append(Selected(None, kind))
            continue
        kiid = getattr(getattr(message, "id", None), "value", "")
        if not name or not kiid:
            raise _undecodable(name or "an item without a type")
        found.append(Selected(kiid, kind))
    return found


def _snake(name: str) -> str:
    return "".join(f"_{c.lower()}" if c.isupper() else c for c in name).lstrip("_")


def _undecodable(name: str) -> OkmError:
    return OkmError(
        ErrorKind.UNSUPPORTED_CAPABILITY,
        f"KiCad selected {name}, which this server cannot decode, so nothing is reported.",
        capability="read_selection",
        item_type=name,
    )


async def _send(ipc: KiCadIpc, message: Message, reply: type[Message]) -> Any:
    try:
        return await ipc.call(lambda c: c.send(message, reply), SELECTION_TIMEOUT_S)
    except ApiError as exc:
        if exc.code in (ApiStatusCode.AS_UNHANDLED, ApiStatusCode.AS_UNIMPLEMENTED):
            raise unsupported("read_selection", "This KiCad's API has no selection.") from exc
        raise unavailable(classify(exc)) from exc
    except IpcTransportError as exc:
        raise unavailable(exc.failure) from exc


async def selection(ipc: KiCadIpc, document: OpenDocument) -> list[Selected]:
    request = commands.GetSelection()
    _header(request, document)
    return decode((await _send(ipc, request, commands.SelectionResponse)).items)


Operation = Literal["clear", "add", "remove", "replace"]


async def change_selection(
    ipc: KiCadIpc, document: OpenDocument, operation: Operation, kiids: Sequence[str]
) -> None:
    def ids(message: Any) -> Any:
        _header(message, document)
        for kiid in kiids:
            message.items.add().value = kiid
        return message

    if operation in ("clear", "replace"):
        clear = commands.ClearSelection()
        _header(clear, document)
        await _send(ipc, clear, Empty)
    if operation in ("add", "replace") and kiids:
        await _send(ipc, ids(commands.AddToSelection()), commands.SelectionResponse)
    if operation == "remove":
        await _send(ipc, ids(commands.RemoveFromSelection()), commands.SelectionResponse)


def kinds_unsafe_on(version: tuple[int, int, int] | None) -> Callable[[SavedObject], bool]:
    """Objects whose selection leaves KiCad 9's API busy.

    In KiCad 9.0.6 a selected pad, zone, shape of a footprint or shape in a group made every
    later request fail with "busy" for as long as it was watched, five seconds.
    """
    if version is not None and version >= (10, 0, 0):
        return lambda _: False

    def unsafe(item: SavedObject) -> bool:
        parent = item.node.parent
        inside = parent is not None and parent.head == "footprint" and item.kind != "field"
        grouped = item.kind == "shape" and _grouped(item)
        return item.kind in {"pad", "zone"} or inside or grouped

    return unsafe


def _grouped(item: SavedObject) -> bool:
    root = item.node
    while root.parent is not None:
        root = root.parent
    for group in root.find_all("group"):
        members = group.find("members")
        if members is not None and any(a.value == item.kiid for a in members.atoms()):
            return True
    return False
