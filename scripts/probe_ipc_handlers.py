# SPDX-License-Identifier: Apache-2.0
"""Which IPC commands a private, sandboxed KiCad editor has a handler for.

Each command names the open document (KiCad answers "no handler" for a request that names no
document of the editor's type) and carries an otherwise empty payload. Reads go first, then
setters, then commands that may open a dialog. A command that times out restarts the sandbox.
Only the sandbox's own socket is used, on a throwaway copy of the divider fixture.
Usage, from the repository root:
    OKM_TEST_SANDBOX=1 uv run python scripts/probe_ipc_handlers.py . 10.0 pcbnew out.json
(arguments: repository, KiCad version prefix, pcbnew or eeschema, output file)
"""

import dataclasses
import importlib
import json
import pkgutil
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, sys.argv[1])
import kipy.proto as kipy_proto
from google.protobuf.empty_pb2 import Empty
from kipy import KiCad
from kipy.proto.common.types import DocumentType

from open_kicad_mcp.kicad.sandbox import KiCadSandbox, find_sandbox_installs
from tests.fixtures.generator import write_divider_project

prefix, editor, out_path = sys.argv[2], sys.argv[3], Path(sys.argv[4])
SKIP = {"InteractiveMoveItems", "SetNetClasses", "RunAction"}  # interactive or known harmful
LAST = {"UpdateBoardFromSchematic", "UpdateSchematicFromBoard", "BeginCommit", "EndCommit"}
SETTER = (
    "Set",
    "Update",
    "Add",
    "Delete",
    "Create",
    "Rename",
    "Copy",
    "Refill",
    "Save",
    "Revert",
    "Reload",
    "Load",
    "Inject",
    "Parse",
    "Clear",
    "Remove",
    "Flip",
)

install = next(i for i in find_sandbox_installs() if i.version.startswith(prefix))
out: dict[str, object] = {"kicad": install.version, "editor": editor}
results: dict[str, str] = {}
out["results"] = results
if editor == "eeschema":
    app = install.editor.parents[3] / "eeschema.app/Contents/MacOS/eeschema"
    install = dataclasses.replace(install, editor=app)
kind = DocumentType.DOCTYPE_SCHEMATIC if editor == "eeschema" else DocumentType.DOCTYPE_PCB


def dump() -> None:
    out_path.write_text(json.dumps(out, indent=1, default=str))


commands = []
for m in pkgutil.walk_packages(kipy_proto.__path__, "kipy.proto."):
    if m.name.endswith("commands_pb2"):
        mod = importlib.import_module(m.name)
        for name in mod.DESCRIPTOR.message_types_by_name:
            if name.endswith(("Response", "Result", "Entry", "Spec", "Settings", "Status")):
                continue
            if name in ("BoardLayers", "TextOrTextBox", "TextWithShapes", "SaveOptions"):
                continue  # types, not commands
            commands.append((m.name.split(".")[-1], name, getattr(mod, name)))
commands.sort(key=lambda c: (c[1] in LAST, c[1].startswith(SETTER)))


def fill(message, doc) -> None:
    """Name the open document wherever the message has a place for it."""
    for field in message.DESCRIPTOR.fields:
        if field.message_type is None:
            if field.name == "type" and field.enum_type and field.enum_type.name == "DocumentType":
                setattr(message, field.name, kind)
            continue
        if field.label == field.LABEL_REPEATED:
            continue
        if field.message_type.name == "DocumentSpecifier":
            getattr(message, field.name).CopyFrom(doc)
        elif field.message_type.name == "ItemHeader":
            getattr(message, field.name).document.CopyFrom(doc)


def start():
    src = Path(tempfile.mkdtemp(prefix="okm-probe-src-"))
    fixture = write_divider_project(src / "divider")
    document = fixture.schematic if editor == "eeschema" else fixture.board
    sb = KiCadSandbox(install, document, start_timeout_s=90).start()
    kicad = KiCad(socket_path=sb.endpoint, kicad_token="", timeout_ms=8000)
    started = time.monotonic()
    while time.monotonic() - started < 90:
        try:
            docs = kicad.get_open_documents(kind)
            if docs:
                return sb, kicad, docs[0]
        except Exception:  # noqa: BLE001, S110 - not ready yet; try again
            pass
        time.sleep(2)
    raise RuntimeError("editor never listed its document")


sb, kicad, doc = start()
try:
    for module, name, cls in commands:
        key = f"{module}.{name}"
        if name in SKIP:
            results[key] = "skipped"
            continue
        message = cls()
        fill(message, doc)
        try:
            kicad._client.send(message, Empty)
            results[key] = "handled: accepted"
        except Exception as exc:  # noqa: BLE001
            text = str(exc).replace("\n", " ")
            if "no handler" in text.lower():
                results[key] = "UNHANDLED"
            elif "timed out" in text.lower():
                results[key] = "TIMEOUT (restarted)"
                sb.stop()
                sb, kicad, doc = start()
            else:
                results[key] = f"handled: {text[:160]}"
        dump()
finally:
    sb.stop()
    dump()
