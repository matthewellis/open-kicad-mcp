# SPDX-License-Identifier: Apache-2.0
"""Project resolution shared by every domain (A-PRJ-01)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .errors import ErrorKind, OkmError
from .settings import Settings, resolve_path


@dataclass(frozen=True)
class ProjectFiles:
    """The file set of a project; optional files may not exist."""

    project_file: Path
    stem_mismatch: bool = False

    @property
    def name(self) -> str:
        return self.project_file.stem

    @property
    def directory(self) -> Path:
        return self.project_file.parent

    @property
    def roles(self) -> dict[str, Path]:
        base = self.directory
        return {
            "project_file": self.project_file,
            "root_schematic": base / f"{self.name}.kicad_sch",
            "board": base / f"{self.name}.kicad_pcb",
            "local_settings": base / f"{self.name}.kicad_prl",
            "custom_rules": base / f"{self.name}.kicad_dru",
            "sym_lib_table": base / "sym-lib-table",
            "fp_lib_table": base / "fp-lib-table",
        }


def _missing(path: Path) -> OkmError:
    return OkmError(
        ErrorKind.NOT_FOUND,
        "No KiCad project was found.",
        what="project_file",
        name=path.name,
        path=str(path),
    )


def resolve_project(raw: str, settings: Settings) -> ProjectFiles:
    """Resolve a ``.kicad_pro``, a project directory, or a schematic or board of the project."""
    path = resolve_path(raw, settings)
    if path.suffix not in {"", ".kicad_pro", ".kicad_sch", ".kicad_pcb"} and not path.is_dir():
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "Expected a .kicad_pro, .kicad_sch or .kicad_pcb file, or a project directory.",
            field="project",
            reason="unsupported_extension",
        )
    if path.suffix == ".kicad_pro" and not path.is_dir():
        if not path.is_file():
            raise _missing(path)
        return ProjectFiles(path)
    if path.is_dir():
        folder, is_document = path, False
    else:
        if not path.is_file():
            raise _missing(path)
        sibling = path.with_suffix(".kicad_pro")
        if sibling.is_file():
            return ProjectFiles(sibling)
        folder, is_document = path.parent, True
    found = sorted(p for p in folder.glob("*.kicad_pro") if p.is_file())
    if len(found) == 1:
        # A symlinked project file must not lead outside the allowed roots.
        return ProjectFiles(resolve_path(str(found[0]), settings), stem_mismatch=is_document)
    if found and not is_document:
        raise OkmError(
            ErrorKind.AMBIGUOUS_TARGET,
            "The directory holds several projects.",
            target=str(folder),
            candidates=[str(p) for p in found],
        )
    raise _missing(path)
