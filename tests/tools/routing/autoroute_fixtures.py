# SPDX-License-Identifier: Apache-2.0
"""A board ready for Specctra export, hand-written sessions, and a stand-in for Freerouting.

Freerouting is never run in tests: ``FakeRouter`` answers in its place, as Java and as the
router, and writes a session file that we wrote by hand.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from open_kicad_mcp.kicad import freerouting as fr
from open_kicad_mcp.kicad.board import BoardDoc
from open_kicad_mcp.kicad.sexpr import Node
from tests.fixtures.generator import FixtureProject, write_divider_project
from tests.helpers import Tools
from tests.tools.export_manufacturing.fixtures import edit_project
from tests.tools.verification.fixtures import edit_board_file

#: mm to session units (resolution um 10).
UNIT = 10000


def routable(folder: Path, major: int = 10, *, edge: float | None = 0.5) -> FixtureProject:
    """The divider without its tracks, with a copper-to-edge clearance."""
    fixture = write_divider_project(folder, major=major)

    def strip(doc: BoardDoc) -> None:
        for node in [n for n in doc.root.nodes() if n.head in ("segment", "via", "arc")]:
            doc.root.remove(node)

    edit_board_file(fixture.board, strip)
    if edge is not None:
        edit_project(
            fixture,
            lambda d: d["board"]["design_settings"]["rules"].update(min_copper_edge_clearance=edge),
        )
    return fixture


def _xy(x: float, y: float) -> str:
    return f"{round(x * UNIT)} {round(-y * UNIT)}"


def wire(layer: str, points: Sequence[tuple[float, float]], width: float = 0.2) -> str:
    coords = " ".join(_xy(*p) for p in points)
    return f"(wire (path {layer} {round(width * UNIT)} {coords}))"


def via(x: float, y: float, padstack: str = "via_600x300") -> str:
    return f"(via {padstack} {_xy(x, y)})"


#: Routes every net of the divider: /GND through a via, the others on the front.
DIVIDER_ROUTES: dict[str, list[str]] = {
    "/VIN": [wire("F.Cu", [(110, 100), (119, 100)])],
    "/OUT": [
        wire("F.Cu", [(110, 102.54), (121, 102.54), (121, 100)]),
        wire("F.Cu", [(121, 102.54), (121, 105.08)]),
    ],
    "/GND": [
        wire("B.Cu", [(110, 105.08), (115, 105.08)]),
        via(115, 105.08),
        wire("F.Cu", [(115, 105.08), (119, 105.08)]),
    ],
}

PLACES = {"J1": (110, 100), "R1": (120, 100), "R2": (120, 105.08)}


def session(
    routes: Mapping[str, Sequence[str]] | None = None,
    *,
    stem: str = "out",
    places: Mapping[str, tuple[float, float]] | None = None,
    extra_library: str = "",
) -> str:
    """A Specctra session as Freerouting writes one, for the divider exported as ``stem``."""
    routes = DIVIDER_ROUTES if routes is None else routes
    places = PLACES if places is None else places
    components = "\n".join(
        f"    (component {ref}_image (place {ref} {_xy(*at)} front 0))"
        for ref, at in places.items()
    )
    nets = "\n".join(
        f"      (net {name}\n" + "\n".join(f"        {item}" for item in items) + ")"
        for name, items in routes.items()
    )
    return f"""(session {stem}.ses
  (base_design {stem}.dsn)
  (placement
    (resolution um 10)
{components}
  )
  (was_is)
  (routes
    (resolution um 10)
    (parser
      (string_quote ")
      (host_cad "KiCad's Pcbnew")
      (host_version "test")
    )
    (library_out
      (padstack via_600x300
        (shape (circle F.Cu 6000 0 0))
        (shape (circle B.Cu 6000 0 0))
        (attach off)
      ){extra_library}
    )
    (network_out
{nets}
    )
  )
)
"""


@dataclass
class FakeRouter:
    """Stands in for Java and Freerouting; records every command."""

    ses: str | None = None
    java_version: str = 'openjdk version "21.0.2" 2024-01-16'
    version_output: str = "Freerouting v2.1.0"
    exit_code: int = 0
    timed_out: bool = False
    log: str = "Auto-routing completed."
    sessions: list[str] = field(default_factory=list[str])
    commands: list[list[str]] = field(default_factory=list[list[str]])
    envs: list[dict[str, str]] = field(default_factory=list[dict[str, str]])

    def __call__(
        self, command: Sequence[str], env: Mapping[str, str], cwd: Path, timeout_s: float
    ) -> fr.Ran:
        self.commands.append(list(command))
        self.envs.append(dict(env))
        if command[-1] == "-version":
            if not Path(command[0]).is_file():
                return fr.Ran(None, b"", b"No such file or directory")
            return fr.Ran(0, b"", self.java_version.encode())
        if command[-1] == "--version":
            return fr.Ran(0, self.version_output.encode(), b"")
        if self.timed_out:
            return fr.Ran(None, b"", b"still routing", timed_out=True, elapsed=timeout_s)
        if self.exit_code:
            return fr.Ran(self.exit_code, b"", b"Exception in thread main", elapsed=0.1)
        text = self.sessions.pop(0) if self.sessions else self.ses
        if text is not None:
            out = Path(command[command.index("-do") + 1])
            stem = Path(command[command.index("-de") + 1]).stem
            out.write_text(re.sub(r"\bout\.(ses|dsn)\b", rf"{stem}.\1", text))
        return fr.Ran(0, self.log.encode(), b"", elapsed=0.5)

    def routing_commands(self) -> list[list[str]]:
        return [c for c in self.commands if "-de" in c]


def engine(folder: Path) -> dict[str, Path]:
    """Settings that name a Freerouting JAR and a Java, both stand-ins."""
    folder.mkdir(parents=True, exist_ok=True)
    jar = folder / "freerouting-2.1.0.jar"
    jar.write_bytes(b"not a real jar")
    java = folder / "java"
    java.write_text("#!/bin/sh\nexit 1\n")
    java.chmod(0o755)
    return {"freerouting_jar": jar, "java": java}


def set_copper(doc: BoardDoc, count: int, power: Sequence[str] = ()) -> None:
    """Give the board ``count`` copper layers; ``power`` ones are planes."""
    from open_kicad_mcp.kicad.documents import blank_board
    from open_kicad_mcp.kicad.sexpr import sym

    new = blank_board(copper_layers=count).root.find("layers")
    assert new is not None
    for row in new.nodes():
        if row.get(0) in power:
            row.set(1, sym("power"))
    old = doc.root.find("layers")
    assert old is not None
    doc.root.replace(old, new.copy())


def footprint(doc: BoardDoc, reference: str) -> Node:
    from open_kicad_mcp.kicad.board.contact import reference_of

    return next(f for f in doc.footprints() if reference_of(f) == reference)


@dataclass
class Exported:
    project: FixtureProject
    dsn: Path
    manifest: Path
    ses: Path

    def args(self, **more: object) -> dict[str, object]:
        return {
            "board": str(self.project.board),
            "ses": str(self.ses),
            "manifest": str(self.manifest),
            **more,
        }


async def exported(tools: Tools, folder: Path, major: int = 10, ses: str | None = None) -> Exported:
    """The routable divider, exported to ``out.dsn``, with a session beside it."""
    project = routable(folder / "p", major)
    dsn = folder / "out.dsn"
    await tools.ok("export_specctra_dsn", board=str(project.board), output=str(dsn))
    found = Exported(project, dsn, folder / "out.dsn.okm.json", folder / "out.ses")
    found.ses.write_text(session() if ses is None else ses)
    return found
