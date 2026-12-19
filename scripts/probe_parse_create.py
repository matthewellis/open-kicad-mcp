# SPDX-License-Identifier: Apache-2.0
"""How KiCad's PCB editor handles ``ParseAndCreateItemsFromString`` (IPC plan, Phase 1, probe P1).

Questions, each answered on a private, sandboxed KiCad with a throwaway copy of the divider
fixture (never the user's KiCad):

1. Does the command join a ``BeginCommit`` / ``EndCommit`` pair? Checked three ways: are its
   items visible before the commit ends, does dropping the commit remove them, and does one
   undo (``common.Interactive.undo``, which opens no dialog) remove everything in the commit.
2. Does it keep the UUIDs given in the text, and what does it return?
3. Which item kinds does it accept (point, table, hatched zone, footprints with each child
   kind), and does the editor's board (``SaveDocumentToString``) and ``GetItems`` carry them
   back faithfully?
4. Does ``SaveDocument`` write them as created?
5. What does a malformed string do: error, partial create, or hang?

The strings are built with the server's own writers (``BoardEdit.create``, ``build_table``,
``instantiate``), so they are what the server would send. A command that times out restarts
the sandbox. Usage, from the repository root:

    OKM_TEST_SANDBOX=1 uv run python scripts/probe_parse_create.py . 10.0.6 out.json

(arguments: repository, KiCad version prefix, output file)

Measured 2026-12-19 on 10.0.6 and 9.0.6: the command checks the document it names, then answers
an empty ``CreateItemsResponse`` (status ``IRS_UNKNOWN``, no items) for every string, KiCad's
own ``SaveSelectionToString`` output included, and creates nothing. Rerun on newer releases.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import traceback
from collections import Counter
from collections.abc import Callable, Sequence
from functools import partial
from pathlib import Path
from typing import Any

sys.path.insert(0, sys.argv[1])
from kipy import KiCad
from kipy.board import Board
from kipy.proto.common.commands import editor_commands_pb2 as ed
from kipy.proto.common.types import DocumentType, enums_pb2
from kipy.util.proto import unpack_any

from open_kicad_mcp.handles import live_revision
from open_kicad_mcp.kicad.board import access, annotations, routing  # noqa: F401 - kinds
from open_kicad_mcp.kicad.board.access import BoardEdit
from open_kicad_mcp.kicad.board.footprints import instantiate
from open_kicad_mcp.kicad.board.model import BoardDoc
from open_kicad_mcp.kicad.board.tables import Look, build_table
from open_kicad_mcp.kicad.documents import new_uuid
from open_kicad_mcp.kicad.sandbox import KiCadSandbox, find_sandbox_installs
from open_kicad_mcp.kicad.schematic.tables import Merge, Table
from open_kicad_mcp.kicad.sexpr import Document, Node, parse
from tests.fixtures.generator import write_divider_project

if os.environ.get("OKM_TEST_SANDBOX") != "1":
    raise SystemExit("set OKM_TEST_SANDBOX=1")
prefix, out_path = sys.argv[2], Path(sys.argv[3])
install = next(i for i in find_sandbox_installs() if i.version.startswith(prefix))
out: dict[str, Any] = {"kicad": install.version, "results": {}}
results: dict[str, Any] = out["results"]
UNDO = "common.Interactive.undo"
KOT = enums_pb2.KiCadObjectType


def dump() -> None:
    out_path.write_text(json.dumps(out, indent=1, default=str))


# Sandbox ------------------------------------------------------------------------------------------


class Session:
    def __init__(self) -> None:
        src = Path(tempfile.mkdtemp(prefix="okm-p1-src-"))
        fixture = write_divider_project(src / "divider", major=int(install.version.split(".")[0]))
        self.sb = KiCadSandbox(install, fixture.board, start_timeout_s=90).start()
        self.kicad = KiCad(socket_path=self.sb.endpoint, kicad_token="", timeout_ms=10000)
        started = time.monotonic()
        while time.monotonic() - started < 90:
            try:
                docs = self.kicad.get_open_documents(DocumentType.DOCTYPE_PCB)
                if docs:
                    self.doc = docs[0]
                    self.board = Board(self.kicad._client, self.doc)
                    return
            except Exception:  # noqa: BLE001, S110 - not ready yet
                pass
            time.sleep(2)
        raise RuntimeError("editor never listed its board")

    def stop(self) -> None:
        self.sb.stop()


S: Session = Session()


def restart() -> None:
    global S  # noqa: PLW0603
    S.stop()
    S = Session()


# Commands -----------------------------------------------------------------------------------------


def parse_create(text: str) -> dict[str, Any]:
    """Send the command; report the overall status and each created item's type and id."""
    request = ed.ParseAndCreateItemsFromString()
    request.document.CopyFrom(S.doc)
    request.contents = text
    reply = S.kicad._client.send(request, ed.CreateItemsResponse)
    created = []
    for result in reply.created_items:
        entry: dict[str, Any] = {
            "status": ed.ItemStatusCode.Name(result.status.code),
            "error": result.status.error_message,
            "type": result.item.TypeName(),
        }
        try:
            entry["id"] = unpack_any(result.item).id.value  # pyright: ignore[reportAttributeAccessIssue]
        except Exception as exc:  # noqa: BLE001
            entry["id"] = f"unreadable: {exc}"
        created.append(entry)
    return {"status": enums_name(reply.status), "created": created}


def enums_name(status: int) -> str:
    from kipy.proto.common.types.base_types_pb2 import ItemRequestStatus

    return ItemRequestStatus.Name(status)  # pyright: ignore[reportArgumentType]


def snapshot() -> Node:
    return parse(S.board.get_as_string()).root


def by_id(root: Node, uuid: str) -> Node | None:
    return next((n for n in root.nodes() if n.value_of("uuid") == uuid), None)


def top_ids(root: Node) -> set[str]:
    return {u for n in root.nodes() if (u := n.value_of("uuid"))}


def undo() -> str:
    reply = S.kicad.run_action(UNDO)
    return ed.RunActionStatus.Name(reply.status)


def settle(check: Callable[[], bool], seconds: float = 3) -> bool:
    """RunAction is only queued; wait a little for its effect."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.2)
    return check()


# S-expressions ------------------------------------------------------------------------------------


def text_of(node: Node) -> str:
    return Document(node, suffix="").to_bytes().decode()


def wrap(*items: Node, version: str) -> str:
    body = "\n".join(text_of(i) for i in items)
    return (
        f'(kicad_pcb (version {version}) (generator "pcbnew") (generator_version "10.0")\n{body}\n)'
    )


def planner() -> BoardEdit:
    text = S.board.get_as_string().encode()
    return BoardEdit(BoardDoc.parse(text, live_revision), live=False)


def norm(atom: str) -> str:
    try:
        return format(round(float(atom), 4), "g")
    except ValueError:
        return atom


_NAMED = {"property", "pad", "fp_text", "unit", "variant", "model", "group", "class"}


def flatten(node: Node, path: str = "") -> list[str]:
    """One line per list: its path and its atoms. Names keep fields and pads apart."""
    name = node.head
    if name in _NAMED and node.atoms():
        name += f"[{node.atoms()[0].value if name != 'pad' else node.get(0)}]"
    here = f"{path}/{name}"
    atoms = [norm(a.value) for a in node.atoms()]
    if node.head in _NAMED:
        atoms = atoms[1:]
    lines = [f"{here} {' '.join(atoms)}".rstrip()]
    for child in node.nodes():
        lines += flatten(child, here)
    return lines


def compare(sent: Node, got: Node | None) -> dict[str, Any]:
    if got is None:
        return {"found": False}
    a, b = Counter(flatten(sent)), Counter(flatten(got))
    is_id = ("/uuid ", "/members ", "/tstamp ")
    lost = sorted(k for k in (a - b).elements() if not any(t in k for t in is_id))
    added = sorted(k for k in (b - a).elements() if not any(t in k for t in is_id))
    ids_sent = sorted(k for k in a.elements() if "/uuid " in k)
    ids_got = sorted(k for k in b.elements() if "/uuid " in k)
    return {
        "found": True,
        "lost": lost,
        "added": added,
        "child_uuids_kept": ids_sent == ids_got,
        "child_uuids_sent": len(ids_sent),
        "child_uuids_matching": len(set(ids_sent) & set(ids_got)),
    }


# Items --------------------------------------------------------------------------------------------


def line(edit: BoardEdit, y: float) -> Node:
    facts = {"start": (100.0, y), "end": (110.0, y), "layer": "F.SilkS", "width": 0.15}
    return edit.create("line", facts)


def point(edit: BoardEdit) -> Node:
    return edit.create("point", {"position": (130.0, 90.0), "size": 1.0, "layer": "F.Fab"})


def table(_: BoardEdit) -> Node:
    t = Table(
        origin=(140.0, 80.0),
        widths=[10.0, 12.0],
        heights=[4.0, 4.0, 4.0],
        texts=[["Head", ""], ["a", "b"], ["c", "d"]],
        merges=[Merge(0, 0, 1, 2)],
        header=True,
    )
    return build_table(t, Look(layer="F.SilkS"))


def zone(edit: BoardEdit) -> Node:
    hatch = {
        "orientation": 45.0,
        "width": 0.5,
        "gap": 0.8,
        "smoothing_level": 0.0,
        "smoothing_ratio": 0.0,
        "min_hole_area": 0.3,
        "border": "hatch",
    }
    facts = {
        **routing.ZONE_DEFAULTS,
        "net": "/GND",
        "layers": ["B.Cu"],
        "outline": [(95.0, 95.0), (130.0, 95.0), (130.0, 110.0), (95.0, 110.0)],
        "fill_mode": "hatch",
        "hatch": hatch,
    }
    return edit.create("zone", facts)


def gr_rect_hatched(edit: BoardEdit) -> Node:
    facts = {
        "start": (150.0, 100.0),
        "end": (160.0, 106.0),
        "layer": "F.SilkS",
        "width": 0.1,
        "fill_pattern": "hatch",
    }
    return edit.create("rect", facts)


#: A library footprint with every common child kind. ``UUID`` becomes a fresh id each time.
_BASE = """
(property "Reference" "REF**" (at 0 -3 0) (layer "F.SilkS") (uuid UUID)
  (effects (font (size 1 1) (thickness 0.15))))
(property "Value" "Probe" (at 0 3 0) (layer "F.Fab") (uuid UUID)
  (effects (font (size 1 1) (thickness 0.15))))
(property "Datasheet" "https://example.invalid/ds.pdf" (at 0 0 0) (layer "F.Fab") (hide yes)
  (uuid UUID) (effects (font (size 1 1) (thickness 0.15))))
(property "Description" "probe footprint" (at 0 0 0) (layer "F.Fab") (hide yes) (uuid UUID)
  (effects (font (size 1 1) (thickness 0.15))))
(property "MPN" "ABC-123" (at 0 4 0) (layer "F.Fab") (hide yes) (uuid UUID)
  (effects (font (size 1 1) (thickness 0.15))))
(attr smd)
(fp_text user "%R" (at 0 0 0) (layer "F.Fab") (uuid UUID)
  (effects (font (size 0.8 0.8) (thickness 0.12))))
(fp_text user "hidden note" (at 0 1 0) (layer "F.Fab") (hide yes) (uuid UUID)
  (effects (font (size 0.8 0.8) (thickness 0.12))))
(fp_line (start -2 -1.5) (end 2 -1.5) (stroke (width 0.12) (type solid)) (layer "F.SilkS")
  (uuid UUID))
(fp_line (start -2 1.5) (end 2 1.5) (stroke (width 0.1) (type solid)) (layer "F.Fab")
  (uuid UUID))
(fp_line (start -2 0) (end 2 0) (stroke (width 0.1) (type solid)) (layer "B.SilkS") (uuid UUID))
(fp_rect (start -2.5 -2) (end 2.5 2) (stroke (width 0.05) (type solid)) (fill no)
  (layer "F.CrtYd") (uuid UUID))
(fp_circle (center 0 0) (end 0.5 0) (stroke (width 0.1) (type dash)) (fill no)
  (layer "Dwgs.User") (uuid UUID))
(pad "1" smd roundrect (at -1 0) (size 1 1.4) (layers "F.Cu" "F.Mask" "F.Paste")
  (roundrect_rratio 0.25) (uuid UUID))
(pad "2" thru_hole oval (at 1 0) (size 1.2 1.6) (drill 0.6) (layers "*.Cu" "*.Mask") (uuid UUID))
(pad "" np_thru_hole circle (at 0 1.8) (size 0.8 0.8) (drill 0.8) (layers "*.Cu" "*.Mask")
  (uuid UUID))
(model "${KICAD10_3DMODEL_DIR}/Resistor_SMD.3dshapes/R_0805_2012Metric.step"
  (offset (xyz 0.1 0.2 0.3)) (scale (xyz 1 1 1)) (rotate (xyz 0 0 90)))
"""

#: One extra child kind per footprint, so that one refusal does not hide the others.
_EXTRAS = {
    "group": """
(fp_line (start -1 -1) (end 1 -1) (stroke (width 0.1) (type solid)) (layer "F.Fab") (uuid "M1"))
(fp_line (start -1 1) (end 1 1) (stroke (width 0.1) (type solid)) (layer "F.Fab") (uuid "M2"))
(group "pair" (uuid UUID) (members "M1" "M2"))""",
    "units": '(units (unit (name "A") (pins "1")) (unit (name "B") (pins "2")))',
    "variant": '(variant (name "Lite") (dnp yes) (exclude_from_bom yes))',
    "component_class": '(component_classes (class "Power"))',
    "point": '(point (at 0.5 0.5) (size 0.5) (layer "F.Fab") (uuid UUID))',
    "hatched_shape": """(fp_rect (start -1 -1) (end 1 1) (stroke (width 0.1) (type solid))
  (fill hatch) (layer "F.SilkS") (uuid UUID))""",
    "pad_fab_property": """(pad "3" smd rect (at 0 -1.8) (size 0.6 0.6) (property pad_prop_heatsink)
  (layers "F.Cu" "F.Mask") (uuid UUID))""",
    "text_box": """(fp_text_box "box" (start -1 -1) (end 1 0) (margins 0.1 0.1 0.1 0.1)
  (layer "F.Fab") (uuid UUID) (effects (font (size 0.5 0.5) (thickness 0.08)))
  (border yes) (stroke (width 0.1) (type solid)))""",
    "default_stroke": """(fp_line (start -2 2.2) (end 2 2.2) (stroke (width 0.1) (type default))
  (layer "F.Fab") (uuid UUID))""",
}


def _ids(text: str) -> str:
    for member in ('"M1"', '"M2"'):  # a group's members name these ids
        text = text.replace(member, f'"{new_uuid()}"')
    while "UUID" in text:
        text = text.replace("UUID", f'"{new_uuid()}"', 1)
    return text


def footprint(edit: BoardEdit, extra: list[str], x: float) -> Node:
    body = _ids("\n".join([_BASE, *extra]))
    library = parse(
        f'(footprint "Probe" (version 20260206) (generator "probe") (layer "F.Cu")\n{body}\n'
        "(embedded_fonts no))"
    ).root
    node, _ = instantiate(library, edit, lib_id="Probe:Probe", reference="U9", at=(x, 120.0))
    return node


# Experiments --------------------------------------------------------------------------------------


def version_of() -> str:
    return snapshot().value_of("version") or "20260206"


def run(name: str, step: Callable[[], Any]) -> None:
    started = time.monotonic()
    try:
        value = step()
        results[name] = {"ok": True, "value": value}
    except Exception as exc:  # noqa: BLE001
        text = str(exc).replace("\n", " ")[:400]
        results[name] = {"ok": False, "error": f"{type(exc).__name__}: {text}"}
        if "timed out" in text.lower() or "timeout" in text.lower():
            results[name]["restarted"] = True
            restart()
        else:
            results[name]["trace"] = traceback.format_exc()[-800:]
    results[name]["seconds"] = round(time.monotonic() - started, 2)
    print(name, json.dumps(results[name], default=str)[:300], flush=True)
    dump()


def e_container() -> dict[str, Any]:
    """Which wrapping it parses: a bare item, or a board holding it."""
    found: dict[str, Any] = {}
    edit = planner()
    for label, make in (
        ("bare_item", text_of),
        ("kicad_pcb_wrapped", lambda n: wrap(n, version=version_of())),
        ("kicad_pcb_minimal", lambda n: f"(kicad_pcb {text_of(n)})"),
    ):
        node = line(edit, 80.0 + len(found))
        sent = node.value_of("uuid") or ""
        try:
            reply = parse_create(make(node))
        except Exception as exc:  # noqa: BLE001
            found[label] = {"error": str(exc)[:300]}
            continue
        root = snapshot()
        found[label] = {
            "reply": reply,
            "sent_uuid": sent,
            "same_uuid_on_board": by_id(root, sent) is not None,
            "lines_now": len(list(root.find_all("gr_line"))),
        }
    return found


def e_own_format() -> dict[str, Any]:
    """KiCad's own copy format: SaveSelectionToString of a track and of a footprint, sent back."""
    found: dict[str, Any] = {}
    picks = (("track", S.board.get_tracks()[0]), ("footprint", S.board.get_footprints()[0]))
    for label, item in picks:
        S.board.clear_selection()
        S.board.add_to_selection(item)
        text = S.board.get_selection_as_string()
        S.board.clear_selection()
        before = len(list(snapshot().nodes()))
        reply = parse_create(text)
        time.sleep(2)  # in case the editor creates them later, as a paste would
        found[label] = {
            "sent_head": text.lstrip()[:40],
            "reply": reply,
            "top_level_items_before": before,
            "top_level_items_after_2s": len(list(snapshot().nodes())),
            "selection_after": len(S.board.get_selection()),
        }
    whole = S.board.get_as_string()
    before = len(list(snapshot().nodes()))
    found["whole_board"] = {
        "reply": parse_create(whole),
        "top_level_items_before": before,
        "top_level_items_after": len(list(snapshot().nodes())),
    }
    return found


def e_document() -> dict[str, Any]:
    """Whether the command looks at the document it names at all."""
    found: dict[str, Any] = {}
    line_text = wrap(line(planner(), 40.0), version=version_of())
    for label, fill in (
        ("no_document", lambda r: None),
        ("wrong_board_name", lambda r: setattr(r.document, "board_filename", "nope.kicad_pcb")),
        ("schematic_type", lambda r: setattr(r.document, "type", DocumentType.DOCTYPE_SCHEMATIC)),
    ):
        request = ed.ParseAndCreateItemsFromString()
        request.document.CopyFrom(S.doc)
        if label == "no_document":
            request.ClearField("document")
        fill(request)
        request.contents = line_text
        try:
            reply = S.kicad._client.send(request, ed.CreateItemsResponse)
            found[label] = {"answer": "AS_OK", "items": len(reply.created_items)}
        except Exception as exc:  # noqa: BLE001
            found[label] = {"error": str(exc)[:200]}
    return found


def e_uuids() -> dict[str, Any]:
    edit = planner()
    node = line(edit, 70.0)
    sent = node.value_of("uuid") or ""
    reply = parse_create(wrap(node, version=version_of()))
    root = snapshot()
    returned = [c["id"] for c in reply["created"]]
    second = parse_create(wrap(node, version=version_of()))  # the same text again
    root2 = snapshot()
    return {
        "sent": sent,
        "reply": reply,
        "returned_ids_on_board": [by_id(root, r) is not None for r in returned],
        "sent_uuid_on_board": by_id(root, sent) is not None,
        "same_text_again": second,
        "copies_of_sent_uuid_after_repeat": sum(
            1 for n in root2.nodes() if n.value_of("uuid") == sent
        ),
    }


def e_commit() -> dict[str, Any]:
    """CreateItems + ParseAndCreate in one commit; visible before the end? one undo step?"""
    from kipy.board_types import BoardSegment
    from kipy.geometry import Vector2
    from kipy.proto.board.board_types_pb2 import BoardLayer

    found: dict[str, Any] = {}
    edit = planner()
    # a: push, then one undo
    base = top_ids(snapshot())
    commit = S.board.begin_commit()
    seg = BoardSegment()
    seg.start, seg.end = Vector2.from_xy_mm(100, 60), Vector2.from_xy_mm(110, 60)
    seg.layer = BoardLayer.BL_F_SilkS
    made = S.board.create_items(seg)
    reply = parse_create(wrap(line(edit, 62.0), version=version_of()))
    inside = top_ids(snapshot()) - base
    S.board.push_commit(commit, "probe commit")
    after_push = top_ids(snapshot()) - base
    found["push"] = {
        "create_items_ids": [m.id.value for m in made],  # pyright: ignore[reportAttributeAccessIssue]
        "parse_reply": reply,
        "new_ids_visible_before_push": sorted(inside),
        "new_ids_after_push": sorted(after_push),
    }
    status = undo()
    settle(lambda: not (top_ids(snapshot()) - base))
    left = top_ids(snapshot()) - base
    found["undo_once"] = {"status": status, "new_ids_left": sorted(left)}
    if left:  # a second undo would show whether they were two steps
        status2 = undo()
        settle(lambda: not (top_ids(snapshot()) - base))
        found["undo_twice"] = {"status": status2, "left": sorted(top_ids(snapshot()) - base)}

    # b: drop the commit
    base = top_ids(snapshot())
    commit = S.board.begin_commit()
    reply = parse_create(wrap(line(edit, 64.0), version=version_of()))
    S.board.drop_commit(commit)
    found["drop"] = {"parse_reply": reply, "left_after_drop": sorted(top_ids(snapshot()) - base)}
    if found["drop"]["left_after_drop"]:  # clean up through undo
        undo()
        settle(lambda: not (top_ids(snapshot()) - base))

    # c: no commit: does it make its own undo step?
    base = top_ids(snapshot())
    reply = parse_create(wrap(line(edit, 66.0), version=version_of()))
    made_ids = sorted(top_ids(snapshot()) - base)
    status = undo()
    settle(lambda: not (top_ids(snapshot()) - base))
    found["no_commit"] = {
        "parse_reply": reply,
        "made": made_ids,
        "undo_status": status,
        "left_after_undo": sorted(top_ids(snapshot()) - base),
    }

    # d: two ParseAndCreate calls plus an update and a delete in one commit, one undo
    base_root = snapshot()
    base = top_ids(base_root)
    victim = next(n for n in base_root.find_all("segment"))
    victim_id = victim.value_of("uuid") or ""
    commit = S.board.begin_commit()
    r1 = parse_create(wrap(line(edit, 68.0), version=version_of()))
    r2 = parse_create(wrap(point(edit), version=version_of()))
    from kipy.proto.common.types.base_types_pb2 import KIID

    kiid = KIID()
    kiid.value = victim_id
    S.board.remove_items_by_id([kiid])
    S.board.push_commit(commit, "probe commit d")
    root = snapshot()
    found["mixed"] = {
        "replies": [r1, r2],
        "new_after_push": sorted(top_ids(root) - base),
        "victim_deleted": by_id(root, victim_id) is None,
    }
    status = undo()
    settle(lambda: top_ids(snapshot()) == base)
    root = snapshot()
    found["mixed"]["undo_status"] = status
    found["mixed"]["after_one_undo_equals_before"] = top_ids(root) == base
    found["mixed"]["left"] = sorted(top_ids(root) - base)
    found["mixed"]["victim_back"] = by_id(root, victim_id) is not None
    return found


created_for_save: dict[str, tuple[Node, str]] = {}


def e_kind(name: str, make: Callable[[BoardEdit], Node], types: Sequence[int]) -> Callable[[], Any]:
    def step() -> dict[str, Any]:
        edit = planner()
        node = make(edit)
        sent = node.value_of("uuid") or ""
        base = top_ids(snapshot())
        commit = S.board.begin_commit()
        try:
            reply = parse_create(wrap(node, version=version_of()))
        except Exception:
            S.board.drop_commit(commit)
            raise
        S.board.push_commit(commit, f"probe {name}")
        root = snapshot()
        new = sorted(top_ids(root) - base)
        got = by_id(root, sent)
        if got is None and reply["created"]:
            got = by_id(root, reply["created"][0]["id"])
        if got is None and len(new) == 1:
            got = by_id(root, new[0])
        found: dict[str, Any] = {
            "reply": reply,
            "sent_uuid": sent,
            "uuid_kept": by_id(root, sent) is not None,
            "new_top_level_ids": len(new),
            "readback": compare(node, got),
            "sent_text": text_of(node)[:6000],
        }
        if got is not None:
            created_for_save[name] = (node, got.value_of("uuid") or "")
            found["got_text"] = text_of(got)[:6000]
        if types:
            try:
                items = S.board.get_items(types)  # pyright: ignore[reportArgumentType]
                ids = [i.id.value for i in items]  # pyright: ignore[reportAttributeAccessIssue]
                key = got.value_of("uuid") if got is not None else sent
                found["get_items"] = {"count": len(ids), "contains_item": key in ids}
            except Exception as exc:  # noqa: BLE001
                found["get_items"] = {"error": str(exc)[:200]}
        return found

    return step


def e_save() -> dict[str, Any]:
    """Save, then compare each item in the file with what was sent and with the editor's copy."""
    editor = snapshot()
    S.board.save()
    root = parse(S.sb.board.read_text()).root
    found: dict[str, Any] = {}
    for name, (node, uuid) in created_for_save.items():
        saved = by_id(root, uuid)
        live = by_id(editor, uuid)
        found[name] = {
            "in_file": saved is not None,
            "vs_sent": compare(node, saved),
            "vs_editor": compare(live, saved) if live is not None else None,
        }
    return found


def e_malformed() -> dict[str, Any]:
    found: dict[str, Any] = {}
    edit = planner()
    good = text_of(line(edit, 50.0))
    good2 = text_of(line(edit, 52.0))
    v = version_of()
    bogus = '(gr_line (start 0 0) (end 1 1) (bogus 1) (layer "F.SilkS"))'
    nope = '(gr_line (start 0 0) (end 1 1) (layer "Nope.Cu") (width 0.1))'
    cases = {
        "unbalanced": f"(kicad_pcb (version {v}) {good}",
        "garbage": "this is not an s-expression",
        "empty": "",
        "unknown_token_in_item": f"(kicad_pcb (version {v}) {bogus})",
        "good_then_bad_item": f"(kicad_pcb (version {v}) {good} (gr_line (start 0 0) (end oops)))",
        "good_then_trailing_garbage": f"(kicad_pcb (version {v}) {good2}) trailing junk ((",
        "unknown_layer": f"(kicad_pcb (version {v}) {nope})",
    }
    for label, text in cases.items():
        base = top_ids(snapshot())
        started = time.monotonic()
        try:
            reply: Any = parse_create(text)
        except Exception as exc:  # noqa: BLE001
            reply = {"error": str(exc).replace("\n", " ")[:300]}
            if "timed out" in str(exc).lower():
                reply["restarted"] = True
                restart()
                found[label] = {"reply": reply}
                continue
        found[label] = {
            "reply": reply,
            "seconds": round(time.monotonic() - started, 2),
            "new_items": len(top_ids(snapshot()) - base),
        }
    return found


try:
    run("container", e_container)
    run("own_format", e_own_format)
    run("document", e_document)
    run("uuids", e_uuids)
    run("commit", e_commit)
    shape, zone_t, fp = [KOT.KOT_PCB_SHAPE], [KOT.KOT_PCB_ZONE], [KOT.KOT_PCB_FOOTPRINT]
    run("kind.point", e_kind("point", point, [KOT.KOT_PCB_POINT]))
    run("kind.table", e_kind("table", table, [KOT.KOT_PCB_TABLE]))
    run("kind.zone_hatched", e_kind("zone_hatched", zone, zone_t))
    run("kind.gr_rect_hatched", e_kind("gr_rect_hatched", gr_rect_hatched, shape))
    run("kind.footprint_base", e_kind("footprint_base", lambda e: footprint(e, [], 100.0), fp))
    for i, (extra, text) in enumerate(_EXTRAS.items()):
        x = 110.0 + 10 * i
        make = partial(footprint, extra=[text], x=x)
        run(f"kind.footprint+{extra}", e_kind(f"footprint+{extra}", make, fp))
    make = partial(footprint, extra=list(_EXTRAS.values()), x=100.0)
    run("kind.footprint_all", e_kind("footprint_all", make, fp))
    run("save", e_save)
    run("malformed", e_malformed)
finally:
    S.stop()
    dump()
