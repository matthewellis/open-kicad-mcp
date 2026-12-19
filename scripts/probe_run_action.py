# SPDX-License-Identifier: Apache-2.0
"""Which KiCad PCB editor actions (``RunAction``) are useful live, measured on a sandboxed KiCad.

Questions (docs/ipc-plan.md, Phase 1, row "Tuning pattern rebuild, run_editor_action"):
1. what ``RunAction`` returns for a harmless action and for an unknown name;
2. which actions rebuild tuning patterns (length tuning generators) after their parameters change,
   without opening a dialog; whether they need a selection; whether each makes one undo step;
3. whether actions help other live gaps (undo/redo, refill selected zones).

KiCad's API has no message for a tuning-pattern generator, so its parameters cannot be changed
with ``UpdateItems``. The probe makes the parameters stale in two ways instead: in the file before
KiCad loads it (target length 30 mm built, 26 mm stored), and live, by pasting a generator with
``ParseAndCreateItemsFromString``. It then runs each candidate action and reads the copper and the
generators back (``GetItems`` and ``SaveDocumentToString``).

Every action is sent alone with a short timeout. A timeout is recorded and the sandbox restarted.
No action that quits, opens files, prints, plots or touches preferences is sent. Only a KiCad this
script starts through ``KiCadSandbox`` (private config folder and socket) is used, on throwaway
boards in a temporary folder.

Usage, from the repository root:
    OKM_TEST_SANDBOX=1 uv run python scripts/probe_run_action.py . 10.0 out.json
(arguments: repository, KiCad version prefix, output file, then optionally the names of the
experiments to run, as listed in ``main``; all run by default)
"""

from __future__ import annotations

import asyncio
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
from kipy import KiCad
from kipy.board_types import ArcTrack, Track
from kipy.geometry import Vector2
from kipy.proto.board import board_commands_pb2 as board_commands
from kipy.proto.board.board_types_pb2 import BoardLayer
from kipy.proto.common.commands import editor_commands_pb2 as commands
from kipy.proto.common.types import base_types_pb2, enums_pb2

from open_kicad_mcp.kicad.sandbox import KiCadSandbox, find_sandbox_installs
from open_kicad_mcp.kicad.sexpr import Document, Node, parse
from tests.helpers import Tools
from tests.tools.routing.boards import Maker

prefix, out_path = sys.argv[2], Path(sys.argv[3])
install = next(i for i in find_sandbox_installs() if i.version.startswith(prefix))
TIMEOUT_MS = 8000
SETTLE_S = 1.5
out: dict[str, Any] = {"kicad": install.version, "experiments": {}}


def dump() -> None:
    out_path.write_text(json.dumps(out, indent=1, default=str))


# Boards -----------------------------------------------------------------------------------------


def make_board(folder: Path, stale: dict[str, float]) -> tuple[Path, dict[str, str]]:
    """Two tuned single tracks (SIG1 at y=25, USB_P at y=10), a straight USB_N and a GND zone.

    ``stale`` maps a net to the target length written into its generator after it was built.
    """
    made = Maker(10, ("SIG1", "USB_P", "USB_N", "GND"))
    made.outline(0, 0, 60, 50)
    ids = {
        "SIG1": made.track("SIG1", (20, 25), (40, 25)),
        "USB_P": made.track("USB_P", (20, 10), (40, 10)),
        "USB_N": made.track("USB_N", (20, 40), (40, 40)),
        "GND": made.track("GND", (50, 45), (55, 45), layer="B.Cu"),  # names the net
    }
    board = made.write(folder / "board")
    tools = Tools(folder)

    async def build() -> None:
        for net in ("SIG1", "USB_P"):
            await tools.ok(
                "set_tuning_pattern",
                board=str(board),
                action="create",
                track=ids[net],
                target={"length": 30},
            )
        zone = await tools.ok(
            "add_zone",
            board=str(board),
            net="GND",
            layer="B.Cu",
            island_removal="never",
            refill=False,
        )
        ids["zone"] = zone["zone"]["uuid"]

    asyncio.run(build())
    doc = parse(board.read_bytes())
    for gen in doc.root.find_all("generated"):
        net = gen.value_of("last_netname") or ""
        ids[f"gen:{net}"] = gen.value_of("uuid") or ""
        members = need(gen.find("members")).atoms()
        ids[f"member:{net}"] = members[1].value if len(members) > 1 else ""
        if net in stale:
            value = stale[net]
            gen.set_child("target_length", value)
            gen.set_child("target_length_min", value - 0.1)
            gen.set_child("target_length_max", value + 0.1)
    for zone in doc.root.find_all("zone"):  # KiCad must fill it, not the file
        for filled in list(zone.find_all("filled_polygon")):
            zone.remove(filled)
    board.write_bytes(doc.to_bytes())
    return board, ids


# KiCad ------------------------------------------------------------------------------------------


class Live:
    def __init__(self, board: Path) -> None:
        self.source = board
        self.sb: KiCadSandbox | None = None
        self.start()

    def start(self) -> None:
        self.sb = KiCadSandbox(install, self.source, start_timeout_s=120).start()
        self.kicad = KiCad(socket_path=self.sb.endpoint, kicad_token="", timeout_ms=TIMEOUT_MS)
        deadline = time.monotonic() + 120
        while True:
            try:
                self.board = self.kicad.get_board()
                self.board.get_tracks()
                return
            except Exception:
                if time.monotonic() > deadline:
                    raise
                time.sleep(1)

    def stop(self) -> None:
        if self.sb is not None:
            self.sb.stop()
            self.sb = None

    def restart(self) -> None:
        self.stop()
        self.start()

    def alive(self) -> bool:
        try:
            self.kicad.ping()
            return True
        except Exception:  # noqa: BLE001
            return False

    def action(self, name: str) -> dict[str, Any]:
        started = time.monotonic()
        try:
            reply = self.kicad._client.send(
                commands.RunAction(action=name), commands.RunActionResponse
            )
            result: dict[str, Any] = {"status": commands.RunActionStatus.Name(reply.status)}
        except Exception as exc:  # noqa: BLE001
            result = {"error": f"{type(exc).__name__}: {exc}"[:300]}
        result["seconds"] = round(time.monotonic() - started, 3)
        if "error" in result and not self.alive():
            result["hung"] = True
            self.restart()
        time.sleep(SETTLE_S)
        return result

    def select(self, ids: list[str]) -> list[str]:
        self.board.clear_selection()
        if not ids:
            return []
        cmd = commands.AddToSelection()
        cmd.header.document.CopyFrom(self.board.document)
        cmd.items.extend(base_types_pb2.KIID(value=i) for i in ids)
        reply = self.kicad._client.send(cmd, commands.SelectionResponse)
        return [item.type_url.rsplit(".", 1)[-1] for item in reply.items]

    def selection(self) -> list[str]:
        return [type(i).__name__ for i in self.board.get_selection()]

    def generators_text(self) -> list[Node]:
        return list(parse(self.board.get_as_string()).root.find_all("generated"))

    def snapshot(self) -> dict[str, Any]:
        nets: dict[str, dict[str, Any]] = {}
        for t in self.board.get_tracks():
            row = nets.setdefault(t.net.name, {"segments": 0, "arcs": 0, "length": 0.0, "g": []})
            row["arcs" if isinstance(t, ArcTrack) else "segments"] += 1
            row["length"] += t.length() / 1e6
            if isinstance(t, Track | ArcTrack):
                row["g"].append((t.start.x, t.start.y, t.end.x, t.end.y))
        for row in nets.values():
            row["length"] = round(row["length"], 4)
            row["shape"] = hash(tuple(sorted(row.pop("g")))) & 0xFFFFFFFF
        gens = {}
        for gen in self.generators_text():
            members = gen.find("members")
            gens[gen.value_of("last_netname") or "?"] = {
                "uuid": gen.value_of("uuid"),
                "target_length": gen.value_of("target_length"),
                "last_tuning_length": gen.value_of("last_tuning_length"),
                "max_amplitude": gen.value_of("max_amplitude"),
                "min_spacing": gen.value_of("min_spacing"),
                "members": len(members.atoms()) - 1 if members else 0,
            }
        zones = {}
        for z in self.board.get_zones():
            polys = z.filled_polygons
            zones[z.net.name if z.net else "?"] = {
                "filled": z.filled,
                "polygons": sum(len(v) for v in polys.values()),
            }
        return {"nets": nets, "generators": gens, "zones": zones}


def need(node: Node | None) -> Node:
    if node is None:
        raise RuntimeError("the generator lacks a field")
    return node


def diff(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    """What changed between two snapshots, per net, generator and zone."""
    changed: dict[str, Any] = {}
    for part in ("nets", "generators", "zones"):
        for key in sorted(set(a[part]) | set(b[part])):
            if a[part].get(key) != b[part].get(key):
                changed[f"{part}:{key}"] = {"before": a[part].get(key), "after": b[part].get(key)}
    return changed


def step(live: Live, log: list[dict[str, Any]], label: str, run: Callable[[], Any]) -> None:
    before = live.snapshot()
    entry: dict[str, Any] = {"step": label}
    try:
        entry["result"] = run()
    except Exception as exc:  # noqa: BLE001
        entry["error"] = f"{type(exc).__name__}: {exc}"[:300]
    try:
        after = live.snapshot()
        entry["changed"] = diff(before, after)
        entry["selection_after"] = live.selection()
    except Exception as exc:  # noqa: BLE001
        entry["snapshot_error"] = f"{type(exc).__name__}: {exc}"[:300]
    log.append(entry)
    print(json.dumps(entry, default=str)[:400], flush=True)
    dump()


def experiment(name: str, board: Path, body: Callable[[Live, list[dict[str, Any]]], None]) -> None:
    log: list[dict[str, Any]] = []
    out["experiments"][name] = log
    live = Live(board)
    try:
        log.append({"step": "loaded", "snapshot": live.snapshot()})
        body(live, log)
    except Exception:  # noqa: BLE001
        log.append({"step": "crashed", "error": traceback.format_exc()[-1500:]})
    finally:
        live.stop()
        dump()


# Experiments ------------------------------------------------------------------------------------


def basics(live: Live, log: list[dict[str, Any]]) -> None:
    for name in (
        "common.Control.zoomRedraw",
        "common.Control.zoomFitScreen",
        "pcbnew.NoSuchTool.noSuchAction",
        "",
    ):
        step(live, log, f"action {name!r}", lambda n=name: live.action(n))

    def generator_items() -> Any:
        cmd = commands.GetItems()
        cmd.header.document.CopyFrom(live.board.document)
        cmd.types.append(enums_pb2.KOT_PCB_GENERATOR)
        reply = live.kicad._client.send(cmd, commands.GetItemsResponse)
        return {
            "status": base_types_pb2.ItemRequestStatus.Name(reply.status),
            "items": [i.type_url for i in reply.items],
        }

    step(live, log, "GetItems KOT_PCB_GENERATOR", generator_items)


def regenerate(ids: dict[str, str]) -> Callable[[Live, list[dict[str, Any]]], None]:
    def body(live: Live, log: list[dict[str, Any]]) -> None:
        sel = "pcbnew.Generator.regenerateSelected"
        step(live, log, "regenerateSelected, nothing selected", lambda: live.action(sel))
        step(live, log, "select SIG1 generator", lambda: live.select([ids["gen:SIG1"]]))
        step(live, log, "regenerateSelected, SIG1 generator selected", lambda: live.action(sel))
        step(live, log, "undo once", lambda: live.action("common.Interactive.undo"))
        step(live, log, "undo again", lambda: live.action("common.Interactive.undo"))
        step(live, log, "redo once", lambda: live.action("common.Interactive.redo"))
        step(live, log, "clear selection", lambda: live.select([]))
        tuning = "pcbnew.Generator.regenerateAllTuning"
        step(live, log, "regenerateAllTuning, nothing selected", lambda: live.action(tuning))
        step(live, log, "undo once", lambda: live.action("common.Interactive.undo"))
        step(live, log, "regenerateAllTuning again", lambda: live.action(tuning))
        step(live, log, "regenerateAllTuning, third run", lambda: live.action(tuning))

    return body


def regenerate_all(ids: dict[str, str]) -> Callable[[Live, list[dict[str, Any]]], None]:
    def body(live: Live, log: list[dict[str, Any]]) -> None:
        tuning = "pcbnew.Generator.regenerateAllTuning"
        every = "pcbnew.Generator.regenerateAll"
        step(live, log, "regenerateAllTuning, first action", lambda: live.action(tuning))
        step(live, log, "regenerateAll, nothing selected", lambda: live.action(every))
        step(live, log, "undo once", lambda: live.action("common.Interactive.undo"))
        step(live, log, "undo again", lambda: live.action("common.Interactive.undo"))
        both = [ids["gen:SIG1"], ids["gen:USB_P"]]
        step(live, log, "select both generators", lambda: live.select(both))
        step(live, log, "regenerateAllTuning, both selected", lambda: live.action(tuning))
        step(live, log, "regenerateAll, both selected", lambda: live.action(every))
        step(live, log, "undo once", lambda: live.action("common.Interactive.undo"))
        step(live, log, "select both generators", lambda: live.select(both))
        sel = "pcbnew.Generator.regenerateSelected"
        step(live, log, "regenerateSelected, both selected", lambda: live.action(sel))
        step(live, log, "undo once", lambda: live.action("common.Interactive.undo"))
        step(live, log, "select a SIG1 member track", lambda: live.select([ids["member:SIG1"]]))
        step(live, log, "regenerateSelected, a member track selected", lambda: live.action(sel))

    return body


def tweak(ids: dict[str, str]) -> Callable[[Live, list[dict[str, Any]]], None]:
    def body(live: Live, log: list[dict[str, Any]]) -> None:
        for name in ("AmplIncrease", "SpacingIncrease"):
            act = f"pcbnew.lengthTuner.{name}"
            step(live, log, f"{name}, nothing selected", lambda a=act: live.action(a))
            step(live, log, "select SIG1 generator", lambda: live.select([ids["gen:SIG1"]]))
            step(live, log, f"{name}, SIG1 generator selected", lambda a=act: live.action(a))
            step(live, log, "undo once", lambda: live.action("common.Interactive.undo"))
            step(live, log, "clear selection", lambda: live.select([]))

    return body


def pasted(ids: dict[str, str], wrap: bool) -> Callable[[Live, list[dict[str, Any]]], None]:
    """Paste a generator over the straight USB_N track, then ask KiCad to rebuild it."""

    def body(live: Live, log: list[dict[str, Any]]) -> None:
        text = live.board.get_as_string()
        doc = parse(text)
        template = next(g for g in doc.root.find_all("generated"))
        gen = template.copy()
        gen.set_child("uuid", "11111111-2222-4333-8444-555555555555")
        gen.set_child("last_netname", "USB_N")
        base = need(gen.find("base_line"))
        gen.replace(base, parse("(base_line (pts (xy 20 40) (xy 40 40)))").root)
        gen.set_child("origin", "")
        origin = need(gen.find("origin"))
        gen.replace(origin, parse("(origin (xy 20 40))").root)
        end = need(gen.find("end"))
        gen.replace(end, parse("(end (xy 40 40))").root)
        gen.set_child("target_length", 28)
        gen.set_child("target_length_min", 27.9)
        gen.set_child("target_length_max", 28.1)
        members = need(gen.find("members"))
        gen.replace(members, parse(f'(members "{ids["USB_N"]}")').root)
        body_text = Document(gen).to_bytes().decode()
        if wrap:
            version = doc.root.value_of("version") or "20250000"
            body_text = f'(kicad_pcb (version {version}) (generator "pcbnew")\n{body_text})'
        log.append({"step": "pasted text", "text": body_text})

        def paste() -> Any:
            cmd = commands.ParseAndCreateItemsFromString(contents=body_text)
            cmd.document.CopyFrom(live.board.document)
            reply = live.kicad._client.send(cmd, commands.CreateItemsResponse)
            return {
                "status": base_types_pb2.ItemRequestStatus.Name(reply.status),
                "created": [
                    (
                        r.item.type_url.rsplit(".", 1)[-1],
                        commands.ItemStatusCode.Name(r.status.code),
                    )
                    for r in reply.created_items
                ],
            }

        step(live, log, "ParseAndCreateItemsFromString generator", paste)
        gens = {g.value_of("last_netname"): g.value_of("uuid") for g in live.generators_text()}
        log.append({"step": "generators now", "ids": gens})
        new = gens.get("USB_N")
        if new:
            step(live, log, "select pasted generator", lambda: live.select([new]))
            step(
                live,
                log,
                "regenerateSelected, pasted generator selected",
                lambda: live.action("pcbnew.Generator.regenerateSelected"),
            )
            step(live, log, "undo once", lambda: live.action("common.Interactive.undo"))
            step(live, log, "undo again", lambda: live.action("common.Interactive.undo"))

        def remove_generator() -> Any:
            cmd = commands.DeleteItems()
            cmd.header.document.CopyFrom(live.board.document)
            cmd.item_ids.append(base_types_pb2.KIID(value=ids["gen:SIG1"]))
            reply = live.kicad._client.send(cmd, commands.DeleteItemsResponse)
            return {
                "status": base_types_pb2.ItemRequestStatus.Name(reply.status),
                "deleted": [
                    commands.ItemDeletionStatus.Name(r.status) for r in reply.deleted_items
                ],
            }

        step(live, log, "DeleteItems on the SIG1 generator id", remove_generator)

    return body


def other_gaps(ids: dict[str, str]) -> Callable[[Live, list[dict[str, Any]]], None]:
    def body(live: Live, log: list[dict[str, Any]]) -> None:
        def add_track() -> Any:
            track = Track()
            track.start = Vector2.from_xy(5_000_000, 45_000_000)
            track.end = Vector2.from_xy(15_000_000, 45_000_000)
            track.width = 250_000
            track.layer = BoardLayer.BL_F_Cu
            commit = live.board.begin_commit()
            made = live.board.create_items(track)
            live.board.push_commit(commit, "probe track")
            return [str(getattr(i, "id", "")) for i in made]

        step(live, log, "create a track in a commit", add_track)
        step(live, log, "undo once", lambda: live.action("common.Interactive.undo"))
        step(live, log, "redo once", lambda: live.action("common.Interactive.redo"))
        step(live, log, "undo once more", lambda: live.action("common.Interactive.undo"))
        step(live, log, "undo with nothing left", lambda: live.action("common.Interactive.undo"))

        fill = "pcbnew.ZoneFiller.zoneFill"
        step(live, log, "zoneFill, nothing selected", lambda: live.action(fill))
        step(live, log, "select GND zone", lambda: live.select([ids["zone"]]))
        step(live, log, "zoneFill, zone selected", lambda: live.action(fill))
        step(live, log, "undo once", lambda: live.action("common.Interactive.undo"))
        step(live, log, "zoneUnfill, zone selected", lambda: live.select([ids["zone"]]))
        step(live, log, "zoneUnfill", lambda: live.action("pcbnew.ZoneFiller.zoneUnfill"))
        step(live, log, "clear selection", lambda: live.select([]))
        step(live, log, "zoneFillDirty", lambda: live.action("pcbnew.ZoneFiller.zoneFillDirty"))

        def refill_api() -> Any:
            cmd = board_commands.RefillZones()
            cmd.board.CopyFrom(live.board.document)
            cmd.zones.append(base_types_pb2.KIID(value=ids["zone"]))
            try:
                live.kicad._client.send(cmd, Empty)
            except Exception as exc:  # noqa: BLE001
                return f"{type(exc).__name__}: {exc}"[:300]
            return "accepted"

        step(live, log, "zoneUnfill again", lambda: live.select([ids["zone"]]))
        step(live, log, "zoneUnfill", lambda: live.action("pcbnew.ZoneFiller.zoneUnfill"))
        step(live, log, "RefillZones naming one zone (for comparison)", refill_api)

    return body


def followups(ids: dict[str, str]) -> Callable[[Live, list[dict[str, Any]]], None]:
    """Are generators listed as groups; does an edited member make regenerateAllTuning act?"""

    def body(live: Live, log: list[dict[str, Any]]) -> None:
        def groups() -> Any:
            return [
                {"id": g.id.value, "name": g.name, "items": len(g.items)}
                for g in live.board.get_groups()
            ]

        step(live, log, "GetItems groups", groups)

        def members(net: str) -> list[str]:
            gen = next(g for g in live.generators_text() if g.value_of("last_netname") == net)
            return sorted(a.value for a in need(gen.find("members")).atoms()[1:])

        def lookup(found: list[str]) -> Any:
            try:
                items = live.board.get_items_by_id([base_types_pb2.KIID(value=v) for v in found])
            except Exception as exc:  # noqa: BLE001
                return f"{type(exc).__name__}: {exc}"[:200]
            return [type(i).__name__ for i in items]

        first = members("SIG1")
        step(live, log, "select SIG1 generator", lambda: live.select([ids["gen:SIG1"]]))
        sel = "pcbnew.Generator.regenerateSelected"
        step(live, log, "regenerateSelected", lambda: live.action(sel))
        step(live, log, "undo once", lambda: live.action("common.Interactive.undo"))
        after = members("SIG1")
        log.append(
            {
                "step": "members after regenerate and undo",
                "added": sorted(set(after) - set(first)),
                "removed": sorted(set(first) - set(after)),
                "added_items": lookup(sorted(set(after) - set(first))),
            }
        )
        dump()

        def nudge() -> Any:
            (track,) = live.board.get_items_by_id(base_types_pb2.KIID(value=ids["member:SIG1"]))
            if isinstance(track, Track | ArcTrack):
                track.width = 200_000
            live.board.update_items(track)  # pyright: ignore[reportArgumentType]
            return type(track).__name__

        step(live, log, "clear selection", lambda: live.select([]))
        step(live, log, "UpdateItems on one SIG1 member (width)", nudge)
        tuning = "pcbnew.Generator.regenerateAllTuning"
        step(live, log, "regenerateAllTuning after a member edit", lambda: live.action(tuning))
        step(live, log, "regenerateAll", lambda: live.action("pcbnew.Generator.regenerateAll"))

    return body


def main() -> None:
    root = Path(tempfile.mkdtemp(prefix="okm-probe-action-"))
    out["root"] = str(root)
    stale = {"SIG1": 26.0, "USB_P": 26.0}
    plan: list[tuple[str, dict[str, float], Any]] = [
        ("basics", {}, lambda ids: basics),
        ("regenerate_after_stale_target", stale, regenerate),
        ("regenerate_all_generators", stale, regenerate_all),
        ("regenerate_unchanged_parameters", {}, regenerate),
        ("length_tuner_tweaks", {}, tweak),
        ("paste_generator_bare", {}, lambda ids: pasted(ids, wrap=False)),
        ("paste_generator_wrapped", {}, lambda ids: pasted(ids, wrap=True)),
        ("undo_and_zone_actions", {}, other_gaps),
        ("followups", {"SIG1": 26.0}, followups),
    ]
    only = set(sys.argv[4:])
    for name, targets, make in plan:
        if only and name not in only:
            continue
        board, ids = make_board(root / name, targets)
        out.setdefault("ids", {})[name] = ids
        print(f"== {name}", flush=True)
        experiment(name, board, make(ids))
    dump()


if __name__ == "__main__":
    main()
