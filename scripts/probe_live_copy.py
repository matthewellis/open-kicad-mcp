# SPDX-License-Identifier: Apache-2.0
"""What ``SaveCopyOfDocument`` writes when the open board has unsaved changes (KiCad 10 PCB editor).

The probe starts a private, sandboxed KiCad on a throwaway divider project that has a custom net
class (``Power``, 2 mm clearance, assigned to ``/VIN``) and a ``.kicad_dru`` rule (``/GND`` tracks
at least 0.4 mm wide). It edits the open board through IPC without saving (moves R1, adds a thin
``/GND`` track and a ``/VIN`` track that only the ``Power`` clearance flags), then:

1. writes copies with and without ``include_project`` and checks they hold the unsaved edits;
2. lists the files beside each copy and runs ``kicad-cli pcb drc`` on each, with and without the
   project's files copied in by hand, to see whether the project's rules apply;
3. reads the editor's file name and modified state and the original files' hashes before and
   after the copies, then saves normally and checks where that save went;
4. tries copies into a private temp folder, a missing nested folder, an existing file (with and
   without overwrite), a relative path and an odd extension;
5. times copies (median of several runs) on the small board and on a generated large board;
6. compares DRC and Gerber output of a copy with those of the same board saved normally.

Only the sandbox's own socket is used. A command that times out restarts the sandbox and the
edits are made again. Raw results go to the JSON file named on the command line.

Usage, from the repository root:
    OKM_TEST_SANDBOX=1 uv run python scripts/probe_live_copy.py . 10.0 out.json
    (options: --runs 7 --footprints 600 --tracks 5000 --skip-large)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

parser = argparse.ArgumentParser(description="SaveCopyOfDocument probe")
parser.add_argument("repo", type=Path)
parser.add_argument("version", help="KiCad version prefix, e.g. 10.0")
parser.add_argument("out", type=Path)
parser.add_argument("--runs", type=int, default=7)
parser.add_argument("--footprints", type=int, default=600)
parser.add_argument("--tracks", type=int, default=5000)
parser.add_argument("--skip-large", action="store_true")
args = parser.parse_args()
if os.environ.get("OKM_TEST_SANDBOX") != "1":
    sys.exit("set OKM_TEST_SANDBOX=1: this probe starts a sandboxed KiCad")

sys.path.insert(0, str(args.repo.resolve()))
from google.protobuf.empty_pb2 import Empty  # noqa: E402
from kipy import KiCad  # noqa: E402
from kipy.board import Board  # noqa: E402
from kipy.board_types import Track  # noqa: E402
from kipy.geometry import Vector2  # noqa: E402
from kipy.proto.board.board_types_pb2 import BoardLayer  # noqa: E402
from kipy.proto.common.commands import editor_commands_pb2  # noqa: E402
from kipy.proto.common.types import DocumentType  # noqa: E402

from open_kicad_mcp.kicad.sandbox import KiCadSandbox, find_sandbox_installs  # noqa: E402
from tests.fixtures.generator import FixtureProject, write_divider_project  # noqa: E402

install = next(i for i in find_sandbox_installs() if i.version.startswith(args.version))
out: dict[str, Any] = {"kicad": install.version, "cli": str(install.cli)}
WORK = Path(os.path.realpath(tempfile.mkdtemp(prefix="okm-livecopy-probe-")))
out["work"] = str(WORK)


def dump() -> None:
    args.out.write_text(json.dumps(out, indent=1, default=str))


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


def snapshot(folder: Path) -> dict[str, str]:
    """Top-level files of a folder with their hashes, and folders marked as such."""
    if not folder.is_dir():
        return {}
    return {p.name: ("<dir>" if p.is_dir() else sha(p)) for p in sorted(folder.iterdir())}


def mtimes(folder: Path) -> dict[str, int]:
    """Modification times of the project's own files, to see which a copy rewrites."""
    kinds = (".kicad_pro", ".kicad_prl", ".kicad_pcb", ".kicad_dru")
    return {p.name: p.stat().st_mtime_ns for p in folder.iterdir() if p.suffix in kinds}


def fresh(name: str) -> Path:
    """A new private folder outside any project."""
    return Path(tempfile.mkdtemp(prefix=f"{name}-", dir=WORK))


# Project with rules


DRU = """(version 1)
(rule "okm_probe_gnd_width"
\t(condition "A.NetName == '/GND'")
\t(constraint track_width (min 0.4mm)))
"""


def add_rules(fixture: FixtureProject) -> None:
    project = json.loads(fixture.project.read_text("utf-8"))
    classes = project["net_settings"]["classes"]
    power = dict(classes[0], name="Power", clearance=2.0, track_width=0.5, priority=0)
    classes.append(power)
    project["net_settings"]["netclass_patterns"] = [{"netclass": "Power", "pattern": "/VIN"}]
    fixture.project.write_text(json.dumps(project, indent=2) + "\n", "utf-8")
    fixture.folder.joinpath(f"{fixture.name}.kicad_dru").write_text(DRU, "utf-8")


def block(text: str, start: int) -> str:
    """The balanced S-expression starting at ``start``."""
    depth, i, quoted = 0, start, False
    while True:
        c = text[i]
        if quoted:
            if c == "\\":
                i += 1
            elif c == '"':
                quoted = False
        elif c == '"':
            quoted = True
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return text[start : i + 1]
        i += 1


def footprint_block(text: str, reference: str) -> str | None:
    at = text.find(f'(property "Reference" "{reference}"')
    if at < 0:
        return None
    return block(text, text.rfind("(footprint ", 0, at))


def new_uuids(text: str) -> str:
    return re.sub(r'\(uuid "[^"]+"\)', lambda _: f'(uuid "{uuid.uuid4()}")', text)


def make_large(fixture: FixtureProject, footprints: int, tracks: int) -> dict[str, int]:
    """Grow the divider board, in the file, to ``footprints`` resistors and ``tracks`` segments."""
    text = fixture.board.read_text("utf-8")
    template = footprint_block(text, "R1")
    segment = block(text, text.find("(segment"))
    if template is None:
        raise RuntimeError("the divider board has no R1")
    columns = 30
    parts = []
    for n in range(footprints):
        x, y = 120 + (n % columns) * 5.0, 120 + (n // columns) * 4.0
        body = new_uuids(template).replace("(at 120 100)", f"(at {x:g} {y:g})", 1)
        parts.append(body.replace('"Reference" "R1"', f'"Reference" "RL{n + 1}"', 1))
    nets = ("/VIN", "/OUT", "/GND")
    for n in range(tracks):
        x, y = 115 + (n % 150) * 1.0, 118 + (n // 150) * 0.6
        layer = "B.Cu" if n % 2 else "F.Cu"
        body = new_uuids(segment)
        body = re.sub(r"\(start [^)]+\)", f"(start {x:g} {y:g})", body, count=1)
        body = re.sub(r"\(end [^)]+\)", f"(end {x + 0.8:g} {y:g})", body, count=1)
        body = body.replace('(layer "F.Cu")', f'(layer "{layer}")', 1)
        parts.append(re.sub(r'\(net "[^"]+"\)', f'(net "{nets[n % 3]}")', body, count=1))
    text = text.replace("(end 127 110)", "(end 280 220)", 1)
    tail = text.rfind("(embedded_fonts")
    text = text[:tail] + "\n\t".join(parts) + "\n\t" + text[tail:]
    fixture.board.write_text(text, "utf-8")
    return {"bytes": len(text.encode()), "footprints": footprints + 3, "tracks": tracks + 5}


# kicad-cli


def cli(*cli_args: str, timeout: float = 600) -> dict[str, Any]:
    started = time.monotonic()
    try:
        done = subprocess.run(
            [str(install.cli), *cli_args],
            capture_output=True,
            text=True,
            timeout=timeout,
            env={**os.environ, "HOME": str(WORK)},
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {"exit": "timeout", "seconds": timeout}
    return {
        "exit": done.returncode,
        "seconds": round(time.monotonic() - started, 3),
        "output": (done.stdout + done.stderr)[-600:],
    }


def drc(board: Path) -> dict[str, Any]:
    reports = board.parent.with_name(f"{board.parent.name}-reports")
    reports.mkdir(exist_ok=True)
    report = reports / f"{board.stem}.drc.json"
    run = cli("pcb", "drc", "--format", "json", "--severity-all", "-o", str(report), str(board))
    if not report.is_file():
        return {"run": run}
    data = json.loads(report.read_text("utf-8"))
    found = []
    for key in ("violations", "unconnected_items", "schematic_parity"):
        for v in data.get(key, []):
            # Which item of a ratsnest pair is named varies between runs on the same file
            # (a track end or the pad under it), so unconnected items are compared by position.
            items = sorted(
                (
                    "" if key == "unconnected_items" else i.get("description", ""),
                    i.get("pos", {}).get("x"),
                    i.get("pos", {}).get("y"),
                )
                for i in v.get("items", [])
            )
            found.append((key, v.get("type"), v.get("severity"), items))
    found.sort(key=repr)
    counts: dict[str, int] = {}
    for f in found:
        counts[f[1]] = counts.get(f[1], 0) + 1
    return {
        "run": {k: v for k, v in run.items() if k != "output"},
        "counts": counts,
        "digest": hashlib.sha256(repr(found).encode()).hexdigest()[:16],
    }


VOLATILE = ("CreationDate", "G04 Created by", "%TF.ProjectId", "; #@! TF.ProjectId", "DRILL file")


def gerbers(board: Path) -> dict[str, Any]:
    folder = board.parent.with_name(f"{board.parent.name}-reports") / "gerbers"
    folder.mkdir(parents=True, exist_ok=True)
    run = cli("pcb", "export", "gerbers", "-o", str(folder) + "/", str(board))
    files = {}
    for f in sorted(folder.iterdir()):
        lines = [
            ln
            for ln in f.read_text("utf-8", "replace").splitlines()
            if not any(v in ln for v in VOLATILE)
        ]
        name = f.name.replace(board.stem, "<stem>")
        files[name] = hashlib.sha256("\n".join(lines).encode()).hexdigest()[:16]
    return {"run": {k: v for k, v in run.items() if k != "output"}, "files": files}


# The sandboxed editor


def window_titles(pid: int) -> list[str | None]:
    """Titles of one process's windows (macOS, read-only: CGWindowListCopyWindowInfo)."""
    if sys.platform != "darwin":
        return []
    import ctypes
    import ctypes.util

    cg = ctypes.cdll.LoadLibrary(ctypes.util.find_library("CoreGraphics") or "")
    cf = ctypes.cdll.LoadLibrary(ctypes.util.find_library("CoreFoundation") or "")
    ptr, utf8 = ctypes.c_void_p, 0x08000100
    cg.CGWindowListCopyWindowInfo.restype = ptr
    cg.CGWindowListCopyWindowInfo.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
    cf.CFArrayGetCount.restype = ctypes.c_long
    cf.CFArrayGetCount.argtypes = [ptr]
    cf.CFArrayGetValueAtIndex.restype = ptr
    cf.CFArrayGetValueAtIndex.argtypes = [ptr, ctypes.c_long]
    cf.CFDictionaryGetValue.restype = ptr
    cf.CFDictionaryGetValue.argtypes = [ptr, ptr]
    cf.CFStringCreateWithCString.restype = ptr
    cf.CFStringCreateWithCString.argtypes = [ptr, ctypes.c_char_p, ctypes.c_uint32]
    cf.CFStringGetCString.argtypes = [ptr, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
    cf.CFNumberGetValue.argtypes = [ptr, ctypes.c_int, ptr]
    owner = cf.CFStringCreateWithCString(None, b"kCGWindowOwnerPID", utf8)
    name = cf.CFStringCreateWithCString(None, b"kCGWindowName", utf8)
    windows = cg.CGWindowListCopyWindowInfo(0, 0)
    found: list[str | None] = []
    for i in range(cf.CFArrayGetCount(windows)):
        window = cf.CFArrayGetValueAtIndex(windows, i)
        number = ctypes.c_int64()
        cf.CFNumberGetValue(cf.CFDictionaryGetValue(window, owner), 4, ctypes.byref(number))
        if number.value != pid:
            continue
        title, text = cf.CFDictionaryGetValue(window, name), ctypes.create_string_buffer(1024)
        ok = title and cf.CFStringGetCString(title, text, 1024, utf8)
        found.append(text.value.decode() if ok else None)
    return found


def _modified_messages() -> tuple[Any, Any]:
    """Messages for a command the installed protos lack, built by name; the enum is read as int."""
    from google.protobuf import descriptor_pb2, descriptor_pool, message_factory

    f = descriptor_pb2.FileDescriptorProto(
        name="okm_probe/modified_state.proto",
        package="kiapi.common.commands",
        dependency=["common/types/base_types.proto"],
        syntax="proto3",
    )
    request = f.message_type.add(name="GetDocumentModifiedState")
    request.field.add(
        name="document",
        number=1,
        type=descriptor_pb2.FieldDescriptorProto.TYPE_MESSAGE,
        type_name=".kiapi.common.types.DocumentSpecifier",
        label=descriptor_pb2.FieldDescriptorProto.LABEL_OPTIONAL,
    )
    response = f.message_type.add(name="GetDocumentModifiedStateResponse")
    response.field.add(
        name="state",
        number=1,
        type=descriptor_pb2.FieldDescriptorProto.TYPE_INT32,
        label=descriptor_pb2.FieldDescriptorProto.LABEL_OPTIONAL,
    )
    pool = descriptor_pool.Default()
    pool.Add(f)
    return (
        message_factory.GetMessageClass(
            pool.FindMessageTypeByName("kiapi.common.commands.GetDocumentModifiedState")
        ),
        message_factory.GetMessageClass(
            pool.FindMessageTypeByName("kiapi.common.commands.GetDocumentModifiedStateResponse")
        ),
    )


MODIFIED_REQUEST, MODIFIED_RESPONSE = _modified_messages()


class Session:
    def __init__(self, fixture: FixtureProject, timeout_ms: int, start_timeout_s: float) -> None:
        self.fixture = fixture
        self.timeout_ms = timeout_ms
        self.start_timeout_s = start_timeout_s
        self.restarts = 0
        self.edits: dict[str, Any] = {}
        self.start()

    def start(self) -> None:
        self.sb = KiCadSandbox(install, self.fixture.board, start_timeout_s=90).start()
        self.kicad = KiCad(socket_path=self.sb.endpoint, kicad_token="", timeout_ms=8000)
        started = time.monotonic()
        while time.monotonic() - started < self.start_timeout_s:
            try:
                docs = self.kicad.get_open_documents(DocumentType.DOCTYPE_PCB)
                if docs:
                    self.doc = docs[0]
                    break
            except Exception:  # noqa: BLE001, S110 - not ready yet; try again
                pass
            time.sleep(2)
        else:
            raise RuntimeError("editor never listed its board")
        self.kicad = KiCad(socket_path=self.sb.endpoint, kicad_token="", timeout_ms=self.timeout_ms)
        self.board = Board(self.kicad._client, self.doc)
        self.original = self.sb.board

    def restart(self) -> None:
        self.restarts += 1
        self.sb.stop()
        self.start()
        self.edit()

    def stop(self) -> None:
        self.sb.stop()

    def step(self, results: dict[str, Any], name: str, fn: Callable[[], Any]) -> Any:
        started = time.monotonic()
        try:
            value = fn()
            results[name] = value
            return value
        except Exception as exc:  # noqa: BLE001
            text = f"{type(exc).__name__}: {exc}".replace("\n", " ")[:300]
            results[name] = {
                "error": text,
                "seconds": round(time.monotonic() - started, 3),
                "windows": [w for w in window_titles(self.sb.pid) if w],
            }
            if "timed out" in text.lower() or "ConnectionError" in text:
                results[name]["restarted"] = True
                out.setdefault("restart_log", []).append({"step": name, "error": text})
                self.restart()
            return None
        finally:
            dump()

    def documents(self) -> list[dict[str, str]]:
        docs = self.kicad.get_open_documents(DocumentType.DOCTYPE_PCB)
        return [
            {"board_filename": d.board_filename, "project": d.project.path, "name": d.project.name}
            for d in docs
        ]

    def modified(self) -> dict[str, Any]:
        """GetDocumentModifiedState (kicad-python marks it KiCad 11; its protos lack it), and the
        editor's window titles: KiCad puts ``*`` before the name of a modified board."""
        command = MODIFIED_REQUEST()
        command.document.CopyFrom(self.doc)  # type: ignore[attr-defined]
        try:
            state = self.kicad._client.send(command, MODIFIED_RESPONSE).state  # type: ignore[attr-defined]
            ipc = {0: "DMS_UNKNOWN", 1: "DMS_UNMODIFIED", 2: "DMS_MODIFIED"}.get(state, str(state))
        except Exception as exc:  # noqa: BLE001
            ipc = f"unavailable: {str(exc)[:110]}"
        titles = [t for t in window_titles(self.sb.pid) if t and "PCB Editor" in t]
        return {"ipc": ipc, "titles": titles}

    def edit(self) -> dict[str, Any]:
        """Unsaved changes: move R1 by 1 mm, add a thin /GND track and a /VIN track near R1."""
        board = self.board
        fp = next(f for f in board.get_footprints() if f.reference_field.text.value == "R1")
        fp.position = Vector2.from_xy(fp.position.x + 1_000_000, fp.position.y)
        board.update_items(fp)
        nets = {n.name: n for n in board.get_nets()}
        made = []
        for net, y, width in (("/GND", 107.0, 0.25), ("/VIN", 98.0, 0.25)):
            track = Track()
            track.start = Vector2.from_xy_mm(108.0, y)
            track.end = Vector2.from_xy_mm(124.0, y)
            track.width = int(width * 1_000_000)
            track.layer = BoardLayer.BL_F_Cu
            track.net = nets[net]
            made.extend(board.create_items(track))
        self.edits = {
            "R1_at_mm": [fp.position.x / 1e6, fp.position.y / 1e6],
            "new_track_uuids": [m.id.value for m in made],
        }
        return self.edits

    def copy(self, path: str, *, include_project: bool, overwrite: bool = True) -> dict[str, Any]:
        """One SaveCopyOfDocument, with the path sent as given (not resolved by kipy)."""
        command = editor_commands_pb2.SaveCopyOfDocument()
        command.document.CopyFrom(self.doc)
        command.path = path
        command.options.overwrite = overwrite
        command.options.include_project = include_project
        target = Path(path)
        started = time.monotonic()
        self.kicad._client.send(command, Empty)
        returned = time.monotonic() - started
        present_at_return = target.is_file()
        size, stable = -1, 0
        while time.monotonic() - started < 30 and stable < 2:
            now = target.stat().st_size if target.is_file() else -1
            stable = stable + 1 if now == size and now > 0 else 0
            size = now
            time.sleep(0.02)
        return {
            "returned_s": round(returned, 4),
            "present_at_return": present_at_return,
            "size": size,
            "files_beside": snapshot(target.parent) if target.parent.is_dir() else None,
            "windows": [w for w in window_titles(self.sb.pid) if w],
        }


LINK_SKIP = (".kicad_pro", ".kicad_dru", ".kicad_prl", ".kicad_pcb", ".lck", "-bak", ".json")


def link_siblings(original: Path, copy: Path) -> list[str]:
    """Link every input file beside the original board into the copy's folder."""
    linked = []
    for f in original.parent.iterdir():
        if f.name.endswith(LINK_SKIP) or f.name in (".history", "_autosave"):
            continue
        dest = copy.parent / f.name.replace(original.stem, copy.stem)
        if not dest.exists():
            dest.symlink_to(f)
            linked.append(f.name)
    return linked


def holds_edits(board: Path, edits: dict[str, Any]) -> dict[str, Any]:
    text = board.read_text("utf-8")
    r1 = footprint_block(text, "R1") or ""
    x, y = edits["R1_at_mm"]
    return {
        "R1_moved": f"(at {x:g} {y:g}" in r1,
        "new_tracks": [u in text for u in edits["new_track_uuids"]],
    }


def times(session: Session, results: dict[str, Any], runs: int) -> None:
    for include in (False, True):
        samples, errors = [], []
        for n in range(runs):
            target = fresh("timing") / session.original.name
            r = session.step(
                results, "last", lambda t=target, i=include: session.copy(str(t), include_project=i)
            )
            if r and "returned_s" in r:
                samples.append(r["returned_s"])
            else:
                errors.append({"run": n, **results.get("last", {})})
        results.pop("last", None)
        key = "with_project" if include else "board_only"
        results[key] = {
            "errors": errors,
            "runs_s": samples,
            "median_s": round(statistics.median(samples), 4) if samples else None,
        }
        dump()


# Small board: questions 1 to 6


NORMALIZED: dict[str, Path] = {}


def small() -> None:
    res: dict[str, Any] = {}
    out["small"] = res
    fixture = write_divider_project(WORK / "src-small" / "divider")
    add_rules(fixture)
    res["baseline_saved_drc_with_rules"] = drc(fixture.board)
    bare = fresh("bare") / fixture.board.name
    shutil.copy2(fixture.board, bare)
    res["baseline_saved_drc_board_only"] = drc(bare)

    s = Session(fixture, timeout_ms=20000, start_timeout_s=90)
    try:
        res["source_project_file"] = sha(fixture.project)
        res["original_folder_at_open"] = snapshot(s.original.parent)
        res["documents_before"] = s.step(res, "documents_before", s.documents)
        res["modified_before_edits"] = s.modified()
        clean = fresh("clean_copy") / s.original.name
        s.step(res, "copy_while_clean", lambda: s.copy(str(clean), include_project=True))
        res["modified_after_clean_copy"] = s.modified()
        res["original_mtimes_after_clean_copy"] = mtimes(s.original.parent)
        s.step(res, "edits", s.edit)
        res["modified_after_edits"] = s.modified()
        res["original_folder_after_edits"] = snapshot(s.original.parent)
        res["original_mtimes_after_edits"] = mtimes(s.original.parent)
        original_sha = sha(s.original)

        copies: dict[str, Any] = {}
        res["copies"] = copies
        variants: dict[str, Path] = {}
        for name, include in (
            ("B_board_only", False),
            ("A_with_project", True),
            ("B2_board_only_again", False),
        ):
            target = fresh(name) / s.original.name
            r = s.step(copies, name, lambda t=target, i=include: s.copy(str(t), include_project=i))
            if r:
                r["holds_edits"] = holds_edits(target, s.edits)
                r["original_folder_after"] = snapshot(s.original.parent)
                r["original_mtimes_after"] = mtimes(s.original.parent)
                r["modified_after"] = s.modified()
                variants[name] = target
        if "B_board_only" in variants:
            for name, extra in (
                ("C_board_plus_pro_dru", (".kicad_pro", ".kicad_dru")),
                ("D_board_plus_all_siblings", None),
                ("F_with_project_plus_symlinked_siblings", "link"),
            ):
                target = fresh(name) / s.original.name
                if extra == "link":  # KiCad's copy with its project, the inputs linked in
                    s.step(copies, name, lambda t=target: s.copy(str(t), include_project=True))
                    copies[name]["linked"] = link_siblings(s.original, target)
                    variants[name] = target
                    continue
                shutil.copy2(variants["B_board_only"], target)
                for f in s.original.parent.iterdir():
                    if f.name == s.original.name or f.name.endswith(("-bak", ".lck")):
                        continue
                    if extra is not None and f.suffix not in extra:
                        continue
                    dest = target.parent / f.name.replace(s.original.stem, target.stem)
                    (shutil.copytree if f.is_dir() else shutil.copy2)(f, dest)
                variants[name] = target
                copies[name] = {"files_beside": snapshot(target.parent)}
        target = fresh("E_other_stem") / "other_stem.kicad_pcb"
        r = s.step(copies, "E_other_stem", lambda: s.copy(str(target), include_project=True))
        if r:
            variants["E_other_stem"] = target
        a = variants.get("A_with_project")
        if a and a.with_suffix(".kicad_pro").is_file():
            pro = json.loads(a.with_suffix(".kicad_pro").read_text("utf-8"))
            copies["A_project_contents"] = {
                "classes": [c["name"] for c in pro["net_settings"]["classes"]],
                "patterns": pro["net_settings"].get("netclass_patterns"),
                "meta_filename": pro.get("meta", {}).get("filename"),
                "same_as_original": sha(a.with_suffix(".kicad_pro"))
                == sha(s.original.parent / f"{s.original.stem}.kicad_pro"),
                "same_as_source": sha(a.with_suffix(".kicad_pro")) == sha(fixture.project),
            }

        res["documents_after_copies"] = s.step(res, "documents_after_copies", s.documents)
        res["modified_after_copies"] = s.modified()
        res["original_folder_after_copies"] = snapshot(s.original.parent)
        res["original_board_untouched"] = sha(s.original) == original_sha

        paths: dict[str, Any] = {}
        res["paths"] = paths
        nested = fresh("nested") / "a" / "b" / s.original.name
        s.step(paths, "missing_nested_folder", lambda: s.copy(str(nested), include_project=False))
        existing = fresh("existing") / s.original.name
        existing.write_text("junk\n")
        s.step(
            paths,
            "existing_no_overwrite",
            lambda: s.copy(str(existing), include_project=False, overwrite=False),
        )
        paths["existing_no_overwrite"] = {
            **(paths.get("existing_no_overwrite") or {}),
            "still_junk": existing.read_text("utf-8", "replace") == "junk\n",
        }
        s.step(paths, "existing_overwrite", lambda: s.copy(str(existing), include_project=False))
        paths["existing_overwrite_replaced"] = existing.read_text("utf-8", "replace") != "junk\n"
        project_existing = fresh("existing_pro") / s.original.name
        project_existing.with_suffix(".kicad_pro").write_text("{}\n")
        s.step(
            paths,
            "existing_project_file_overwrite_false",
            lambda: s.copy(str(project_existing), include_project=True, overwrite=False),
        )
        paths["existing_project_file_after"] = project_existing.with_suffix(".kicad_pro").read_text(
            "utf-8"
        )[:80]
        s.step(paths, "relative_path", lambda: s.copy("rel-copy.kicad_pcb", include_project=False))
        paths["relative_found_in"] = [str(p) for p in s.sb.root.rglob("rel-copy.kicad_pcb")] + [
            str(p) for p in Path("/").glob("rel-copy.kicad_pcb")
        ]
        odd = fresh("odd_ext") / "copy.txt"
        s.step(paths, "txt_extension", lambda: s.copy(str(odd), include_project=True))
        res["modified_after_path_tests"] = s.modified()

        timing: dict[str, Any] = {}
        res["timing"] = timing
        times(s, timing, args.runs)

        res["original_board_untouched_before_save"] = sha(s.original) == original_sha
        s.step(res, "save", lambda: s.board.save() or "ok")
        time.sleep(1)
        res["documents_after_save"] = s.step(res, "documents_after_save", s.documents)
        res["modified_after_save"] = s.modified()
        res["original_changed_by_save"] = sha(s.original) != original_sha
        res["original_holds_edits_after_save"] = holds_edits(s.original, s.edits)
        res["original_folder_after_save"] = snapshot(s.original.parent)
        res["restarts"] = s.restarts
        if a:
            res["copy_A_board_equals_saved_board"] = sha(a) == sha(s.original)
            NORMALIZED["project"] = a.with_suffix(".kicad_pro")
            if sha(a) != sha(s.original):
                res["copy_A_vs_saved_diff"] = diff_lines(a, s.original)

        saved = fresh("saved_equivalent") / "divider"
        shutil.copytree(s.original.parent, saved, ignore=shutil.ignore_patterns("*.lck"))
        variants["S_saved_equivalent"] = saved / s.original.name

        # While the editor (and the project folder that links point into) still exists.
        checks: dict[str, Any] = {}
        res["checks"] = checks
        for name, board in variants.items():
            checks[name] = {"drc": drc(board), "gerbers": gerbers(board)}
            dump()
        ref = checks.get("S_saved_equivalent")
        if ref:
            res["same_as_saved"] = {
                name: {
                    # KiCad pairs clearance violations differently from run to run on the
                    # same file, so the counts by type are the comparison that holds.
                    "drc_counts": c["drc"].get("counts") == ref["drc"].get("counts"),
                    "drc_exact": c["drc"].get("digest") == ref["drc"].get("digest"),
                    "gerbers": c["gerbers"]["files"] == ref["gerbers"]["files"],
                }
                for name, c in checks.items()
            }
        dump()

        # Last, because it hangs the editor: a parent "folder" that is a file.
        blocker = fresh("file_as_folder") / "afile"
        blocker.write_text("x")
        s.step(
            paths,
            "parent_is_a_file",
            lambda: s.copy(str(blocker / "x.kicad_pcb"), include_project=False),
        )
        time.sleep(1)
        paths["parent_is_a_file_anything_written"] = [str(p) for p in blocker.parent.rglob("*")]
        healthy = fresh("after_parent_is_a_file") / s.original.name
        s.step(
            paths,
            "next_copy_after_parent_is_a_file",
            lambda: s.copy(str(healthy), include_project=False),
        )
    finally:
        s.stop()

    dump()


def diff_lines(a: Path, b: Path) -> list[str]:
    import difflib

    lines = difflib.unified_diff(
        a.read_text("utf-8").splitlines(), b.read_text("utf-8").splitlines(), lineterm="", n=0
    )
    return list(lines)[:40]


# Large board: timing


def large() -> None:
    res: dict[str, Any] = {}
    out["large"] = res
    fixture = write_divider_project(WORK / "src-large" / "divider")
    add_rules(fixture)
    res["board"] = make_large(fixture, args.footprints, args.tracks)
    if NORMALIZED.get("project"):  # a project file KiCad itself wrote, to see if copies rewrite it
        shutil.copy2(NORMALIZED["project"], fixture.project)
    res["project_file_written_by_kicad"] = bool(NORMALIZED.get("project"))
    res["saved_drc"] = drc(fixture.board)
    dump()
    started = time.monotonic()
    s = Session(fixture, timeout_ms=180000, start_timeout_s=300)
    res["open_s"] = round(time.monotonic() - started, 2)
    try:
        res["original_mtimes_at_open"] = mtimes(s.original.parent)
        s.step(res, "edits", s.edit)
        res["modified_after_edits"] = s.modified()
        timing: dict[str, Any] = {}
        res["timing"] = timing
        times(s, timing, args.runs)
        target = fresh("large_copy") / s.original.name
        r = s.step(res, "copy", lambda: s.copy(str(target), include_project=True))
        if r:
            res["copy_holds_edits"] = holds_edits(target, s.edits)
            res["linked"] = link_siblings(s.original, target)
            res["copy_drc"] = drc(target)
        res["original_mtimes_after_copies"] = mtimes(s.original.parent)
        res["modified_after_copies"] = s.modified()
        s.step(res, "save", lambda: s.board.save() or "ok")
        time.sleep(1)
        res["modified_after_save"] = s.modified()
        if r:
            res["copy_equals_saved_board"] = sha(target) == sha(s.original)
            saved = fresh("large_saved") / "divider"
            shutil.copytree(s.original.parent, saved, ignore=shutil.ignore_patterns("*.lck"))
            saved_drc = drc(saved / s.original.name)
            res["saved_equivalent_drc"] = saved_drc
            res["copy_drc_counts_same_as_saved"] = saved_drc.get("counts") == res["copy_drc"].get(
                "counts"
            )
            res["copy_drc_exact_same_as_saved"] = saved_drc.get("digest") == res["copy_drc"].get(
                "digest"
            )
            res["saved_drc_rerun_exact"] = drc(saved / s.original.name).get(
                "digest"
            ) == saved_drc.get("digest")
            copy_gerbers, saved_gerbers = gerbers(target), gerbers(saved / s.original.name)
            res["gerbers_seconds"] = [copy_gerbers["run"], saved_gerbers["run"]]
            res["copy_gerbers_same_as_saved"] = copy_gerbers["files"] == saved_gerbers["files"]
    finally:
        s.stop()
    dump()


try:
    small()
    if not args.skip_large:
        large()
finally:
    dump()
    print(json.dumps(out, indent=1, default=str)[:4000])
