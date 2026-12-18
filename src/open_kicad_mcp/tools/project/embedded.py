# SPDX-License-Identifier: Apache-2.0
"""manage_embedded_files (A-INV-PRJ-05)."""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Annotated, Literal

from kipy.board import Board
from kipy.common_types import EmbeddedFile as LiveFile
from kipy.proto.common.types.embedded_files_pb2 import EmbeddedFileType
from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import file_revision
from open_kicad_mcp.kicad import embedded_files, formats
from open_kicad_mcp.kicad.board import BoardDoc, BoardEdit, edit_board, read_board
from open_kicad_mcp.kicad.board.access import route_board
from open_kicad_mcp.kicad.embedded_files import URI, EmbeddedFile, FileKind
from open_kicad_mcp.kicad.formats import FileType
from open_kicad_mcp.kicad.json_file import dump_json, get_at, parse_json, set_at
from open_kicad_mcp.kicad.libraries import KiCadPaths, find_paths
from open_kicad_mcp.kicad.safety import FileChange
from open_kicad_mcp.kicad.sexpr import Document, Node, parse, read_bytes, sym
from open_kicad_mcp.kicad.system_fonts import find_font
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from .common import invalid, not_found, refuse_open, write_files

TYPES = {
    ".kicad_sch": FileType.SCHEMATIC,
    ".kicad_pcb": FileType.BOARD,
    ".kicad_sym": FileType.SYMBOL_LIBRARY,
    ".kicad_mod": FileType.FOOTPRINT,
}
#: The setting of a project file that names the drawing sheet.
SHEET_SETTINGS = {
    FileType.SCHEMATIC: ("schematic", "page_layout_descr_file"),
    FileType.BOARD: ("pcbnew", "page_layout_descr_file"),
}
MODELS = (".step", ".stp", ".stpz", ".step.gz", ".stp.gz", ".wrl", ".wrz", ".iges", ".igs")
EXTENSIONS: dict[FileKind, tuple[str, ...]] = {
    "font": (".ttf", ".otf", ".ttc", ".woff", ".woff2"),
    "datasheet": (".pdf",),
    "model": MODELS,
    "worksheet": (".kicad_wks",),
}
#: The first KiCad whose API has the commands for embedded files.
LIVE_SINCE = (10, 0, 7)

ReferencedKind = Literal["model", "font", "worksheet"]


class EmbeddedInput(ToolInput):
    file: Annotated[
        str, Field(description="A .kicad_sch, .kicad_pcb, .kicad_sym or .kicad_mod file.")
    ]
    symbol: Annotated[
        str | None, Field(description="Symbol in the library. Needed for a .kicad_sym file.")
    ] = None
    action: Annotated[
        Literal["list", "add", "extract", "remove", "embed_referenced"],
        Field(
            description="embed_referenced embeds the files that the document uses from elsewhere."
        ),
    ]
    path: Annotated[str | None, Field(description="add: the file to embed, up to 64 MiB.")] = None
    name: Annotated[
        str | None,
        Field(
            description="Embedded name, used as kicad-embed://<name>. Needed for extract and "
            "remove; add takes the name of the file if unset."
        ),
    ] = None
    kind: Annotated[
        FileKind | None, Field(description="add: type of the file; from its extension if unset.")
    ] = None
    output: Annotated[
        str | None,
        Field(description="extract: new file, or an existing directory. Never overwrites."),
    ] = None
    referenced_kinds: Annotated[
        list[ReferencedKind], Field(min_length=1, description="embed_referenced: what to embed.")
    ] = ["model", "font", "worksheet"]
    rewrite_references: Annotated[
        bool,
        Field(description="embed_referenced: point the references at the embedded files."),
    ] = True
    expected_revision: Annotated[
        str | None, Field(description="Fail with conflict if the file's revision differs.")
    ] = None


class EmbeddedInfo(Record):
    name: str
    kind: str
    size_bytes: Annotated[int | None, Field(description="null when the content is damaged.")]
    sha256: str | None
    compressed: bool = True


class Rewritten(Record):
    item: str
    old: str
    new: str


class Unresolved(Record):
    reference: str
    reason: str


class Written(Record):
    path: str
    size: int


class EmbeddedOutput(ToolOutput):
    files: list[EmbeddedInfo]
    added: list[str] = []
    removed: list[str] = []
    rewritten_references: list[Rewritten] = []
    unresolved: list[Unresolved] = []
    written: list[Written] = []
    revision: str | None
    source: Literal["file", "live"] = "file"
    changed: bool = False


async def manage_embedded_files(args: EmbeddedInput, ctx: ToolContext) -> EmbeddedOutput:
    path = resolve_path(args.file, ctx.settings)
    file_type = TYPES.get(path.suffix)
    if file_type is None:
        raise invalid("file", f"Expected one of {', '.join(TYPES)}.", "unsupported_extension")
    if not path.is_file():
        raise not_found("file", path)
    if (args.symbol is None) == (file_type is FileType.SYMBOL_LIBRARY):
        raise invalid("symbol", "Give a symbol for a .kicad_sym file, and only then.", "symbol")
    needed = {"add": ("path",), "extract": ("name", "output"), "remove": ("name",)}
    for field in needed.get(args.action, ()):
        if getattr(args, field) is None:
            raise invalid(field, f"The action {args.action} needs {field}.", "missing")

    if args.action in {"list", "extract"}:
        return await _read(args, path, file_type, ctx)
    if args.action == "embed_referenced":
        return await _embed_referenced(args, path, file_type, ctx)
    new = _file_to_add(args, ctx) if args.action == "add" else None
    if file_type is FileType.BOARD:
        return await _edit_board(args, new, ctx)
    await refuse_open(ctx, [path])
    target = _Target(path, args)
    _apply(target.owner, args, new)
    return _finish(_save(target, {}, ctx), args, new, ctx)


class _Target:
    """A closed document, and the part of it that owns the embedded files."""

    def __init__(self, path: Path, args: EmbeddedInput) -> None:
        self.path = path
        self.symbol = args.symbol
        self.data = read_bytes(path)
        self.revision = file_revision(self.data)
        if args.expected_revision not in (None, self.revision):
            raise _conflict(path, args.expected_revision, self.revision)
        self.document = parse(self.data, path=path)
        info = formats.inspect(self.document, path=path)
        if info.file_type is not TYPES[path.suffix]:
            raise invalid("file", f"{path.name} does not hold what its name says.", "kind_mismatch")
        if args.action != "list" and not info.supports("embedded_files"):
            raise OkmError(
                ErrorKind.UNSUPPORTED_CAPABILITY,
                f"{path.name} is from before KiCad 9, which cannot embed files.",
                capability="fmt_embedded_files",
                required_version="9",
                hint="Open the file in KiCad 9 or later and save it.",
            )
        if args.action not in {"list", "extract"}:
            info.require_writable()
        self.owner = self.owner_in(self.document)

    def owner_in(self, document: Document) -> Node:
        if self.symbol is None:
            return document.root
        found = next((s for s in document.root.find_all("symbol") if s.get(0) == self.symbol), None)
        if found is None:
            raise OkmError(
                ErrorKind.NOT_FOUND,
                f"{self.path.name} has no symbol {self.symbol}.",
                what="symbol",
                name=self.symbol,
            )
        return found


def _conflict(path: Path, expected: str | None, current: str) -> OkmError:
    return OkmError(
        ErrorKind.CONFLICT,
        f"{path.name} changed since it was read.",
        reason="revision_mismatch",
        paths=[str(path)],
        expected_revision=expected,
        current_revision=current,
    )


# Reading ----------------------------------------------------------------------------------------


async def _read(
    args: EmbeddedInput, path: Path, file_type: FileType, ctx: ToolContext
) -> EmbeddedOutput:
    source: Literal["file", "live"] = "file"
    if file_type is FileType.BOARD:
        board = await read_board(ctx, str(path))
        owner, revision = board.board.root, board.board.revision
        source = "live" if board.source == "live" else "file"
        if args.expected_revision not in (None, revision):
            raise _conflict(path, args.expected_revision, revision)
    else:
        target = _Target(path, args)
        owner, revision = target.owner, target.revision
    result = EmbeddedOutput(files=_describe(owner, ctx), revision=revision, source=source)
    if args.action == "extract":
        assert args.name is not None
        assert args.output is not None
        file = embedded_files.find(owner, args.name)
        output = resolve_path(args.output, ctx.settings)
        if output.is_dir():
            made = embedded_files.extract(file, output)
        else:
            made = embedded_files.extract(file, output.parent, output.name)
        result.written = [Written(path=str(made), size=made.stat().st_size)]
    return result


def _describe(owner: Node, ctx: ToolContext) -> list[EmbeddedInfo]:
    """Every entry. A damaged one is listed too, so that it can be removed."""
    found: list[EmbeddedInfo] = []
    left = embedded_files.MAX_TOTAL_BYTES
    for file in embedded_files.read(owner):
        info = EmbeddedInfo(name=file.name, kind=file.kind, size_bytes=None, sha256=None)
        try:
            data = embedded_files.unpack(file, limit=min(left, embedded_files.MAX_FILE_BYTES))
        except OkmError as exc:
            ctx.warn("embedded_file_unreadable", exc.message)
        else:
            left -= len(data)
            info.size_bytes, info.sha256 = len(data), hashlib.sha256(data).hexdigest()
        found.append(info)
    return found


# Adding and removing ----------------------------------------------------------------------------


def _file_to_add(args: EmbeddedInput, ctx: ToolContext) -> EmbeddedFile:
    assert args.path is not None
    path = resolve_path(args.path, ctx.settings)
    if not path.is_file():
        raise not_found("path", path)
    return _pack(path, args.kind or kind_of(path), args.name)


def kind_of(path: Path) -> FileKind:
    name = path.name.lower()
    for kind, ends in EXTENSIONS.items():
        if name.endswith(ends):
            return kind
    return "other"


def _pack(path: Path, kind: FileKind, name: str | None = None) -> EmbeddedFile:
    if path.stat().st_size > embedded_files.MAX_FILE_BYTES:
        raise invalid("path", f"{path.name} is larger than 64 MiB.", "too_large")
    return embedded_files.pack(path.name if name is None else name, kind, read_bytes(path))


def _apply(owner: Node, args: EmbeddedInput, new: EmbeddedFile | None) -> None:
    if new is None:
        assert args.name is not None
        embedded_files.remove(owner, args.name)
    else:
        _add(owner, new)


def _add(owner: Node, file: EmbeddedFile) -> None:
    embedded_files.add(owner, file)
    if file.kind == "font":  # otherwise KiCad drops the font when it saves
        owner.set_child("embedded_fonts", sym("yes"))


def _entries(owner: Node) -> list[tuple[str, str, str]]:
    return sorted((f.name, f.kind, f.checksum) for f in embedded_files.read(owner))


async def _edit_board(
    args: EmbeddedInput, new: EmbeddedFile | None, ctx: ToolContext
) -> EmbeddedOutput:
    """Through KiCad when it has the board open, otherwise in the file."""

    def send(board: Board) -> None:
        if new is None:
            kept = [f for f in board.get_embedded_files().files if f.name != args.name]
            board.set_embedded_files(kept)
            return
        file = LiveFile()
        file.name, file.data = new.name, new.packed.encode("ascii")
        file.type = EmbeddedFileType.Value(f"EFT_{new.kind.upper()}")
        board.add_embedded_files(file)

    def change(board: BoardDoc) -> None:
        _apply(board.root, args, new)

    def plan(edit: BoardEdit) -> None:
        if edit.live and (edit.version is None or edit.version < LIVE_SINCE):
            raise _open_board(args.file, "only KiCad 10.0.7 and later can do this in an open board")
        fonts = edit.board.root.value_of("embedded_fonts")
        if edit.live and new is not None and new.kind == "font" and fonts != "yes":
            raise _open_board(args.file, "its option to embed fonts is off")
        edit.set(
            change,
            read=lambda board: _entries(board.root),
            send=send,
            capability="ipc_embedded_files",
        )

    done = await edit_board(
        ctx,
        args.file,
        plan,
        operation="manage_embedded_files",
        expected_revision=args.expected_revision,
    )
    result = EmbeddedOutput(
        files=_describe(done.board.root, ctx),
        revision=done.board.revision,
        source=done.source,
        changed=done.changed,
    )
    return _finish((result, done.board.root), args, new, ctx)


def _open_board(raw: str, problem: str) -> OkmError:
    name = Path(raw).name
    return OkmError(
        ErrorKind.NOT_PERMITTED,
        f"KiCad has {name} open, and {problem}.",
        reason="file_open_in_kicad",
        capability="ipc_embedded_files",
        hint=f"Close {name} in KiCad and retry.",
        path=raw,
    )


def _save(
    target: _Target, others: dict[Path, tuple[bytes, bytes]], ctx: ToolContext
) -> tuple[EmbeddedOutput, Node]:
    """Write the document, and ``others`` as (before, after), in one undoable edit."""
    data = target.document.to_bytes()
    after = target.owner_in(parse(data, path=target.path))
    if _entries(after) != _entries(target.owner):
        raise OkmError(
            ErrorKind.READBACK_MISMATCH,
            "The embedded files do not read back as planned. Nothing was written.",
            operation="manage_embedded_files",
        )
    changes = [FileChange(target.path, target.revision, data)]
    changes += [FileChange(p, file_revision(old), new) for p, (old, new) in others.items()]
    changes = [c for c in changes if c.before != c.after]
    if changes:
        write_files(ctx, target.path.parent, changes, "manage_embedded_files")
    result = EmbeddedOutput(
        files=_describe(after, ctx), revision=file_revision(data), changed=bool(changes)
    )
    return result, after


def _finish(
    saved: tuple[EmbeddedOutput, Node],
    args: EmbeddedInput,
    new: EmbeddedFile | None,
    ctx: ToolContext,
) -> EmbeddedOutput:
    result, owner = saved
    if new is not None:
        result.added = [new.name]
        return result
    assert args.name is not None
    result.removed = [args.name]
    uri = URI + args.name
    users = [node.head for node in owner.walk() if any(a.value == uri for a in node.atoms())]
    path = resolve_path(args.file, ctx.settings)
    if setting := _sheet_setting(path):
        project, data, key = setting
        if get_at(parse_json(data, project), key) == uri:
            users.append(f"{project.name} {'.'.join(key)}")
    if users:
        ctx.warn(
            "dangling_embed_reference",
            f"{len(users)} references still name {uri}: {', '.join(dict.fromkeys(users))}.",
        )
    return result


# Embedding what is referenced -------------------------------------------------------------------


async def _embed_referenced(
    args: EmbeddedInput, path: Path, file_type: FileType, ctx: ToolContext
) -> EmbeddedOutput:
    if file_type is FileType.BOARD:
        route = await route_board(ctx.kicad.ipc(), path)
        if route.refusal is not None:
            raise route.refusal
        if route.write == "live":
            raise _open_board(args.file, "its API cannot rewrite the references")
    setting = _sheet_setting(path) if "worksheet" in args.referenced_kinds else None
    await refuse_open(ctx, [path, *([setting[0]] if setting else [])])
    target = _Target(path, args)
    version = await ctx.kicad.cli_version()
    paths = find_paths(ctx.kicad.cli().path, int(version.split(".")[0]) if version else None)
    work = _Embedder(target, args.rewrite_references, paths, ctx)
    others: dict[Path, tuple[bytes, bytes]] = {}

    if "model" in args.referenced_kinds:
        for label, node in _models(target.document.root):
            old = node.get(0) or ""

            def point_model(new: str, node: Node = node) -> None:
                node.set(0, new)

            work.embed(label, old, "model", point_model)
    if "font" in args.referenced_kinds:
        faces = {
            (face, font.value_of("bold") == "yes", font.value_of("italic") == "yes"): None
            for font in target.owner.walk()
            if font.head == "font" and (face := font.value_of("face"))
        }
        for face, bold, italic in faces:
            work.embed_font(face, bold, italic)
    if setting:
        project, data, key = setting
        body = parse_json(data, project)

        def point_sheet(new: str) -> None:
            set_at(body, key, new)
            others[project] = (data, dump_json(body, data))

        sheet = get_at(body, key)
        if isinstance(sheet, str) and sheet:
            work.embed(f"{project.name} {'.'.join(key)}", sheet, "worksheet", point_sheet)

    result, _ = _save(target, others, ctx)
    result.added, result.rewritten_references = work.added, work.rewritten
    result.unresolved = list(work.unresolved.values())
    return result


def _models(root: Node) -> Iterator[tuple[str, Node]]:
    """The 3D models of a board or footprint, with a name for the footprint."""
    for footprint in [root, *root.find_all("footprint")]:
        references = (p.get(1) for p in footprint.find_all("property") if p.get(0) == "Reference")
        name = next(references, None) or footprint.get(0) or ""
        for model in footprint.find_all("model"):
            yield f"footprint {name}", model


def _sheet_setting(path: Path) -> tuple[Path, bytes, tuple[str, ...]] | None:
    """The project file of a root schematic or board, its content, and the setting's key."""
    key = SHEET_SETTINGS.get(TYPES[path.suffix])
    project = path.with_suffix(".kicad_pro")
    return None if key is None or not project.is_file() else (project, read_bytes(project), key)


class _Embedder:
    """Embeds each referenced file once."""

    def __init__(self, target: _Target, rewrite: bool, paths: KiCadPaths, ctx: ToolContext) -> None:
        self.target, self.rewrite, self.paths, self.ctx = target, rewrite, paths, ctx
        self.names: dict[Path, str] = {}
        self.added: list[str] = []
        self.rewritten: list[Rewritten] = []
        self.unresolved: dict[str, Unresolved] = {}

    def embed(
        self, item: str, reference: str, kind: ReferencedKind, point: Callable[[str], None]
    ) -> None:
        if not reference or reference.startswith(URI):
            return
        try:
            path = self._resolve(reference)
            if kind_of(path) != kind:
                raise invalid("file", f"{path.name} is not a {kind}.", "wrong_file_type")
            uri = URI + self._embed(path, kind)
        except OkmError as exc:
            self._fail(reference, exc)
            return
        if self.rewrite:
            point(uri)
            self.rewritten.append(Rewritten(item=item, old=reference, new=uri))

    def embed_font(self, face: str, bold: bool, italic: bool) -> None:
        """Texts keep the name of the font, because KiCad looks in the embedded fonts too."""
        font = find_font(face, bold=bold, italic=italic)
        try:
            if font is None:
                raise invalid("font", f"The font {face} is not installed.", "font_not_installed")
            if not font.embeddable:
                raise invalid("font", f"The font {face} forbids it.", "embedding_not_permitted")
            self._embed(font.path, "font")
        except OkmError as exc:
            self._fail(face, exc)

    def _fail(self, reference: str, error: OkmError) -> None:
        reason = error.reason or str(error.kind)
        self.unresolved.setdefault(reference, Unresolved(reference=reference, reason=reason))

    def _resolve(self, reference: str) -> Path:
        folder = self.target.path.parent
        in_project = self.target.path.suffix in {".kicad_pcb", ".kicad_sch"}
        variables = {"KIPRJMOD": str(folder)} if in_project else {}
        text, unknown = self.paths.expand(reference, variables)
        if unknown:
            raise invalid("file", f"{', '.join(unknown)} has no value.", "unknown_variable")
        stock = self.paths.stock.get("3DMODEL")
        for base in (folder if in_project else None, stock):
            if base is None and not Path(text).is_absolute():
                continue
            path = resolve_path(
                text, self.ctx.settings, base=base, extra_roots=(stock,) if stock else ()
            )
            if path.is_file():
                return path
        raise not_found("file", text)

    def _embed(self, path: Path, kind: FileKind) -> str:
        """The embedded name of ``path``. A file that is already embedded is not added again."""
        if path in self.names:
            return self.names[path]
        owner = self.target.owner
        present = {f.name: f.checksum for f in embedded_files.read(owner)}
        name, number = path.name, 1
        file = _pack(path, kind)
        while name in present and present[name] != file.checksum:
            number += 1
            name = f"{path.stem}-{number}{path.suffix}"
        if name not in present:
            _add(owner, EmbeddedFile(name, kind, file.packed, file.checksum))
            self.added.append(name)
        self.names[path] = name
        return name
