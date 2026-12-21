# SPDX-License-Identifier: Apache-2.0
"""What a sandboxed KiCad schematic editor does with real IPC requests (IPC plan, Wave 4, P5).

The handler probe (``scripts/probe_ipc_handlers.py``) sent empty requests. This one sends real
ones to a standalone schematic editor (eeschema) with a schematic open, and to the project
manager, and records every answer:

- ``docs``: what ``GetOpenDocuments`` names, and every read with a real payload (items by type
  and by id, bounding boxes, selection, title block, save to string, run action);
- ``create``: ``CreateItems`` for each schematic message kipy ships (wire, bus, graphic line,
  local, global, hierarchical and directive label), a board track, and a schematic type URL
  KiCad's API has no message for (junction);
- ``update``: ``UpdateItems`` of an existing wire moved and an existing label renamed;
- ``hit_test``: ``HitTest`` of existing wires, labels, symbols, pins and fields by UUID, at their
  position and far away (the only read that answers, so it is also the existence check below);
- ``delete``: ``DeleteItems`` of one wire, of a symbol, of an unknown UUID; existence afterwards;
  then whether anything reached disk 12 s later: the schematic, the project file, local history
  or autosave files (the sandbox's autosave interval is set to 5 s);
- ``commit``: delete in a commit then drop it, delete two items in one commit and keep it, two
  commits at once, ``EndCommit`` with an unknown id;
- ``hierarchy``: a root with one sub-sheet; how the sub-sheet's items are addressed (sheet path
  in the document specifier or not) and whether one can be deleted;
- ``manager``: the project manager (``kicad``) started on the project: which documents and
  commands it answers, ``UpdateBoardFromSchematic`` included (the editors cannot be opened
  without the user interface, so this sees the manager alone).

Every request has a timeout. After a timeout nothing more is sent to that editor (on 10.0.6 the
item and commit commands crash it: exit code -11 is recorded); each experiment starts its own
sandbox. Only a KiCad this
script starts through ``KiCadSandbox`` (private config folder and socket) is used, on throwaway
copies of the divider fixture.

Usage, from the repository root:
    OKM_TEST_SANDBOX=1 OKM_SANDBOX_EXTRA_KICAD=/path/KiCad.app \\
        uv run python scripts/probe_schematic_ipc.py . 10.0.9 out.json [experiment ...]
(arguments: repository, KiCad version prefix, output file, then optionally the experiments to
run, named as above; all run by default)
"""

from __future__ import annotations

import dataclasses
import json
import re
import sys
import tempfile
import time
import traceback
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

sys.path.insert(0, sys.argv[1])
from google.protobuf import any_pb2
from google.protobuf.empty_pb2 import Empty
from google.protobuf.json_format import MessageToDict
from google.protobuf.message import Message
from kipy import KiCad
from kipy.proto.board import board_types_pb2
from kipy.proto.common.commands import annotation_commands_pb2 as annotation
from kipy.proto.common.commands import base_commands_pb2 as base
from kipy.proto.common.commands import editor_commands_pb2 as commands
from kipy.proto.common.types import base_types_pb2, enums_pb2
from kipy.proto.common.types.base_types_pb2 import DocumentType
from kipy.proto.schematic import schematic_types_pb2 as sch

from open_kicad_mcp.kicad.sandbox import KiCadSandbox, SandboxInstall, find_sandbox_installs
from tests.fixtures.generator import FixtureProject, write_divider_project

prefix, out_path = sys.argv[2], Path(sys.argv[3])
chosen = set(sys.argv[4:])
install = next(i for i in find_sandbox_installs() if i.version.startswith(prefix))
APPS = install.editor.parents[3]
TIMEOUT_MS = 8000
SETTLE_S = 1.0
NM = 1_000_000
out: dict[str, Any] = {"kicad": install.version, "kipy_schematic_messages": [], "experiments": {}}
out["kipy_schematic_messages"] = list(sch.DESCRIPTOR.message_types_by_name)


def dump() -> None:
    out_path.write_text(json.dumps(out, indent=1, default=str))


# Fixtures ---------------------------------------------------------------------------------------


def divider(folder: Path) -> FixtureProject:
    return write_divider_project(folder / "divider")


def items_of(text: str, kind: str) -> list[dict[str, Any]]:
    """UUID and first point of each top-level item of a kind, read from the file text."""
    found = []
    for match in re.finditer(rf"\n\t\({kind}\s", text):
        body = text[match.start() : text.find("\n\t)", match.start())]
        point = re.search(r"\((?:at|xy) ([-\d.]+) ([-\d.]+)", body)
        uid = re.search(r'\(uuid "([^"]+)"\)', body)
        if uid:
            found.append(
                {
                    "uuid": uid.group(1),
                    "at": (float(point.group(1)), float(point.group(2))) if point else None,
                    "head": " ".join(body.split()[:2])[:40],
                }
            )
    return found


def with_subsheet(fixture: FixtureProject) -> dict[str, str]:
    """Add a sheet ``child`` holding one wire and one label to the divider's root sheet."""
    root_text = fixture.schematic.read_text("utf-8")
    root_uuid = re.search(r'\(uuid "([^"]+)"\)', root_text)
    version = re.search(r"\(version (\d+)\)", root_text)
    if root_uuid is None or version is None:
        raise RuntimeError("the fixture schematic has no uuid or version")
    sheet_uuid, wire_uuid, label_uuid = (str(uuid.uuid4()) for _ in range(3))
    child = f"""(kicad_sch
\t(version {version.group(1)})
\t(generator "eeschema")
\t(generator_version "10.0")
\t(uuid "{uuid.uuid4()}")
\t(paper "A4")
\t(lib_symbols)
\t(wire
\t\t(pts
\t\t\t(xy 50.8 50.8) (xy 76.2 50.8)
\t\t)
\t\t(stroke
\t\t\t(width 0)
\t\t\t(type default)
\t\t)
\t\t(uuid "{wire_uuid}")
\t)
\t(label "CHILD_NET"
\t\t(at 50.8 50.8 0)
\t\t(effects
\t\t\t(font
\t\t\t\t(size 1.27 1.27)
\t\t\t)
\t\t\t(justify left bottom)
\t\t)
\t\t(uuid "{label_uuid}")
\t)
\t(embedded_fonts no)
)
"""
    (fixture.folder / "child.kicad_sch").write_text(child, "utf-8")
    sheet = f"""\t(sheet
\t\t(at 152.4 50.8)
\t\t(size 25.4 12.7)
\t\t(stroke
\t\t\t(width 0.1524)
\t\t\t(type solid)
\t\t)
\t\t(fill
\t\t\t(color 0 0 0 0.0000)
\t\t)
\t\t(uuid "{sheet_uuid}")
\t\t(property "Sheetname" "child"
\t\t\t(at 152.4 50.0884 0)
\t\t\t(effects
\t\t\t\t(font
\t\t\t\t\t(size 1.27 1.27)
\t\t\t\t)
\t\t\t\t(justify left bottom)
\t\t\t)
\t\t)
\t\t(property "Sheetfile" "child.kicad_sch"
\t\t\t(at 152.4 64.0846 0)
\t\t\t(effects
\t\t\t\t(font
\t\t\t\t\t(size 1.27 1.27)
\t\t\t\t)
\t\t\t\t(justify left top)
\t\t\t)
\t\t)
\t\t(instances
\t\t\t(project "{fixture.name}"
\t\t\t\t(path "/{root_uuid.group(1)}"
\t\t\t\t\t(page "2")
\t\t\t\t)
\t\t\t)
\t\t)
\t)
"""
    at = root_text.index("\t(sheet_instances")
    fixture.schematic.write_text(root_text[:at] + sheet + root_text[at:], "utf-8")
    return {
        "root": root_uuid.group(1),
        "sheet": sheet_uuid,
        "wire": wire_uuid,
        "label": label_uuid,
    }


# Sandbox ----------------------------------------------------------------------------------------


@dataclasses.dataclass
class Session:
    sandbox: KiCadSandbox
    kicad: KiCad
    doc: base_types_pb2.DocumentSpecifier | None
    folder: Path
    hung: bool = False

    def file(self, name: str) -> Path:
        return self.sandbox.project_dir / name


def program(name: str) -> SandboxInstall:
    paths = {
        "eeschema": APPS / "eeschema.app/Contents/MacOS/eeschema",
        "kicad": install.editor.parents[4] / "MacOS/kicad",
        "pcbnew": install.editor,
    }
    return dataclasses.replace(install, editor=paths[name])


def start(
    fixture: FixtureProject, which: str = "eeschema", document: Path | None = None
) -> Session:
    sandbox = KiCadSandbox(program(which), document or fixture.schematic, start_timeout_s=90)
    config = sandbox.root / "config" / install.major_minor / "kicad_common.json"
    settings = json.loads(config.read_text("utf-8"))
    settings["system"] = {"autosave_interval": 5, "local_history_debounce": 1}
    config.write_text(json.dumps(settings), "utf-8")
    sandbox.start()
    kicad = KiCad(socket_path=sandbox.endpoint, kicad_token="", timeout_ms=TIMEOUT_MS)
    doc = None
    started = time.monotonic()
    while time.monotonic() - started < 60:
        try:
            docs = kicad.get_open_documents(DocumentType.DOCTYPE_SCHEMATIC)
            if docs:
                doc = docs[0]
                break
        except Exception:  # noqa: BLE001 - not ready yet, or no handler (manager)
            if which != "eeschema" and time.monotonic() - started > 15:
                break
        time.sleep(2)
    if which == "eeschema" and doc is None:
        sandbox.stop()
        raise RuntimeError("the schematic editor never listed its document")
    time.sleep(SETTLE_S)
    return Session(sandbox, kicad, doc, fixture.folder)


def call(s: Session, message: Message, response: type[Message] = Empty) -> dict[str, Any]:
    """Send one request; the answer as a dict, or the error, with the time it took.

    After a timeout the editor is taken as hung and nothing more is sent to it; the next
    experiment starts a fresh sandbox.
    """
    if s.hung:
        return {"skipped": "the editor timed out on an earlier request"}
    began = time.monotonic()
    try:
        answer = s.kicad._client.send(message, response)
        try:
            result: dict[str, Any] = {"ok": MessageToDict(answer)}
        except Exception:  # noqa: BLE001 - echoes a type this kipy cannot decode
            result = {"ok": {"text": str(answer)[:600]}}
    except Exception as exc:  # noqa: BLE001
        text = " ".join(str(exc).split())[:300]
        result = {"error": text}
        if "timed out" in text.lower():
            result["timeout"] = True
            s.hung = True
    result["ms"] = round((time.monotonic() - began) * 1000)
    return result


def packed(message: Message) -> any_pb2.Any:
    holder = any_pb2.Any()
    holder.Pack(message)
    return holder


def kiid(value: str) -> base_types_pb2.KIID:
    return base_types_pb2.KIID(value=value)


def vec(x_mm: float, y_mm: float) -> base_types_pb2.Vector2:
    return base_types_pb2.Vector2(x_nm=round(x_mm * NM), y_nm=round(y_mm * NM))


def document(s: Session) -> base_types_pb2.DocumentSpecifier:
    if s.doc is None:
        raise RuntimeError("no schematic document is open")
    return s.doc


def header(s: Session, sheet: list[str] | None = None) -> base_types_pb2.ItemHeader:
    head = base_types_pb2.ItemHeader()
    head.document.CopyFrom(document(s))
    if sheet is not None:
        head.document.sheet_path.path.extend(kiid(u) for u in sheet)
    return head


def hit(s: Session, uid: str, at: tuple[float, float], sheet: list[str] | None = None) -> Any:
    message = commands.HitTest(header=header(s, sheet), id=kiid(uid), position=vec(*at))
    message.tolerance = 0
    answer = call(s, message, commands.HitTestResponse)
    if "ok" in answer:
        return answer["ok"].get("result", "HTR_UNKNOWN")
    return answer.get("error") or answer.get("skipped")


def create(s: Session, *items: Message, sheet: list[str] | None = None) -> dict[str, Any]:
    message = commands.CreateItems(header=header(s, sheet))
    message.items.extend(packed(i) for i in items)
    return call(s, message, commands.CreateItemsResponse)


def delete(s: Session, *uids: str, sheet: list[str] | None = None) -> dict[str, Any]:
    message = commands.DeleteItems(header=header(s, sheet))
    message.item_ids.extend(kiid(u) for u in uids)
    return call(s, message, commands.DeleteItemsResponse)


def begin(s: Session) -> tuple[dict[str, Any], str | None]:
    answer = call(s, commands.BeginCommit(header=header(s)), commands.BeginCommitResponse)
    return answer, answer.get("ok", {}).get("id", {}).get("value")


def end(s: Session, commit: str | None, action: int, text: str = "probe") -> dict[str, Any]:
    message = commands.EndCommit(header=header(s), action=action, message=text)  # type: ignore[arg-type]
    if commit:
        message.id.value = commit
    return call(s, message, commands.EndCommitResponse)


def snapshot(folder: Path) -> dict[str, float]:
    return {
        str(p.relative_to(folder)): p.stat().st_mtime
        for p in sorted(folder.rglob("*"))
        if p.is_file()
    }


def changed(before: dict[str, float], after: dict[str, float]) -> dict[str, list[str]]:
    return {
        "new": sorted(set(after) - set(before)),
        "modified": sorted(k for k in set(after) & set(before) if after[k] != before[k]),
        "gone": sorted(set(before) - set(after)),
    }


# Experiments ------------------------------------------------------------------------------------


def wire(start_at: tuple[float, float], end_at: tuple[float, float], layer: int = 0) -> sch.Line:
    line = sch.Line(start=vec(*start_at), end=vec(*end_at))
    line.layer = layer  # type: ignore[assignment]
    return line


def label(kind: type[Message], text: str, at: tuple[float, float]) -> Message:
    item = kind(position=vec(*at))
    item.text.text.text = text  # type: ignore[attr-defined]
    return item


def exp_docs(s: Session, text: str) -> dict[str, Any]:
    wires = items_of(text, "wire")
    symbols = items_of(text, "symbol")
    ids = [wires[0]["uuid"], symbols[0]["uuid"]]
    result: dict[str, Any] = {"document": MessageToDict(s.doc) if s.doc else None}
    for kind in (DocumentType.DOCTYPE_SCHEMATIC, DocumentType.DOCTYPE_PCB):
        message = commands.GetOpenDocuments(type=kind)
        result[f"GetOpenDocuments {DocumentType.Name(kind)}"] = call(
            s, message, commands.GetOpenDocumentsResponse
        )
    types = [enums_pb2.KOT_SCH_LINE, enums_pb2.KOT_SCH_SYMBOL, enums_pb2.KOT_SCH_LABEL]
    by_type = commands.GetItems(header=header(s))
    by_type.types.extend(types)
    result["GetItems"] = call(s, by_type, commands.GetItemsResponse)
    by_id = commands.GetItemsById(header=header(s))
    by_id.items.extend(kiid(u) for u in ids)
    result["GetItemsById"] = call(s, by_id, commands.GetItemsResponse)
    box = commands.GetBoundingBox(header=header(s))
    box.items.extend(kiid(u) for u in ids)
    result["GetBoundingBox"] = call(s, box, commands.GetBoundingBoxResponse)
    result["GetSelection"] = call(
        s, commands.GetSelection(header=header(s)), commands.SelectionResponse
    )
    result["GetTitleBlockInfo"] = call(
        s, commands.GetTitleBlockInfo(document=document(s)), base_types_pb2.TitleBlockInfo
    )
    result["SaveDocumentToString"] = call(
        s, commands.SaveDocumentToString(document=document(s)), commands.SavedDocumentResponse
    )
    result["RunAction zoomFitScreen"] = call(
        s, commands.RunAction(action="common.Control.zoomFitScreen"), commands.RunActionResponse
    )
    result["GetVersion"] = call(s, base.GetVersion(), base.GetVersionResponse)
    result["Ping"] = call(s, base.Ping())
    return result


def exp_create(s: Session, text: str) -> dict[str, Any]:
    layers = dict(sch.SchematicLayer.items())
    result: dict[str, Any] = {"schematic_layers": layers}
    tries: dict[str, Message] = {
        "wire": wire((50.8, 50.8), (76.2, 50.8), layers.get("SL_WIRE", 1)),
        "bus": wire((50.8, 55.88), (76.2, 55.88), layers.get("SL_BUS", 2)),
        "graphic line": wire((50.8, 60.96), (76.2, 60.96), layers.get("SL_NOTES", 3)),
        "local label": label(sch.LocalLabel, "PROBE_LOCAL", (50.8, 50.8)),
        "global label": label(sch.GlobalLabel, "PROBE_GLOBAL", (76.2, 50.8)),
        "hierarchical label": label(sch.HierarchicalLabel, "PROBE_HIER", (50.8, 66.04)),
        "directive label": label(sch.DirectiveLabel, "PROBE_DIRECTIVE", (50.8, 71.12)),
        "board track": board_types_pb2.Track(start=vec(1, 1), end=vec(2, 2)),
    }
    for name, item in tries.items():
        result[name] = create(s, item)
    junction = any_pb2.Any(type_url="type.googleapis.com/kiapi.schematic.types.Junction")
    message = commands.CreateItems(header=header(s))
    message.items.append(junction)
    result["junction (type URL only)"] = call(s, message, commands.CreateItemsResponse)
    result["wire and label together"] = create(s, tries["wire"], tries["local label"])
    root = re.search(r'\(uuid "([^"]+)"\)', text)
    containers = {
        "root sheet": root.group(1) if root else "",
        "a symbol": items_of(text, "symbol")[0]["uuid"],
        "a wire": items_of(text, "wire")[0]["uuid"],
        "a label": items_of(text, "label")[0]["uuid"],
        "nil": "00000000-0000-0000-0000-000000000000",
    }
    for name, container in containers.items():
        message = commands.CreateItems(header=header(s))
        message.header.container.value = container
        message.items.append(packed(tries["wire"]))
        result[f"wire, container {name}"] = call(s, message, commands.CreateItemsResponse)
    return result


def exp_update(s: Session, text: str) -> dict[str, Any]:
    first = items_of(text, "wire")[0]
    lab = items_of(text, "label")[0]
    moved = wire((first["at"][0] + 2.54, first["at"][1]), (first["at"][0] + 2.54, 40.0), 1)
    moved.id.value = first["uuid"]
    renamed = label(sch.LocalLabel, "RENAMED", lab["at"])
    renamed.id.value = lab["uuid"]  # type: ignore[attr-defined]
    result = {}
    for name, item in (("wire moved", moved), ("label renamed", renamed)):
        message = commands.UpdateItems(header=header(s))
        message.items.append(packed(item))
        result[name] = call(s, message, commands.UpdateItemsResponse)
    result["wire still where it was"] = hit(s, first["uuid"], first["at"])
    return result


def exp_hit_test(s: Session, text: str) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for kind in ("wire", "label", "symbol"):
        for item in items_of(text, kind)[:2]:
            result[f"{kind} {item['head']} at its point"] = hit(s, item["uuid"], item["at"])
            result[f"{kind} {item['head']} far away"] = hit(s, item["uuid"], (5.0, 5.0))
    pin = re.search(r'\(pin "1"\s+\(uuid "([^"]+)"\)', text)
    field = items_of(text, "symbol")[0]
    if pin:
        result["symbol pin (instance pin uuid)"] = hit(s, pin.group(1), field["at"])
    result["unknown uuid"] = hit(s, str(uuid.uuid4()), (5.0, 5.0))
    root = re.search(r'\(uuid "([^"]+)"\)', text)
    if root:
        result["root sheet uuid"] = hit(s, root.group(1), (5.0, 5.0))
        first = items_of(text, "wire")[0]
        for name, path in (("root", [root.group(1)]), ("empty", [])):
            result[f"wire at its point, sheet path {name}"] = hit(
                s, first["uuid"], first["at"], path
            )
        holder = base_types_pb2.DocumentSpecifier(type=DocumentType.DOCTYPE_SCHEMATIC)
        holder.project.name = "divider"
        holder.project.path = str(s.sandbox.project_dir)
        holder.sheet_path.path.add(value=root.group(1))
        message = commands.HitTest(id=kiid(first["uuid"]), position=vec(*first["at"]))
        message.header.document.CopyFrom(holder)
        result["wire, specifier with project and root path"] = call(
            s, message, commands.HitTestResponse
        )
    return result


def exp_delete(s: Session, text: str) -> dict[str, Any]:
    wires, symbols = items_of(text, "wire"), items_of(text, "symbol")
    result: dict[str, Any] = {"wire before": hit(s, wires[0]["uuid"], wires[0]["at"])}
    before = snapshot(s.sandbox.project_dir)
    result["delete wire"] = delete(s, wires[0]["uuid"])
    result["wire after"] = hit(s, wires[0]["uuid"], wires[0]["at"])
    result["delete symbol"] = delete(s, symbols[-1]["uuid"])
    result["symbol after"] = hit(s, symbols[-1]["uuid"], symbols[-1]["at"])
    result["delete unknown"] = delete(s, str(uuid.uuid4()))
    result["delete same wire again"] = delete(s, wires[0]["uuid"])
    time.sleep(12)  # past the 5 s autosave interval and the local-history debounce
    after = snapshot(s.sandbox.project_dir)
    result["files after 12 s"] = changed(before, after)
    saved = s.file(s.sandbox.board.name).read_text("utf-8")
    result["deleted wire still in the saved file"] = wires[0]["uuid"] in saved
    for name in result["files after 12 s"]["new"]:
        path = s.file(name)
        if path.suffix == ".kicad_sch" or "autosave" in name:
            body = path.read_text("utf-8", "replace")
            result[f"{name}: has deleted wire"] = wires[0]["uuid"] in body
    return result


def exp_commit(s: Session, text: str) -> dict[str, Any]:
    wires, labels = items_of(text, "wire"), items_of(text, "label")
    result: dict[str, Any] = {}
    reply, commit = begin(s)
    result["begin"] = reply
    result["begin again (second commit)"] = begin(s)[0]
    result["delete wire 1 in commit"] = delete(s, wires[1]["uuid"])
    result["wire 1 inside commit"] = hit(s, wires[1]["uuid"], wires[1]["at"])
    result["drop"] = end(s, commit, commands.CommitAction.Value("CMA_DROP"))
    result["wire 1 after drop"] = hit(s, wires[1]["uuid"], wires[1]["at"])
    reply, commit = begin(s)
    result["begin 2"] = reply
    result["delete wire 2 in commit"] = delete(s, wires[2]["uuid"])
    result["delete label 1 in commit"] = delete(s, labels[1]["uuid"])
    result["commit"] = end(s, commit, commands.CommitAction.Value("CMA_COMMIT"), "probe delete")
    result["wire 2 after commit"] = hit(s, wires[2]["uuid"], wires[2]["at"])
    result["label 1 after commit"] = hit(s, labels[1]["uuid"], labels[1]["at"])
    result["end unknown commit"] = end(
        s, str(uuid.uuid4()), commands.CommitAction.Value("CMA_COMMIT")
    )
    result["end with no id"] = end(s, None, commands.CommitAction.Value("CMA_COMMIT"))
    result["undo action"] = call(
        s, commands.RunAction(action="common.Interactive.undo"), commands.RunActionResponse
    )
    result["wire 2 after undo action"] = hit(s, wires[2]["uuid"], wires[2]["at"])
    return result


def exp_hierarchy(s: Session, text: str, ids: dict[str, str]) -> dict[str, Any]:
    at = (50.8, 50.8)
    sub = [ids["root"], ids["sheet"]]
    result: dict[str, Any] = {"ids": ids}
    result["sheet symbol on root"] = hit(s, ids["sheet"], (152.4, 50.8))
    result["child wire, no sheet path"] = hit(s, ids["wire"], at)
    result["child wire, path root+sheet"] = hit(s, ids["wire"], at, sub)
    result["child wire, path sheet only"] = hit(s, ids["wire"], at, [ids["sheet"]])
    result["root wire, path root+sheet"] = hit(
        s, items_of(text, "wire")[0]["uuid"], items_of(text, "wire")[0]["at"], sub
    )
    for name, container in (("sheet symbol", ids["sheet"]), ("child wire", ids["wire"])):
        message = commands.CreateItems(header=header(s, sub))
        message.header.container.value = container
        message.items.append(packed(wire((10, 10), (20, 10), 1)))
        result[f"create wire, container {name}"] = call(s, message, commands.CreateItemsResponse)
    result["create wire on child (path)"] = create(s, wire((10, 10), (20, 10), 1), sheet=sub)
    result["delete child label, no path"] = delete(s, ids["label"])
    result["child label after"] = hit(s, ids["label"], at, sub)
    result["delete child wire, path"] = delete(s, ids["wire"], sheet=sub)
    result["child wire after"] = hit(s, ids["wire"], at, sub)
    result["delete sheet symbol"] = delete(s, ids["sheet"])
    result["sheet symbol after"] = hit(s, ids["sheet"], (152.4, 50.8))
    return result


def exp_manager(s: Session, fixture: FixtureProject) -> dict[str, Any]:
    result: dict[str, Any] = {"schematic document seen": MessageToDict(s.doc) if s.doc else None}
    for kind in (DocumentType.DOCTYPE_SCHEMATIC, DocumentType.DOCTYPE_PCB):
        message = commands.GetOpenDocuments(type=kind)
        result[f"GetOpenDocuments {DocumentType.Name(kind)}"] = call(
            s, message, commands.GetOpenDocumentsResponse
        )
    result["GetVersion"] = call(s, base.GetVersion(), base.GetVersionResponse)
    result["Ping"] = call(s, base.Ping())
    forward = annotation.UpdateBoardFromSchematic()
    forward.board.type = DocumentType.DOCTYPE_PCB
    forward.board.board_filename = fixture.board.name
    forward.schematic.type = DocumentType.DOCTYPE_SCHEMATIC
    forward.settings.dry_run = True
    result["UpdateBoardFromSchematic (dry run)"] = call(
        s, forward, annotation.ForwardAnnotationResponse
    )
    for action in ("kicad.Control.editSchematic", "kicad.Control.editPCB"):
        result[f"RunAction {action}"] = call(
            s, commands.RunAction(action=action), commands.RunActionResponse
        )
    return result


def run(name: str, body: Callable[[], dict[str, Any]]) -> None:
    if chosen and name not in chosen:
        return
    print(f"-- {name}", flush=True)
    try:
        out["experiments"][name] = body()
    except Exception:  # noqa: BLE001
        out["experiments"][name] = {"crashed": traceback.format_exc()[-1500:]}
    dump()


def in_editor(work: Callable[[Session, str], dict[str, Any]]) -> Callable[[], dict[str, Any]]:
    def body() -> dict[str, Any]:
        fixture = divider(Path(tempfile.mkdtemp(prefix="okm-p5-")))
        s = start(fixture)
        try:
            text = s.file(fixture.schematic.name).read_text("utf-8")
            result = work(s, text)
            time.sleep(2)
            process = s.sandbox._process
            code = process.poll() if process is not None else None
            result["editor exit code (None: still running)"] = code
            return result
        finally:
            s.sandbox.stop()

    return body


def hierarchy() -> dict[str, Any]:
    fixture = divider(Path(tempfile.mkdtemp(prefix="okm-p5-")))
    ids = with_subsheet(fixture)
    s = start(fixture)
    try:
        return exp_hierarchy(s, s.file(fixture.schematic.name).read_text("utf-8"), ids)
    finally:
        s.sandbox.stop()


def manager() -> dict[str, Any]:
    fixture = divider(Path(tempfile.mkdtemp(prefix="okm-p5-")))
    s = start(fixture, "kicad", fixture.project)
    try:
        return exp_manager(s, fixture)
    finally:
        s.sandbox.stop()


def main() -> None:
    run("docs", in_editor(exp_docs))
    run("create", in_editor(exp_create))
    run("update", in_editor(exp_update))
    run("hit_test", in_editor(exp_hit_test))
    run("delete", in_editor(exp_delete))
    run("commit", in_editor(exp_commit))
    run("hierarchy", hierarchy)
    run("manager", manager)
    dump()


if __name__ == "__main__":
    main()
