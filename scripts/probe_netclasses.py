# SPDX-License-Identifier: Apache-2.0
"""What ``SetNetClasses`` does to a board open in KiCad, measured on a sandboxed KiCad.

Questions (docs/ipc-plan.md, Phase 2, row "Net classes"):
1. which message shape changes an existing class and leaves every other class as it was
   (merge or replace mode; type implicit as KiCad reports it, or explicit);
2. whether each field the net-class tools set reads back as sent: clearance, track width,
   via and microvia sizes, diff pair width, gap and via gap, PCB colour, tuning profile,
   schematic wire and bus width, colour and line style, priority; and whether a field can be
   cleared again;
3. whether anything in the message assigns nets to a class (``constituents``);
4. whether KiCad writes the ``.kicad_pro`` on its own, whether a save afterwards works and keeps
   what the message cannot carry (patterns, net colours, schematic assignments, tuning
   profiles), and whether KiCad stays responsive;
5. whether ``common.Interactive.undo`` takes a class change back.

Only a KiCad this script starts through ``KiCadSandbox`` (private config folder and socket) is
used, on a throwaway project in a temporary folder.

Usage, from the repository root:
    OKM_TEST_SANDBOX=1 uv run python scripts/probe_netclasses.py . 10.0.9 out.json
(arguments: repository, KiCad version prefix, output file). Set ``OKM_SANDBOX_EXTRA_KICAD`` to
reach a KiCad kept outside the usual install folders.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
import tempfile
import time
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import Any

sys.path.insert(0, sys.argv[1])
from google.protobuf.empty_pb2 import Empty
from google.protobuf.json_format import MessageToDict
from kipy import KiCad
from kipy.board import Board
from kipy.proto.board import board_commands_pb2 as board_commands
from kipy.proto.board import board_types_pb2
from kipy.proto.common.commands import editor_commands_pb2 as editor
from kipy.proto.common.commands import project_commands_pb2 as pc
from kipy.proto.common.types import DocumentType, base_types_pb2, enums_pb2
from kipy.proto.common.types import project_settings_pb2 as ps

from open_kicad_mcp.kicad.sandbox import KiCadSandbox, find_sandbox_installs
from tests.helpers import Tools
from tests.tools.routing.test_tuning_profiles import HS50, four_layers

prefix, out_path = sys.argv[2], Path(sys.argv[3])
install = next(i for i in find_sandbox_installs() if i.version.startswith(prefix))
out: dict[str, Any] = {"kicad": install.version, "steps": {}}


def dump() -> None:
    out_path.write_text(json.dumps(out, indent=1, default=str))


folder = Path(tempfile.mkdtemp(prefix="okm-probe-nc-"))
board_file = four_layers(folder)
project_file = board_file.with_suffix(".kicad_pro")


async def setup() -> None:
    tools = Tools(folder, kicad_cli=str(install.cli))
    b = str(board_file)
    await tools.ok("set_tuning_profile", board=b, **HS50)
    await tools.ok("set_tuning_profile", board=b, **{**HS50, "name": "HS90"})
    await tools.ok("create_netclass", board=b, name="A", track_width=0.4)
    await tools.ok(
        "create_netclass",
        board=b,
        name="B",
        clearance=0.25,
        track_width=0.3,
        via_diameter=0.7,
        via_drill=0.35,
        microvia_diameter=0.35,
        microvia_drill=0.15,
        diff_pair_width=0.21,
        diff_pair_gap=0.26,
        diff_pair_via_gap=0.31,
        pcb_color="#FF8000",
        tuning_profile="HS50",
        schematic={
            "wire_width": 0.254,
            "bus_width": 0.381,
            "color": "#00FF00",
            "line_style": "dash",
        },
    )
    await tools.ok("create_netclass", board=b, name="Styled", track_width=0.5)
    await tools.ok("assign_net_to_class", board=b, netclass="A", net="GND")
    await tools.ok("assign_net_to_class", board=b, netclass="B", pattern="D_*")
    await tools.ok("set_net_color", board=b, net="GND", color="#123456")
    content = json.loads(project_file.read_text())
    content["net_settings"]["netclass_assignments"] = {"N1": ["Styled"]}
    project_file.write_text(json.dumps(content, indent=2) + "\n")


asyncio.run(setup())
out["project_before"] = json.loads(project_file.read_text())["net_settings"]
dump()


def digest() -> str:
    return hashlib.sha256(project_file.read_bytes()).hexdigest()[:12]


with KiCadSandbox(install, board_file, start_timeout_s=120) as sb:
    # KiCad works on the sandbox's own copy of the project.
    project_file = sb.board.with_suffix(".kicad_pro")
    kicad = KiCad(socket_path=sb.endpoint, kicad_token="", timeout_ms=20000)
    for _ in range(60):
        try:
            if kicad.get_open_documents(DocumentType.DOCTYPE_PCB):
                break
        except Exception:  # noqa: BLE001, S110
            pass
        time.sleep(2)
    doc = kicad.get_open_documents(DocumentType.DOCTYPE_PCB)[0]
    client = kicad._client  # pyright: ignore[reportPrivateUsage]

    def classes() -> dict[str, ps.NetClass]:
        r = client.send(pc.GetNetClasses(), pc.NetClassesResponse)
        return {nc.name: nc for nc in r.net_classes}

    def shown() -> dict[str, Any]:
        return {n: MessageToDict(c) for n, c in classes().items()}

    def send(rows: list[ps.NetClass], mode: int = base_types_pb2.MMM_MERGE) -> None:
        command = pc.SetNetClasses(merge_mode=mode)  # pyright: ignore[reportArgumentType]
        command.net_classes.extend(rows)
        client.send(command, Empty)

    def copy(row: ps.NetClass, explicit: bool = True) -> ps.NetClass:
        made = ps.NetClass()
        made.CopyFrom(row)
        if explicit:
            made.type = ps.NCT_EXPLICIT
            made.ClearField("constituents")
        return made

    def comparable(row: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in row.items() if k not in ("type", "constituents")}

    def responsive() -> str:
        quick = KiCad(socket_path=sb.endpoint, kicad_token="", timeout_ms=5000)
        try:
            return str(quick.get_version())
        except Exception as exc:  # noqa: BLE001
            return f"{type(exc).__name__}: {exc}"

    def step(name: str, body: Callable[[], Any]) -> None:
        started, disk = time.monotonic(), digest()
        try:
            result = body()
        except Exception as exc:  # noqa: BLE001
            result = {"error": f"{type(exc).__name__}: {exc}", "trace": traceback.format_exc()}
        out["steps"][name] = {
            "result": result,
            "seconds": round(time.monotonic() - started, 2),
            "project_file_written": digest() != disk,
            "responsive": responsive(),
        }
        dump()

    def for_nets(*nets: str) -> Any:
        command = board_commands.GetNetClassForNets()
        for net in nets:
            command.net.append(board_types_pb2.Net(name=net))
        return MessageToDict(client.send(command, board_commands.NetClassForNetsResponse))

    step("initial", lambda: {"classes": shown(), "for_nets": for_nets("GND", "D_P", "N1", "E1")})

    def merge_implicit() -> Any:
        row = copy(classes()["A"], explicit=False)
        row.board.track_width.value_nm = 410000
        send([row])
        return classes()["A"].board.track_width.value_nm

    step("merge_as_received_implicit", merge_implicit)

    def merge_explicit() -> Any:
        before = shown()
        row = copy(classes()["A"])
        row.board.track_width.value_nm = 420000
        send([row])
        after = shown()
        return {
            "track_width": after["A"]["board"]["trackWidth"],
            "others_unchanged": all(
                comparable(after[n]) == comparable(before[n]) for n in before if n != "A"
            ),
            "a_rest_unchanged": {
                k: v
                for k, v in comparable(after["A"]).items()
                if comparable(before["A"]).get(k) != v
            },
            "types": {n: r.get("type") for n, r in after.items()},
        }

    step("merge_explicit", merge_explicit)

    def all_fields() -> Any:
        row = copy(classes()["B"])
        board = row.board
        board.clearance.value_nm = 270000
        board.track_width.value_nm = 330000
        board.diff_pair_track_width.value_nm = 220000
        board.diff_pair_gap.value_nm = 270000
        board.diff_pair_via_gap.value_nm = 320000
        board.via_stack.drill.diameter.x_nm = board.via_stack.drill.diameter.y_nm = 400000
        sizes = board.via_stack.copper_layers
        sent_via = MessageToDict(board.via_stack)
        if sizes:
            sizes[0].size.x_nm = sizes[0].size.y_nm = 800000
        board.microvia_stack.drill.diameter.x_nm = board.microvia_stack.drill.diameter.y_nm = 120000
        if board.microvia_stack.copper_layers:
            board.microvia_stack.copper_layers[0].size.x_nm = 300000
            board.microvia_stack.copper_layers[0].size.y_nm = 300000
        board.color.r, board.color.g, board.color.b, board.color.a = 0.0, 0.5, 1.0, 1.0
        board.tuning_profile = "HS90"
        sch = row.schematic
        sch.wire_width.value_nm = 3810  # 15 mil, if the unit is 100 nm
        sch.bus_width.value_nm = 5080
        sch.color.r, sch.color.g, sch.color.b, sch.color.a = 1.0, 0.0, 1.0, 1.0
        sch.line_style = enums_pb2.SLS_DASHDOT
        row.priority = 5
        sent = comparable(MessageToDict(row))
        send([row])
        got = comparable(shown()["B"])
        return {"sent": sent, "got": got, "via_before": sent_via, "equal": sent == got}

    step("all_fields_of_B", all_fields)

    def new_class() -> Any:
        row = ps.NetClass(name="New", priority=7, type=ps.NCT_EXPLICIT)
        row.board.clearance.value_nm = 150000
        send([row])
        return shown().get("New")

    step("new_class_partial", new_class)

    def new_full() -> Any:
        row = copy(classes()["B"])
        row.name = "Full"
        row.priority = 8
        send([row])
        expected = {**comparable(shown()["B"]), "name": "Full", "priority": 8}
        return {"equal_to_B": comparable(shown()["Full"]) == expected}

    step("new_class_full", new_full)

    def clear_field() -> Any:
        row = copy(classes()["Styled"])
        row.board.ClearField("track_width")
        send([row])
        return shown()["Styled"]

    step("clear_track_width_merge", clear_field)

    def clear_profile() -> Any:
        row = copy(classes()["Full"])
        row.board.tuning_profile = ""
        send([row])
        return shown()["Full"]["board"].get("tuningProfile")

    step("clear_tuning_profile", clear_profile)

    def unknown_profile() -> Any:
        row = copy(classes()["Full"])
        row.board.tuning_profile = "NoSuchProfile"
        send([row])
        return shown()["Full"]["board"].get("tuningProfile")

    step("unknown_tuning_profile", unknown_profile)

    def constituents() -> Any:
        row = copy(classes()["A"])
        row.constituents.append("N1")
        send([row])
        return {"A": shown()["A"], "for_nets": for_nets("N1", "GND")}

    step("constituents_on_explicit", constituents)

    def default_edit() -> Any:
        row = copy(classes()["Default"])
        row.board.clearance.value_nm = 210000
        send([row])
        return shown()["Default"]

    step("default_clearance", default_edit)

    def replace_explicit() -> Any:
        before = shown()
        rows = [copy(r) for r in classes().values()]
        for r in rows:
            if r.name == "A":
                r.board.track_width.value_nm = 430000
        send(rows, base_types_pb2.MMM_REPLACE)
        after = shown()
        return {
            "diff": {
                n: {
                    k: [comparable(before[n]).get(k), comparable(after.get(n, {})).get(k)]
                    for k in set(comparable(before[n])) | set(comparable(after.get(n, {})))
                    if comparable(before[n]).get(k) != comparable(after.get(n, {})).get(k)
                }
                for n in before
            },
            "names": list(after),
        }

    step("replace_all_explicit", replace_explicit)

    def replace_as_received() -> Any:
        before = shown()
        send([copy(r, explicit=False) for r in classes().values()], base_types_pb2.MMM_REPLACE)
        after = shown()
        return {
            n: {
                k: [comparable(before[n]).get(k), comparable(after.get(n, {})).get(k)]
                for k in set(comparable(before[n])) | set(comparable(after.get(n, {})))
                if comparable(before[n]).get(k) != comparable(after.get(n, {})).get(k)
            }
            for n in before
        }

    step("replace_all_as_received", replace_as_received)

    def undo() -> Any:
        before = classes()["A"].board.track_width.value_nm
        row = copy(classes()["A"])
        row.board.track_width.value_nm = 440000
        send([row])
        action = editor.RunAction(action="common.Interactive.undo")
        status = client.send(action, editor.RunActionResponse)
        return {
            "before": before,
            "after_undo": classes()["A"].board.track_width.value_nm,
            "status": MessageToDict(status),
        }

    step("undo", undo)

    def save() -> Any:
        Board(client, doc).save()
        time.sleep(1)
        return json.loads(project_file.read_text())["net_settings"]

    step("save", save)

    def again() -> Any:
        times = []
        for width in (450000, 460000, 470000):
            row = copy(classes()["A"])
            row.board.track_width.value_nm = width
            send([row])
            started = time.monotonic()
            Board(client, doc).save()
            times.append(round(time.monotonic() - started, 2))
        saved = json.loads(project_file.read_text())["net_settings"]
        return {"save_seconds": times, "A": next(c for c in saved["classes"] if c["name"] == "A")}

    step("edit_save_cycles", again)
    out["project_after"] = json.loads(project_file.read_text())
    dump()
print(json.dumps(out, indent=1, default=str)[:4000])
