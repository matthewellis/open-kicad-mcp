# SPDX-License-Identifier: Apache-2.0
"""Does SaveCopyOfDocument write the user's own .kicad_pro? Private sandbox only.

Also: does SaveDocumentToString touch the project, and does its text match a copy?
Usage, from the repository root (10.0.9 may come from OKM_SANDBOX_EXTRA_KICAD):
    OKM_TEST_SANDBOX=1 uv run python scripts/probe_copy_project.py . 10.0.9 out.json
"""

import hashlib
import json
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, sys.argv[1])
from google.protobuf.empty_pb2 import Empty
from kipy import KiCad
from kipy.board import Board
from kipy.proto.common.commands import project_commands_pb2 as pc
from kipy.proto.common.types import DocumentType, base_types_pb2, project_settings_pb2

from open_kicad_mcp.kicad.sandbox import KiCadSandbox, find_sandbox_installs
from tests.fixtures.generator import write_divider_project

out: dict[str, object] = {}
out_path = Path(sys.argv[3])
install = next(i for i in find_sandbox_installs() if i.version.startswith(sys.argv[2]))
out["kicad"] = install.version
src = Path(tempfile.mkdtemp(prefix="okm-probe-src-"))
fixture = write_divider_project(src / "divider")


def state(folder: Path) -> dict[str, str]:
    return {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest()[:12]
        for p in sorted(folder.iterdir())
        if p.is_file() and p.suffix in (".kicad_pro", ".kicad_prl", ".kicad_pcb", ".kicad_dru")
    }


def classes_on_disk(pro: Path) -> list[str]:
    return [c["name"] for c in json.loads(pro.read_text())["net_settings"]["classes"]]


def save() -> None:
    out_path.write_text(json.dumps(out, indent=1, default=str))


with KiCadSandbox(install, fixture.board, start_timeout_s=90) as sb:
    kicad = KiCad(socket_path=sb.endpoint, kicad_token="", timeout_ms=30000)
    for _ in range(60):
        try:
            if kicad.get_open_documents(DocumentType.DOCTYPE_PCB):
                break
        except Exception:  # noqa: BLE001, S110 - KiCad is still starting
            pass
        time.sleep(2)
    doc = kicad.get_open_documents(DocumentType.DOCTYPE_PCB)[0]
    board = Board(kicad._client, doc)
    folder, pro = sb.board.parent, sb.board.with_suffix(".kicad_pro")

    # Let KiCad write its own form of every file first, so reformatting is out of the way.
    board.save()
    time.sleep(1)
    base = state(folder)
    out["after_first_save"] = base

    def copy(tag: str, include_project: bool) -> None:
        target = Path(tempfile.mkdtemp(prefix="okm-copy-")) / "divider.kicad_pcb"
        before = state(folder)
        Board(kicad._client, kicad.get_open_documents(DocumentType.DOCTYPE_PCB)[0]).save_as(
            str(target), overwrite=False, include_project=include_project
        )
        time.sleep(1)
        after = state(folder)
        out[tag] = {
            "changed": sorted(k for k in after if after[k] != before.get(k)),
            "classes_on_disk": classes_on_disk(pro),
            "copy_files": sorted(p.name for p in target.parent.iterdir()),
        }
        save()

    copy("clean_copy_without_project", False)
    copy("clean_copy_with_project", True)

    if install.version >= "10.0.9":
        fresh = project_settings_pb2.NetClass(
            name="Unsaved", priority=5, type=project_settings_pb2.NCT_EXPLICIT
        )
        fresh.board.clearance.value_nm = 300000
        command = pc.SetNetClasses(merge_mode=base_types_pb2.MMM_MERGE)
        command.net_classes.append(fresh)
        kicad._client.send(command, Empty)
        out["class_set_in_memory"] = "Unsaved" in [
            c.name
            for c in kicad._client.send(pc.GetNetClasses(), pc.NetClassesResponse).net_classes
        ]
        out["classes_on_disk_before_copies"] = classes_on_disk(pro)
        before = state(folder)
        text = board.get_as_string()
        time.sleep(1)
        after = state(folder)
        target = Path(tempfile.mkdtemp(prefix="okm-copy-")) / "divider.kicad_pcb"
        Board(kicad._client, kicad.get_open_documents(DocumentType.DOCTYPE_PCB)[0]).save_as(
            str(target), overwrite=False, include_project=False
        )
        time.sleep(1)
        out["dirty_board_to_string"] = {
            "changed": sorted(k for k in after if after[k] != before.get(k)),
            "classes_on_disk": out["classes_on_disk_before_copies"],
            "chars": len(text),
            "same_as_copy_file": text == target.read_text(),
            "same_ignoring_trailing_newline": text.rstrip() == target.read_text().rstrip(),
        }
        save()
        out["after_reference_copy_classes_on_disk"] = classes_on_disk(pro)
        before = state(folder)
        board.save()
        time.sleep(1)
        after = state(folder)
        out["plain_board_save"] = {
            "changed": sorted(k for k in after if after[k] != before.get(k)),
            "classes_on_disk": classes_on_disk(pro),
        }
    save()
print(json.dumps(out, indent=1, default=str))
