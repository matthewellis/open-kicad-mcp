# SPDX-License-Identifier: Apache-2.0
"""Design rule checks that cannot look clean by accident (A-VER-04, A-VER-05).

kicad-cli gives no sign of several things that leave a board unchecked: a rules file it cannot
read, a project file it cannot read, a check that is switched off, a schematic it cannot load, or
zones without a fill. :func:`check_board` finds these and says so in ``gaps``.

:func:`refuse_creepage_crash` guards every DRC run, because ``cli.run_drc`` calls it.
"""

from __future__ import annotations

import json
import re
import secrets
import tempfile
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from ..errors import ErrorKind, OkmError
from ..handles import file_revision
from . import cli
from .board.model import ITEM_HEADS, BoardDoc
from .board.outline import EDGE
from .custom_rules import check_condition, parse_rules
from .design_rules import DRC_RULES, severities
from .documents import blank_board, blank_project, new_uuid
from .netclasses import read_project
from .schematic import walk_hierarchy
from .sexpr import Node, build, quote, read_bytes, sym

Category = Literal["violations", "unconnected_items", "schematic_parity"]
CATEGORIES: tuple[Category, ...] = ("violations", "unconnected_items", "schematic_parity")
PROBE_TIMEOUT_S = 60.0
ALL_FINDINGS = ("--severity-error", "--severity-warning", "--all-track-errors")
_SIDE_FILES = {"project": ".kicad_pro", "rules": ".kicad_dru"}
#: The parity checks that look for parts and nets. Without one of them, zero findings mean little.
_PARITY_RULES = ("missing_footprint", "extra_footprint", "net_conflict")


def _text(path: Path) -> str | None:
    """A file beside the board, or None when there is none. Never fails on its content."""
    return read_bytes(path).decode("utf-8", "replace") if path.is_file() else None


# Creepage rules without an outline ---------------------------------------------------------------


async def refuse_creepage_crash(
    runner: cli.CliRunner, board: Path, extra_args: Sequence[object] = ()
) -> None:
    """Refuse a DRC that would hang kicad-cli in a process that nothing can stop.

    KiCad 10 does this when a creepage rule applies to a board whose outline it cannot use.
    """
    if not _may_hold_creepage(board, extra_args):
        return
    doc = BoardDoc.parse(read_bytes(board), file_revision, path=str(board))
    outline = doc.outline
    if outline.loops and not outline.open_pieces and await _outline_is_good(runner, doc):
        return
    raise OkmError(
        ErrorKind.PLAN_BLOCKED,
        f"{board.name} has a creepage rule but no closed board outline. KiCad would hang on this, "
        "so DRC was not started.",
        reason="creepage_needs_outline",
        hint="Draw a closed outline on Edge.Cuts, or remove the creepage rule, and retry.",
        path=str(board),
    )


def _may_hold_creepage(board: Path, extra_args: Sequence[object]) -> bool:
    """Whether any rule could be about creepage. Doubt counts as yes."""
    if "creepage" in " ".join(map(str, extra_args)).lower():
        return True
    for path in {board, board.resolve()}:
        text = _text(path.with_suffix(".kicad_dru")) or ""
        lines = [line for line in text.splitlines() if not line.lstrip().startswith("#")]
        rules = "\n".join(lines).lower()
        if "creepage" in rules:
            return True
        # Text variables are filled in before the rules are read, so they can hold any part.
        if "${" in rules and (
            "creepage" in (_text(path.with_suffix(".kicad_pro")) or "").lower()
            or re.search(r"(constraint\s+[^\s()]*|[()]\s*|^\s*)\$\{", rules)
        ):
            return True
    return False


async def _outline_is_good(runner: cli.CliRunner, doc: BoardDoc) -> bool:
    """Ask KiCad about the outline alone, without any rules."""
    root = doc.root.copy()
    for node in list(root.nodes()):
        if node.head in ITEM_HEADS and not any(
            n.head == "layer" and n.get() == EDGE for n in node.walk()
        ):
            root.remove(node)
    document = blank_board()
    document.root = root
    report = await _probe(runner, document.to_bytes(), blank_project("probe"), "")
    return all(v.rule != "invalid_outline" for v in report.violations or ())


# Asking KiCad about a rules file ------------------------------------------------------------------


@dataclass(frozen=True)
class RulesVerdict:
    """What KiCad makes of a rules file."""

    accepted: bool
    messages: tuple[str, ...] = ()
    #: Rules that KiCad 9 reads but can never apply.
    dead_rules: tuple[str, ...] = ()

    @property
    def works(self) -> bool:
        return self.accepted and not self.dead_rules


async def _probe(runner: cli.CliRunner, board: bytes, project: bytes, rules: str) -> cli.DrcReport:
    with tempfile.TemporaryDirectory(prefix="okm-drc-", ignore_cleanup_errors=True) as folder:
        path = Path(folder) / "probe.kicad_pcb"
        path.write_bytes(board)
        path.with_suffix(".kicad_pro").write_bytes(project)
        if rules:
            path.with_suffix(".kicad_dru").write_bytes(rules.encode("utf-8", "surrogateescape"))
        report, _ = await cli.run_drc(runner, path, timeout_s=PROBE_TIMEOUT_S, guard=False)
    return report


async def try_rules(
    runner: cli.CliRunner, text: str, layers: Node | None, major: int | None, variables: Any
) -> RulesVerdict:
    """Let KiCad read ``text`` on a small board of its own.

    kicad-cli does not say when it skips a rules file. So a rule is added at the end that the small
    board breaks: when KiCad does not report it, KiCad has not read the file.

    ``layers`` is the layer table of the real board and ``variables`` its project's text variables,
    because both can make a difference.
    """
    document = blank_board(major=major or 10)
    if layers is not None and (own := document.root.find("layers")) is not None:
        document.root.replace(own, layers.copy())
    doc = BoardDoc.parse(document.to_bytes(), file_revision)
    doc.add(
        build(
            "gr_rect",
            build("start", 0, 0),
            build("end", 20, 20),
            build("stroke", build("width", 0.05), build("type", sym("default"))),
            build("fill", False),
            build("layer", EDGE),
            build("uuid", new_uuid()),
        )
    )
    doc.add(
        build(
            "segment",
            build("start", 5, 5),
            build("end", 10, 5),
            build("width", 0.5),
            build("layer", "F.Cu"),
            doc.net_node("OKM"),
            build("uuid", new_uuid()),
        )
    )
    project = json.loads(blank_project("probe"))
    if isinstance(variables, dict):
        project["text_variables"] = variables

    tag = f"okm_probe_{secrets.token_hex(4)}"
    file = parse_rules(text)
    tested: dict[str, str] = {}
    added = [f"(rule {tag} (constraint assertion \"A.Type == 'None'\"))"]
    if not file.faults and await cli.CliProbe(runner.path).major() < 10:
        # KiCad 10 skips the file when it cannot read one expression. KiCad 9 skips only the rule.
        for rule in file.rules:
            for expression in _expressions(rule.condition, rule.constraints):
                name = f"{tag}_{len(tested)}"
                tested[name] = rule.name
                always = quote(f"({expression}) || !({expression})")
                added.append(
                    f"(rule {name} (condition {always}) "
                    "(constraint assertion \"A.Type == 'None'\"))"
                )
    report = await _probe(
        runner,
        doc.document.to_bytes(),
        json.dumps(project).encode(),
        text.rstrip() + "\n" + "\n".join(added) + "\n",
    )
    seen = " ".join(v.description for v in report.violations or ())

    def fired(name: str) -> bool:
        return f"'{name}'" in seen

    doubts: list[str] = [f"Line {f.line}, column {f.column}: {f.message}" for f in file.faults]
    doubts += [f"KiCad may not know the constraint {name}." for name in file.unknown_constraints]
    dead = [rule for name, rule in tested.items() if not fired(name)]
    for rule in file.rules:
        for expression in _expressions(rule.condition, rule.constraints):
            try:
                found = check_condition(expression, 9 if tested else None)
            except OkmError as exc:
                found = [("unreadable", exc.message)]
            doubts += [f"Rule {rule.name}: {m}" for code, m in found if code != "mixed_operators"]
            if tested and any(code == "unknown_function" for code, _ in found):
                dead.append(rule.name)
    accepted = fired(tag)
    if accepted and not dead:
        doubts = []
    elif not doubts:
        doubts = ["KiCad skips this rules file without saying why."]
    return RulesVerdict(accepted, tuple(doubts), tuple(dict.fromkeys(dead)) if accepted else ())


def _expressions(condition: str | None, constraints: Sequence[Any]) -> Iterator[str]:
    if condition is not None:
        yield condition
    for constraint in constraints:
        if constraint.type == "assertion" and constraint.words:
            yield constraint.words[0]


# A whole check ------------------------------------------------------------------------------------


@dataclass
class BoardCheck:
    """The result of one DRC. ``gaps`` says what was not checked; a clean result needs it empty."""

    path: Path
    board: BoardDoc
    report: cli.DrcReport
    cli_version: str
    categories: dict[Category, tuple[cli.Violation, ...] | None]
    hidden: dict[Category, tuple[cli.Violation, ...]]
    revisions: dict[str, str | None]
    zones_refilled: bool
    refill_note: str
    parity_failed: bool
    disabled: tuple[str, ...]
    #: Whether schematic parity was asked for.
    parity: bool = True
    gaps: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])
    notes: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])
    #: The end of kicad-cli's error output, so that a reason such as a failed parity can be told.
    stderr_tail: str = ""

    @property
    def complete(self) -> bool:
        asked = {n: r for n, r in self.categories.items() if self.parity or n != "schematic_parity"}
        return not self.gaps and None not in asked.values()

    @property
    def status(self) -> Literal["clean", "violations", "incomplete"]:
        if not self.complete:
            return "incomplete"
        found = [v for rows in self.categories.values() for v in rows or ()]
        if self.categories["unconnected_items"] or any(v.severity == "error" for v in found):
            return "violations"
        return "clean"


def revisions_of(
    board: Path, *, with_schematic: bool = False, allowed_roots: Sequence[Path] = ()
) -> dict[str, str | None]:
    """What a DRC result depends on: the board, its settings, its rules and, for parity, sheets."""
    paths = {"board": board, **{k: board.with_suffix(v) for k, v in _SIDE_FILES.items()}}
    found = {k: file_revision(read_bytes(p)) if p.is_file() else None for k, p in paths.items()}
    found["schematic"] = None
    schematic = board.with_suffix(".kicad_sch")
    if with_schematic and schematic.is_file():
        try:
            sheets = walk_hierarchy(schematic, allowed_roots=allowed_roots or None).revisions
        except OkmError:
            sheets = {str(schematic): file_revision(read_bytes(schematic))}
        found["schematic"] = file_revision(json.dumps(sorted(sheets.items())).encode())
    return found


async def check_board(
    runner: cli.CliRunner,
    path: Path,
    *,
    parity: bool = True,
    refill: bool = True,
    timeout_s: float = 600,
    allowed_roots: Sequence[Path] = (),
) -> BoardCheck:
    """Run DRC on a saved board and find out what it did not cover."""
    probe = cli.CliProbe(runner.path)
    before = revisions_of(path, with_schematic=parity, allowed_roots=allowed_roots)
    doc = BoardDoc.parse(read_bytes(path), file_revision, path=str(path))
    gaps: list[tuple[str, str]] = []
    notes: list[tuple[str, str]] = []

    project: dict[str, Any] = {}
    project_file = path.with_suffix(".kicad_pro")
    if not project_file.is_file():
        notes.append(("no_project_file", "There is no project file, so KiCad's own limits apply."))
    else:
        try:
            project, _ = read_project(project_file)
        except OkmError as exc:
            message = f"{exc.message} KiCad then checks against its own limits, not the project's."
            gaps.append(("project_unreadable", message))

    rules = _text(path.with_suffix(".kicad_dru"))
    if rules is not None and parse_rules(rules).in_force():
        raw = read_bytes(path.with_suffix(".kicad_dru")).decode("utf-8", "surrogateescape")
        verdict = await try_rules(
            runner, raw, doc.root.find("layers"), doc.info.major, project.get("text_variables")
        )
        if not verdict.accepted:
            message = "KiCad ignores the custom rules, so they were not checked. "
            gaps.append(("custom_rules_ignored", message + " ".join(verdict.messages)))
        elif verdict.dead_rules:
            names = ", ".join(verdict.dead_rules)
            message = f"KiCad cannot apply these custom rules, so they were not checked: {names}. "
            gaps.append(("custom_rules_ignored", message + " ".join(verdict.messages)))

    can_refill = await probe.has_flag("pcb drc", "--refill-zones")
    # Without --all-track-errors KiCad stops at the first fault of each track, and which one that
    # is changes from run to run.
    flags = [*ALL_FINDINGS, "--severity-exclusions"]
    if refill and can_refill:
        flags.append("--refill-zones")
        refill_note = "Zones were refilled for the check only. Nothing was saved."
    else:
        why = "This kicad-cli cannot refill zones" if refill else "No refill was asked for"
        refill_note = f"{why}, so the saved zone fills were checked."
        if count := len(unfilled_zones(doc)):
            message = f"{count} copper zones have no fill, so their clearances were not checked."
            gaps.append(("zones_unfilled", message))

    report, run = await cli.run_drc(
        runner, path, schematic_parity=parity, extra_args=flags, timeout_s=timeout_s
    )
    if revisions_of(path, with_schematic=parity, allowed_roots=allowed_roots) != before:
        raise OkmError(
            ErrorKind.STALE_TARGET,
            f"{path.name} or a file that belongs to it changed while KiCad checked the board.",
            reason="changed_during_check",
            hint="Run the check again.",
            path=str(path),
        )
    notes += [(w["code"], w["message"]) for w in run.warnings]

    switched_off = _disabled(report, project)
    everything: dict[Category, tuple[cli.Violation, ...] | None] = {
        "violations": report.violations,
        "unconnected_items": report.unconnected_items,
        "schematic_parity": report.schematic_parity,
    }
    # KiCad writes an empty list for a check that it did not make.
    parity_failed = parity and "schematic netlist" in run.stderr_tail
    if parity_failed and not report.schematic_parity:
        everything["schematic_parity"] = None
    if not report.schematic_parity and any(rule in switched_off for rule in _PARITY_RULES):
        everything["schematic_parity"] = None
    if not report.unconnected_items and "unconnected_items" in switched_off:
        everything["unconnected_items"] = None
    schematic = path.with_suffix(".kicad_sch")
    if parity and schematic.is_file():
        try:
            problems = walk_hierarchy(schematic, allowed_roots=allowed_roots or None).problems
        except OkmError:
            problems = []  # KiCad has judged the file already
        gaps += [("incomplete_design", p.message) for p in problems]
    if switched_off:
        message = f"The project switches these checks off: {', '.join(switched_off)}."
        notes.append(("checks_disabled", message))
    return BoardCheck(
        path=path,
        board=doc,
        report=report,
        cli_version=await probe.version(),
        categories={
            name: None if rows is None else tuple(v for v in rows if not v.excluded)
            for name, rows in everything.items()
        },
        hidden={
            name: tuple(v for v in rows or () if v.excluded and v.items)
            for name, rows in everything.items()
        },
        revisions=before,
        zones_refilled=refill and can_refill,
        refill_note=refill_note,
        parity_failed=parity_failed,
        disabled=switched_off,
        gaps=gaps,
        notes=notes,
        parity=parity,
        stderr_tail=run.stderr_tail,
    )


def _disabled(report: cli.DrcReport, project: dict[str, Any]) -> tuple[str, ...]:
    """Checks that the project switches off although KiCad has them on."""
    off = {rule for rule, level in severities(project, "drc").items() if level == "ignore"}
    off |= {str(c.get("key")) for c in report.ignored_checks or ()}
    major = 9 if (report.kicad_version or "").startswith("9.") else 10
    return tuple(
        rule
        for rule, check in DRC_RULES.items()
        if rule in off and check.default(major) not in (None, "ignore")
    )


def copper_zones(doc: BoardDoc) -> list[Node]:
    """The zones that hold copper, without rule areas."""
    zones: list[Node] = []
    for zone in doc.root.find_all("zone"):
        rows = [row for row in zone.nodes() if row.head in ("layer", "layers")]
        names = [a.value for row in rows for a in row.atoms()]
        if zone.find("keepout") is None and any(n.endswith(".Cu") for n in names):
            zones.append(zone)
    return zones


def unfilled_zones(doc: BoardDoc) -> list[Node]:
    """Copper zones that were never filled. A fill can also be empty, and KiCad then says yes."""
    return [
        z
        for z in copper_zones(doc)
        if z.find("filled_polygon") is None and z.value_of("fill") != "yes"
    ]


# Who owns an item ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class Owner:
    kind: str
    layer: str | None
    reference: str | None = None
    footprint_uuid: str | None = None


def owners(doc: BoardDoc) -> dict[str, list[Owner]]:
    """Every item of the board by UUID (A-VER-06)."""
    from .board.contact import reference_of

    found: dict[str, list[Owner]] = {}

    def add(node: Node, reference: str | None, footprint: str | None) -> None:
        uuid = node.value_of("uuid") or node.value_of("tstamp")
        if uuid:
            owner = Owner(node.head, node.value_of("layer"), reference, footprint)
            found.setdefault(uuid.lower(), []).append(owner)

    for node in doc.root.nodes():
        if node.head not in ("footprint", "module"):
            add(node, None, None)
            continue
        reference, uuid = reference_of(node), node.value_of("uuid") or node.value_of("tstamp")
        add(node, reference, uuid)
        for child in node.nodes():
            add(child, reference, uuid)
    return found
