# SPDX-License-Identifier: Apache-2.0
"""Project templates: save_project_as_template, and what create_project reads (A-INV-PRJ-03)."""

from __future__ import annotations

import html
import os
import re
import shutil
import sys
import uuid
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Annotated, Any

from pydantic import Field

from open_kicad_mcp.kicad.libraries import find_paths
from open_kicad_mcp.kicad.project_files import collect, file_kind, project_tree
from open_kicad_mcp.kicad.safety import backup_file
from open_kicad_mcp.kicad.sexpr import read_bytes
from open_kicad_mcp.projects import resolve_project
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import ToolInput, ToolOutput

from .archive import matching_files
from .common import ProjectPath, exists, invalid, not_found, project_name

MAX_DESCRIPTION_BYTES = 64 << 10
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


class SaveTemplateInput(ToolInput):
    project: ProjectPath
    name: Annotated[str, Field(description="Template name, used as its folder name.")]
    template_dir: Annotated[
        str | None, Field(description="Parent folder; KiCad's user template folder if unset.")
    ] = None
    title: Annotated[str | None, Field(description="Title KiCad shows; the name if unset.")] = None
    description_html: Annotated[
        str | None, Field(description="HTML fragment that describes the template, up to 64 KiB.")
    ] = None
    icon: Annotated[str | None, Field(description="A PNG file, best at 64 x 64 pixels.")] = None
    include: Annotated[
        list[str] | None,
        Field(description="Patterns of files to take instead of the design and its libraries."),
    ] = None
    exclude_outputs: Annotated[bool, Field(description="Leave out fabrication outputs.")] = True
    overwrite: bool = False


class SaveTemplateOutput(ToolOutput):
    template: dict[str, Any]
    skipped: list[dict[str, str]]
    changed: bool


async def save_project_as_template(args: SaveTemplateInput, ctx: ToolContext) -> SaveTemplateOutput:
    files = resolve_project(args.project, ctx.settings)
    name = project_name(args.name)
    parent = await _user_folder(ctx) if args.template_dir is None else Path(args.template_dir)
    parent = resolve_path(str(parent), ctx.settings)
    target = parent / name
    if target == files.directory or target in files.directory.parents:
        raise invalid("template_dir", "The template would replace the project.", "same_folder")
    pages = {"meta/info.html": _info_page(args.title or name, args.description_html)}
    if args.icon is not None:
        pages["meta/icon.png"] = _icon(args.icon, ctx)
    if target.exists():
        if not args.overwrite or not (target / "meta").is_dir():
            raise exists([target], "template_exists")
        if target.is_symlink():
            raise invalid("name", "The existing template is a symbolic link.", "symlink")

    skipped: list[dict[str, str]] = []
    copies: dict[str, Path] = {}
    if args.include is None:
        kinds = ("design", "libraries", *(() if args.exclude_outputs else ("fabrication",)))
        content = collect(files, kinds, allowed_roots=ctx.settings.allowed_roots)
        for missing in content.missing.values():
            reason = "outside_project" if missing.outside_project else "missing"
            skipped.append({"path": missing.path, "reason": reason})
        chosen = list(content.files)
    else:
        chosen = [files.project_file, *matching_files(files.directory, args.include, "include")]
    for path in dict.fromkeys(chosen):
        relative = path.relative_to(files.directory).as_posix()
        if args.include is None and path.suffix == ".kicad_prl":
            skipped.append({"path": relative, "reason": "local_settings"})
        elif args.exclude_outputs and file_kind(path) in {"gerber", "drill", "assembly"}:
            skipped.append({"path": relative, "reason": "fabrication_output"})
        elif relative in pages:
            skipped.append({"path": relative, "reason": "replaced_by_template_page"})
        else:
            copies[relative] = path

    parent.mkdir(parents=True, exist_ok=True)
    staged = parent / f".{uuid.uuid4().hex}.okm"
    try:
        for relative, path in copies.items():
            (staged / relative).parent.mkdir(parents=True, exist_ok=True)
            (staged / relative).write_bytes(read_bytes(path))
        for relative, data in pages.items():
            (staged / relative).parent.mkdir(parents=True, exist_ok=True)
            (staged / relative).write_bytes(data)
        _publish(staged, target, ctx)
    finally:
        shutil.rmtree(staged, ignore_errors=True)
    roles = {"meta/info.html": "info", "meta/icon.png": "icon"}
    listing = [
        {"path": str(target / r), "role": roles.get(r) or file_kind(Path(r))}
        for r in (*copies, *pages)
    ]
    return SaveTemplateOutput(
        template={
            "name": name,
            "path": str(target),
            "meta_dir": str(target / "meta"),
            "files": listing,
        },
        skipped=skipped,
        changed=True,
    )


def _publish(staged: Path, target: Path, ctx: ToolContext) -> None:
    """Move the finished folder into place. An old template is backed up, then removed."""
    if not target.exists():
        staged.rename(target)
        return
    for path in project_tree(target):
        backup_file(path, ctx.settings.backup_policy)
    aside = target.with_name(f".{uuid.uuid4().hex}.okm")
    target.rename(aside)
    try:
        staged.rename(target)
    except OSError:
        aside.rename(target)
        raise
    shutil.rmtree(aside, ignore_errors=True)


def _icon(raw: str, ctx: ToolContext) -> bytes:
    path = resolve_path(raw, ctx.settings)
    if not path.is_file():
        raise not_found("icon", path)
    data = read_bytes(path)
    if not data.startswith(PNG_SIGNATURE) or data[12:16] != b"IHDR":
        raise invalid("icon", "The icon is not a PNG file.", "not_a_png")
    size = int.from_bytes(data[16:20]), int.from_bytes(data[20:24])
    if size != (64, 64):
        ctx.warn("icon_not_64px", f"KiCad shows icons at 64 x 64; this one is {size[0]}x{size[1]}.")
    return data


def _info_page(title: str, description: str | None) -> bytes:
    if len((description or "").encode()) > MAX_DESCRIPTION_BYTES:
        raise invalid("description_html", "The description is longer than 64 KiB.", "too_long")
    body = _Sanitiser.clean(description or "")
    return (
        '<html>\n  <head>\n    <meta charset="utf-8">\n'
        f"    <title>{html.escape(title)}</title>\n  </head>\n"
        f"  <body>\n{body}\n  </body>\n</html>\n"
    ).encode()


class _Sanitiser(HTMLParser):
    """Rebuilds an HTML fragment without anything that can run code or load another page."""

    DROPPED = frozenset({"script", "iframe", "object"})  # with everything inside
    DROPPED_TAGS = frozenset({"embed", "base", "link", "meta", "html", "head", "body", "title"})

    def __init__(self) -> None:
        super().__init__()
        self.out: list[str] = []
        self.depth = 0

    @classmethod
    def clean(cls, text: str) -> str:
        parser = cls()
        parser.feed(text)
        parser.close()
        return "".join(parser.out)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self.DROPPED:
            self.depth += 1
        elif not self.depth and tag not in self.DROPPED_TAGS:
            kept = "".join(
                f" {name}" if value is None else f' {name}="{html.escape(value)}"'
                for name, value in attrs
                if not name.startswith("on") and not _runs_code(value or "")
            )
            self.out.append(f"<{tag}{kept}>")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag not in self.DROPPED:
            self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        if tag in self.DROPPED:
            self.depth = max(0, self.depth - 1)
        elif not self.depth and tag not in self.DROPPED_TAGS:
            self.out.append(f"</{tag}>")

    def handle_data(self, data: str) -> None:
        if not self.depth:
            self.out.append(html.escape(data, quote=False))


def _runs_code(value: str) -> bool:
    # Browsers ignore white space and control characters inside the scheme.
    return bool(re.search(r"(java|vb)script:", re.sub(r"[\x00-\x20\x7f-\xa0]", "", value), re.I))


# Reading templates ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Template:
    folder: Path
    #: The stem of the template's project file, which is also the name in its symbol instances.
    name: str
    files: dict[str, Path]


async def _user_folder(ctx: ToolContext) -> Path:
    """KICAD_USER_TEMPLATE_DIR, or the folder KiCad uses when it is not set."""
    version = await ctx.kicad.cli_version()
    major = int(version.split(".")[0]) if version else None
    paths = find_paths(ctx.kicad.cli().path, major)
    if configured := paths.variable("KICAD_USER_TEMPLATE_DIR"):
        return Path(configured)
    release = f"{major}.0" if major else paths.config_dir.name if paths.config_dir else "10.0"
    home, mac_or_windows = Path.home(), sys.platform in {"darwin", "win32"}
    documents = home / "Documents" if mac_or_windows else home / ".local/share"
    documents = Path(os.environ.get("KICAD_DOCUMENTS_HOME") or documents)
    return documents / ("KiCad" if mac_or_windows else "kicad") / release / "template"


async def find_template(raw: str, ctx: ToolContext) -> Template:
    """A template by name, from KiCad's folder and then the user's, or by its path."""
    searched: list[Path] = []
    if "/" in raw or "\\" in raw or raw.startswith("~"):
        searched.append(resolve_path(raw, ctx.settings))
    elif raw.strip(". ") and "\0" not in raw:
        stock = find_paths(ctx.kicad.cli().path).stock.get("TEMPLATE")
        searched += [f / raw for f in (stock, await _user_folder(ctx)) if f is not None]
    folder = next((f for f in searched if f.is_dir()), None)
    if folder is None:
        error = not_found("template", raw)
        error.fields["searched"] = [str(f) for f in searched]
        raise error
    folder = folder.resolve()
    projects = [p for p in folder.glob("*.kicad_pro") if p.is_file()]
    if len(projects) != 1:
        raise invalid(
            "template", "A template must hold exactly one .kicad_pro file.", "not_a_template"
        )
    files = {
        relative: path
        for path in project_tree(folder)
        if not (relative := path.relative_to(folder).as_posix()).startswith("meta/")
    }
    return Template(folder, projects[0].stem, files)
