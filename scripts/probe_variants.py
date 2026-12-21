# SPDX-License-Identifier: Apache-2.0
"""What KiCad's PCB editor does with the design-variant commands, measured on a sandboxed KiCad.

Questions (docs/ipc-plan.md, Phase 2, row "Design variants (board side)"):
1. what ``GetVariants`` and ``GetCurrentVariant`` show for a project whose ``.kicad_pro`` lists
   variants and whose board footprints carry variant clauses;
2. what ``AddVariant``, ``CopyVariant``, ``RenameVariant``, ``DeleteVariant``,
   ``SetVariantDescription`` and ``SetCurrentVariant`` do to the variant list, to the footprints'
   variant data (``GetItems`` and ``SaveDocumentToString``), and how they fail;
3. whether they make an undo step, and how long each takes;
4. whether ``UpdateItems`` sets a footprint's per-variant DNP, inclusion flags and fields;
5. what a save writes to the ``.kicad_pcb`` and the ``.kicad_pro``, and whether the schematic
   files change (only the PCB editor is open);
6. what a save does to a ``.kicad_pro`` that was changed on disk while the board was open.

Only a KiCad this script starts through ``KiCadSandbox`` (private config folder and socket) is
used, on a throwaway copy of the divider fixture.

Usage, from the repository root:
    OKM_TEST_SANDBOX=1 uv run python scripts/probe_variants.py . 10.0.9 out.json
(arguments: repository, KiCad version prefix, output file). A KiCad kept outside /Applications is
reached with OKM_SANDBOX_EXTRA_KICAD=/path/KiCad.app.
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
from kipy import KiCad
from kipy.board_types import FootprintInstance, FootprintVariant
from kipy.proto.common.commands import editor_commands_pb2 as commands

from open_kicad_mcp.kicad.sandbox import KiCadSandbox, find_sandbox_installs
from open_kicad_mcp.kicad.sexpr import Document, build, parse
from tests.fixtures.generator import write_divider_project
from tests.helpers import Tools

prefix, out_path = sys.argv[2], Path(sys.argv[3])
install = next(i for i in find_sandbox_installs() if i.version.startswith(prefix))
out: dict[str, Any] = {"kicad": install.version, "steps": []}
SETTLE_S = 0.5


def dump() -> None:
    out_path.write_text(json.dumps(out, indent=1, default=str))


def make_project(folder: Path) -> Path:
    """The divider with variants LITE (R2 DNP; R1 Value 22k in the schematic) and FULL."""
    fixture = write_divider_project(folder / "divider", major=10)
    data = json.loads(fixture.project.read_text())
    data.setdefault("schematic", {})["variants"] = [
        {"name": "LITE", "description": "cheap"},
        {"name": "FULL", "description": ""},
    ]
    fixture.project.write_text(json.dumps(data, indent=2) + "\n")
    tools = Tools(folder)
    args = {"project": str(fixture.folder), "schematic": str(fixture.schematic)}

    async def mark() -> None:
        await tools.ok("set_component_variant", **args, variant="LITE", reference="R2", dnp=True)
        await tools.ok(
            "set_component_variant", **args, variant="LITE", reference="R1", fields={"Value": "22k"}
        )

    asyncio.run(mark())
    # As KiCad 10.0.9 saves them: the board's own list of variants before the footprints, and
    # each footprint's clauses before (embedded_fonts). A footprint clause is (dnp yes) with a
    # bare yes: a quoted "yes" makes KiCad stop in an error dialog while loading.
    document = parse(fixture.board.read_bytes())
    listed = build(
        "variants",
        build("variant", build("name", "LITE"), build("description", "cheap")),
        build("variant", build("name", "FULL"), build("description", "")),
    )
    document.root.insert_before(next(document.root.find_all("footprint")), listed)
    for node in document.root.find_all("footprint"):
        reference = next(p.get(1) for p in node.find_all("property") if p.get(0) == "Reference")
        if reference == "R2":
            clause = build("variant", build("name", "LITE"), build("dnp", True))
            anchor = node.find("embedded_fonts")
            node.insert_before(anchor, clause) if anchor is not None else node.append(clause)
    fixture.board.write_bytes(document.to_bytes())
    return fixture.board


class Live:
    def __init__(self, board: Path) -> None:
        self.source = board
        self.start()

    def start(self) -> None:
        board = self.source
        self.sb = KiCadSandbox(install, board, start_timeout_s=120).start()
        self.kicad = KiCad(socket_path=self.sb.endpoint, kicad_token="", timeout_ms=10000)
        deadline = time.monotonic() + 300
        while True:
            try:
                self.board = self.kicad.get_board()
                # KiCad answers before it has loaded the board: wait for its three footprints.
                if len(self.board.get_footprints()) == 3:
                    time.sleep(2)
                    return
                raise RuntimeError("board not loaded yet")
            except Exception:
                if time.monotonic() > deadline:
                    self.sb.stop()
                    raise
                time.sleep(1)

    @property
    def folder(self) -> Path:
        return self.sb.board.parent

    def files(self) -> dict[str, str]:
        return {
            p.name: hashlib.sha256(p.read_bytes()).hexdigest()[:12]
            for p in sorted(self.folder.iterdir())
            if p.is_file()
        }

    def state(self) -> dict[str, Any]:
        found: dict[str, Any] = {}
        try:
            found["variants"] = [(v.name, v.description) for v in self.board.get_variants()]
            found["current"] = self.board.get_current_variant()
        except Exception as exc:  # noqa: BLE001
            found["variants_error"] = f"{type(exc).__name__}: {exc}"[:200]
        found["api_footprints"] = {
            fp.reference_field.text.value: [
                {
                    "name": v.name,
                    "dnp": v.do_not_populate,
                    "no_bom": v.exclude_from_bill_of_materials,
                    "no_pos": v.exclude_from_position_files,
                    "fields": v.fields,
                }
                for v in fp.variants
            ]
            for fp in self.board.get_footprints()
        }
        text = self.board.get_as_string()
        found["string_clauses"] = clauses(text)
        return found

    def alive(self) -> bool:
        try:
            self.kicad.ping()
            return True
        except Exception:  # noqa: BLE001
            return False

    def undo(self) -> str:
        reply = self.kicad._client.send(
            commands.RunAction(action="common.Interactive.undo"), commands.RunActionResponse
        )
        return commands.RunActionStatus.Name(reply.status)

    def save(self) -> None:
        self.board.save()


def clauses(text: str) -> dict[str, list[str]]:
    """Each footprint's variant clauses, as text."""
    found: dict[str, list[str]] = {}
    for node in parse(text.encode()).root.find_all("footprint"):
        reference = next(
            (p.get(1) for p in node.find_all("property") if p.get(0) == "Reference"), "?"
        )
        found[str(reference)] = [
            " ".join(Document(v, prefix="", suffix="").to_bytes().decode().split())
            for v in node.find_all("variant")
        ]
    return found


def step(live: Live, label: str, run: Callable[[], Any], *, show: bool = True) -> Any:
    before = live.files()
    started = time.monotonic()
    row: dict[str, Any] = {"step": label}
    value = None
    try:
        value = run()
        row["result"] = value
    except Exception as exc:  # noqa: BLE001
        row["error"] = f"{type(exc).__name__}: {exc}"[:300]
    row["seconds"] = round(time.monotonic() - started, 3)
    time.sleep(SETTLE_S)
    row["alive"] = live.alive()
    if not row["alive"]:
        process = live.sb._process
        row["exited"] = None if process is None else process.poll()
        row["log"] = live.sb._log_tail()
        live.sb.stop()
        live.start()
        row["restarted"] = True
    if show and row["alive"]:
        row["state"] = live.state()
    after = live.files()
    row["files_changed"] = sorted(n for n in after if before.get(n) != after[n])
    out["steps"].append(row)
    dump()
    print(label, "->", row.get("error") or "ok", row["seconds"], "s", flush=True)
    return value


def set_variant(live: Live, reference: str, wanted: dict[str, Any]) -> str:
    footprint = next(
        fp for fp in live.board.get_footprints() if fp.reference_field.text.value == reference
    )
    entry = FootprintVariant()
    entry.name = wanted["name"]
    entry.do_not_populate = wanted.get("dnp", False)
    entry.exclude_from_bill_of_materials = wanted.get("no_bom", False)
    entry.fields = wanted.get("fields", {})
    footprint.variants = [*[v for v in footprint.variants if v.name != entry.name], entry]
    commit = live.board.begin_commit()
    updated = live.board.update_items([footprint])
    live.board.push_commit(commit, "probe variant")
    got = updated[0]
    if not isinstance(got, FootprintInstance):
        raise TypeError(type(got).__name__)
    return repr([(v.name, v.do_not_populate, v.fields) for v in got.variants])


def main() -> None:
    folder = Path(tempfile.mkdtemp(prefix="okm-probe-var-"))
    board = make_project(folder)
    out["source_board_clauses"] = clauses(board.read_text())
    live = Live(board)
    try:
        project = live.folder / "divider.kicad_pro"
        schematic = live.folder / "divider.kicad_sch"
        sch_before = schematic.read_bytes()
        out["project_before"] = json.loads(project.read_text()).get("schematic", {})
        step(live, "initial", lambda: None)
        step(live, "add NEW", lambda: live.board.add_variant("NEW", "new one"))
        step(live, "undo after add", live.undo)
        step(live, "add NEW again", lambda: live.board.add_variant("NEW", "new one"))
        step(live, "add new (case)", lambda: live.board.add_variant("new"), show=False)
        step(live, "add empty", lambda: live.board.add_variant(""), show=False)
        step(live, "add < Default >", lambda: live.board.add_variant("< Default >"), show=False)
        step(live, "copy LITE -> COPY", lambda: live.board.copy_variant("LITE", "COPY", "copied"))
        step(
            live,
            "copy LITE -> FULL (exists)",
            lambda: live.board.copy_variant("LITE", "FULL"),
            show=False,
        )
        step(live, "copy NOPE -> X", lambda: live.board.copy_variant("NOPE", "X"), show=False)
        step(live, "rename COPY -> RENAMED", lambda: live.board.rename_variant("COPY", "RENAMED"))
        step(live, "undo after rename", live.undo)
        step(
            live,
            "rename to existing",
            lambda: live.board.rename_variant("RENAMED", "LITE"),
            show=False,
        )
        step(live, "rename NOPE", lambda: live.board.rename_variant("NOPE", "Y"), show=False)
        step(
            live, "describe FULL", lambda: live.board.set_variant_description("FULL", "everything")
        )
        step(
            live,
            "describe NOPE",
            lambda: live.board.set_variant_description("NOPE", "x"),
            show=False,
        )
        step(live, "set current LITE", lambda: live.board.set_current_variant("LITE"))
        step(live, "set current NOPE", lambda: live.board.set_current_variant("NOPE"), show=False)
        step(live, "set current lite (case)", lambda: live.board.set_current_variant("lite"))
        step(live, "set current default", lambda: live.board.set_current_variant(None))
        step(live, "set current RENAMED", lambda: live.board.set_current_variant("RENAMED"))
        step(live, "delete RENAMED (current)", lambda: live.board.delete_variant("RENAMED"))
        step(live, "undo after delete", live.undo)
        step(live, "delete NOPE", lambda: live.board.delete_variant("NOPE"), show=False)
        step(
            live,
            "UpdateItems R1 FULL dnp + Value",
            lambda: set_variant(
                live, "R1", {"name": "FULL", "dnp": True, "fields": {"Value": "1M"}}
            ),
        )
        step(
            live,
            "UpdateItems R1 unregistered GHOST",
            lambda: set_variant(live, "R1", {"name": "GHOST", "dnp": True}),
        )
        step(
            live,
            "UpdateItems R1 unknown field",
            lambda: set_variant(live, "R1", {"name": "NEW", "fields": {"NoSuchField": "x"}}),
        )
        step(live, "save", live.save)
        out["project_after_save"] = json.loads(project.read_text()).get("schematic", {})
        out["board_after_save"] = clauses((live.folder / "divider.kicad_pcb").read_text())
        out["schematic_unchanged_after_save"] = schematic.read_bytes() == sch_before
        prl = live.folder / "divider.kicad_prl"
        out["prl_after_save"] = prl.read_text() if prl.exists() else None
        # 6: a .kicad_pro changed on disk while the board is open, then a save in KiCad.
        data = json.loads(project.read_text())
        data["schematic"]["variants"].append({"name": "ONDISK", "description": "disk"})
        project.write_text(json.dumps(data, indent=2) + "\n")
        step(live, "after disk edit of .kicad_pro", lambda: None)
        step(live, "add AFTERDISK", lambda: live.board.add_variant("AFTERDISK"))
        step(live, "save again", live.save)
        out["project_after_disk_edit_and_save"] = json.loads(project.read_text()).get(
            "schematic", {}
        )
    except Exception:  # noqa: BLE001
        out["crash"] = traceback.format_exc()
    finally:
        live.sb.stop()
        dump()


main()
