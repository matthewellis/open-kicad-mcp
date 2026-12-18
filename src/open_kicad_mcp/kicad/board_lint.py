# SPDX-License-Identifier: Apache-2.0
"""What can be wrong inside a board or footprint file, and its repair (A-INV-VER-04).

The checks read :class:`~.lint.Lint` forms, because those know their line and column. The repairs
change a parsed copy, never the file.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass

from .board.layers import LAYER_ORDER
from .board.model import BoardDoc
from .documents import new_uuid
from .lint import Form, Lint, Severity
from .sexpr import Node

CHECKS = (
    "structure",
    "duplicate_uuids",
    "dangling_net_references",
    "footprint_lib_links",
    "zero_size_pads",
    "unknown_layers",
    "unclosed_outline",
    "orphan_group_members",
    "invalid_padstack",
    "duplicate_pad_numbers",
)
#: Each repair with the check whose findings it removes.
REPAIRS = {
    "regenerate_duplicate_uuids": "duplicate_uuids",
    "remove_dangling_net_refs": "dangling_net_references",
    "remove_orphan_group_members": "orphan_group_members",
    "drop_zero_size_pads": "zero_size_pads",
    "normalise_layer_names": "unknown_layers",
}
SAFE_REPAIRS = tuple(name for name in REPAIRS if name != "drop_zero_size_pads")

_ID = ("uuid", "tstamp")
#: Names that KiCad's editor shows, and the ones its files use.
_ALIASES = {
    **{
        f"{s}.{shown}": f"{s}.{stored}"
        for s in "FB"
        for shown, stored in (
            ("Adhesive", "Adhes"),
            ("Silkscreen", "SilkS"),
            ("Courtyard", "CrtYd"),
        )
    },
    "User.Drawings": "Dwgs.User",
    "User.Comments": "Cmts.User",
    "User.Eco1": "Eco1.User",
    "User.Eco2": "Eco2.User",
}
_SIDES = {"*", "F&B"}


@dataclass(frozen=True)
class Finding:
    check: str
    severity: Severity
    message: str
    form: Form
    kind: str | None = None
    uuid: str | None = None
    reference: str | None = None
    repairable: bool = False


def walk(root: Form) -> Iterator[Form]:
    stack = [root]
    while stack:
        form = stack.pop()
        yield form
        stack.extend(reversed(form.children))


def canonical_layer(name: str, user_names: dict[str, str]) -> str | None:
    """The file name of a layer that is written some other way, when there is just one."""
    if name in user_names:
        return user_names[name]
    lower = name.lower()
    known = {**{n.lower(): n for n in LAYER_ORDER}, **{k.lower(): v for k, v in _ALIASES.items()}}
    return known.get(lower)


class BoardLint:
    """Runs the checks on a file whose structure is sound."""

    def __init__(self, lint: Lint, board: BoardDoc | None) -> None:
        assert lint.root is not None
        self.lint = lint
        self.root = lint.root
        self.board = board
        self.findings: list[Finding] = []
        self.footprints = (
            [self.root] if board is None else list(self.root.all("footprint", "module"))
        )
        self.forms = list(walk(self.root))

    def run(self, checks: Iterable[str]) -> list[Finding]:
        steps: dict[str, Callable[[], None]] = {
            "duplicate_uuids": self._uuids,
            "dangling_net_references": self._nets,
            "footprint_lib_links": self._links,
            "zero_size_pads": self._sizes,
            "unknown_layers": self._layers,
            "unclosed_outline": self._outline,
            "orphan_group_members": self._groups,
            "invalid_padstack": self._padstacks,
            "duplicate_pad_numbers": self._numbers,
        }
        for name in checks:
            if name in steps:
                steps[name]()
        return self.findings

    def _add(
        self,
        check: str,
        severity: Severity,
        message: str,
        form: Form,
        item: Form | None = None,
        *,
        repairable: bool = False,
    ) -> None:
        item = item or form
        uuid = next((v for name in _ID if (v := item.value(name))), None)
        reference, up = None, item
        while up is not None and reference is None:
            if up.name in ("footprint", "module"):
                reference = _reference(up)
            up = up.parent
        found = Finding(check, severity, message, form, item.name, uuid, reference, repairable)
        self.findings.append(found)

    def _pads(self) -> Iterator[tuple[Form, Form]]:
        return ((part, pad) for part in self.footprints for pad in part.all("pad"))

    # The checks

    def _uuids(self) -> None:
        seen: dict[str, int] = {}
        for form in self.forms:
            if form.name in _ID and form.atoms and form.parent is not None:
                key = form.atoms[0].lower()
                if key in seen:
                    message = f"UUID {form.atoms[0]} is also used on line {seen[key]}."
                    self._add(
                        "duplicate_uuids", "error", message, form, form.parent, repairable=True
                    )
                else:
                    seen[key] = self.lint.place(form.offset)[0]

    def _nets(self) -> None:
        if self.board is None:
            return
        check, numbered = "dangling_net_references", self.board.info.supports("net_table")
        table = {f.atoms[0] for f in self.root.all("net") if f.atoms}
        used: set[str] = set()
        zones: list[tuple[Form, str]] = []
        for form in self.forms:
            item = form.parent
            if form.name != "net" or item is None or item is self.root:
                continue
            value = form.atoms[0] if form.atoms else ""
            if numbered:
                if value.isdigit() and value not in table and value != "0":
                    message = f"Net number {value} is not in the board's net table."
                    self._add(check, "error", message, form, item, repairable=True)
            elif not value:
                message = "This net has no name."
                self._add(check, "warning", message, form, item, repairable=True)
            elif item.name == "zone":
                zones.append((form, value))
            else:
                used.add(value)
        for form, name in zones:
            if name not in used:
                message = f"Nothing but this zone is on net {name}."
                self._add(check, "warning", message, form, form.parent)

    def _links(self) -> None:
        if self.board is None:
            return
        for part in self.footprints:
            name = part.atoms[0] if part.atoms else ""
            library, colon, entry = name.partition(":")
            if not colon or not library or not entry:
                message = f"{name!r} names no library footprint, so KiCad cannot update this one."
                self._add("footprint_lib_links", "warning", message, part)

    def _sizes(self) -> None:
        for _, pad in self._pads():
            size = next(pad.all("size"), None)
            if size is not None and any(_number(a) == 0 for a in size.atoms[:2]):
                number = pad.atoms[0] if pad.atoms else ""
                message = f"Pad {number} has no size."
                self._add("zero_size_pads", "error", message, size, pad, repairable=True)

    def _layers(self) -> None:
        user: dict[str, str] = {}
        known = set(LAYER_ORDER)
        enabled = known
        if self.board is not None:
            user = {x.user_name: x.name for x in self.board.layers if x.user_name}
            enabled = {x.name for x in self.board.layers}
        for form in self.forms:
            if form.name not in ("layer", "layers") or form.parent is None:
                continue
            if form.parent is self.root and form.name == "layers":
                continue
            if any(up in ("setup", "stackup") for up in _parents(form)):
                continue
            names = form.atoms if form.name == "layers" else form.atoms[:1]
            for name in names:
                side, _, kind = name.rpartition(".")
                wild = side in _SIDES and any(n.endswith("." + kind) for n in known)
                if wild or name in enabled or (name == "Inner" and form.parent.name == "padstack"):
                    continue
                if name in known:
                    message, severity = f"Layer {name} is not enabled on this board.", "warning"
                    better = None
                else:
                    message, severity = f"KiCad has no layer {name!r}.", "error"
                    better = canonical_layer(name, user)
                    message += f" It is probably {better}." if better else ""
                self._add(
                    "unknown_layers",
                    severity,  # pyright: ignore[reportArgumentType]
                    message,
                    form,
                    form.parent,
                    repairable=better is not None,
                )

    def _outline(self) -> None:
        if self.board is None:
            return
        broken = {
            n.value_of("uuid") or n.value_of("tstamp") for n in self.board.outline.open_pieces
        }
        for form in self.root.children:
            uuid = next((v for name in _ID if (v := form.value(name))), None)
            if uuid in broken and form.value("layer") == "Edge.Cuts":
                message = "This piece of the board outline does not join another at both ends."
                self._add("unclosed_outline", "warning", message, form)

    def _groups(self) -> None:
        items = {form.atoms[0].lower() for form in self.forms if form.name in _ID and form.atoms}
        for form in self.forms:
            if form.name != "members" or form.parent is None or form.parent.name != "group":
                continue
            for member in form.atoms:
                if member.lower() not in items:
                    message = f"The group lists {member}, which is not in the file."
                    self._add(
                        "orphan_group_members",
                        "warning",
                        message,
                        form,
                        form.parent,
                        repairable=True,
                    )

    def _padstacks(self) -> None:
        copper = set(self.board.layers.copper) if self.board is not None else set[str]()
        for form in self.forms:
            if form.name not in ("pad", "via"):
                continue
            size = [v for a in next(form.all("size"), form).atoms[:2] if (v := _number(a))]
            drill = next(form.all("drill"), None)
            holes = [v for a in (drill.atoms if drill else ()) if (v := _number(a))]
            plated = form.name == "via" or "thru_hole" in form.atoms[:2]
            if plated and size and holes and min(holes) >= min(size):
                message = "The hole is not smaller than its copper."
                self._add("invalid_padstack", "warning", message, form)
            stack = next(form.all("padstack"), None)
            if stack is None:
                continue
            mode = stack.value("mode")
            rows = {f.atoms[0] for f in stack.all("layer") if f.atoms}
            needed = {"Inner", "B.Cu"} if mode == "front_inner_back" else {"B.Cu"}
            if missing := sorted(needed - rows):
                message = f"The {mode} padstack does not describe {', '.join(missing)}."
                self._add("invalid_padstack", "warning", message, stack, form)
            for name in sorted(rows - needed - copper) if copper else ():
                message = f"The padstack describes {name}, which this board does not have."
                self._add("invalid_padstack", "warning", message, stack, form)

    def _numbers(self) -> None:
        for part in self.footprints:
            jumpers = part.value("duplicate_pad_numbers_are_jumpers") == "yes"
            tied = next(part.all("net_tie_pad_groups", "jumper_pad_groups"), None)
            if jumpers or tied is not None:
                continue
            nets: dict[str, str] = {}
            for pad in part.all("pad"):
                number, net = pad.atoms[0] if pad.atoms else "", next(pad.all("net"), None)
                if not number or net is None or not net.atoms:
                    continue
                first = nets.setdefault(number, net.atoms[-1])
                if first != net.atoms[-1]:
                    message = f"Two pads {number} are on different nets, {first} and "
                    message += f"{net.atoms[-1]}."
                    self._add("duplicate_pad_numbers", "warning", message, pad)


def _parents(form: Form) -> Iterator[str]:
    up = form.parent
    while up is not None:
        yield up.name
        up = up.parent


def _reference(part: Form) -> str | None:
    for row in part.all("property", "fp_text"):
        if row.atoms[:1] in (["Reference"], ["reference"]) and len(row.atoms) > 1:
            return row.atoms[1]
    return None


def _number(text: str) -> float | None:
    try:
        return float(text)
    except ValueError:
        return None


# Repair ---------------------------------------------------------------------------------------


def repair(root: Node, name: str, board: BoardDoc | None) -> int:
    """Apply one repair to a parsed copy and count what it changed."""
    return {
        "regenerate_duplicate_uuids": _new_uuids,
        "remove_dangling_net_refs": _clear_nets,
        "remove_orphan_group_members": _drop_members,
        "drop_zero_size_pads": _drop_pads,
        "normalise_layer_names": _rename_layers,
    }[name](root, board)


def _new_uuids(root: Node, _: BoardDoc | None) -> int:
    """The first holder keeps its UUID, so groups and links keep pointing at it."""
    seen: set[str] = set()
    count = 0
    for node in list(root.walk()):
        if node.head in _ID and (value := node.get(0)) is not None:
            if value.lower() in seen:
                node.set(0, new_uuid())
                count += 1
            seen.add(value.lower())
    return count


def _clear_nets(root: Node, board: BoardDoc | None) -> int:
    if board is None:
        return 0
    numbered, count = board.info.supports("net_table"), 0
    for node in list(root.walk()):
        if node.head != "net" or node.parent is None or node.parent is root:
            continue
        value = node.get(0) or ""
        lost = value.isdigit() and int(value) not in board.net_table and value != "0"
        if numbered and lost:
            if node.parent.head == "pad":
                node.parent.remove(node)
            else:
                node.set(0, 0)
                if node.parent.head == "zone" and (label := node.parent.find("net_name")):
                    label.set(0, "")
            count += 1
        elif not numbered and not value:
            node.parent.remove(node)
            count += 1
    return count


def _drop_members(root: Node, _: BoardDoc | None) -> int:
    nodes = list(root.walk())
    known = {(n.get(0) or "").lower() for n in nodes if n.head in _ID}
    count = 0
    for node in nodes:
        if node.head == "members" and node.parent is not None and node.parent.head == "group":
            for atom in [a for a in node.atoms() if a.value.lower() not in known]:
                node.remove(atom)
                count += 1
    return count


def _drop_pads(root: Node, board: BoardDoc | None) -> int:
    count = 0
    for part in [root] if board is None else board.footprints():
        for pad in list(part.find_all("pad")):
            size = pad.find("size")
            if size is not None and 0 in (size.get_float(0), size.get_float(1)):
                part.remove(pad)
                count += 1
    return count


def _rename_layers(root: Node, board: BoardDoc | None) -> int:
    user = {} if board is None else {x.user_name: x.name for x in board.layers if x.user_name}
    count = 0
    for node in root.walk():
        if node.head not in ("layer", "layers") or (node.parent is root and node.head == "layers"):
            continue
        ups, up = list[str](), node.parent
        while up is not None:
            ups.append(up.head)
            up = up.parent
        if "setup" in ups:
            continue
        for i, atom in enumerate(list(node.atoms())):
            if atom.value in LAYER_ORDER or (node.head == "layer" and i):
                continue
            if (better := canonical_layer(atom.value, user)) is not None:
                node.set(i, better)
                count += 1
    return count
