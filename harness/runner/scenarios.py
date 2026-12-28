# SPDX-License-Identifier: Apache-2.0
"""Scenario files: a fixture, steps in our tool names, and what the spec expects of OKM.

A ``[[step]]`` is one of: ``tool`` with ``args``; ``list_tools = true``; or a file action,
``write = { file, text }`` or ``edit = { file, find, replace }`` with a regular
expression. In arguments and in ``write``, ``{work}`` is the case's fixture folder.
``write`` can also put a file in ``{config}``, the server's private KiCad 10 configuration folder,
for example a global library table.

``from_reply = { expected_plan_revision = "plan_revision" }`` gives a call an argument from the
reply to the step before it, such as the revision of a dry run.

``kicad = "demo/demo.kicad_pcb"`` in a scenario gives the server its own private KiCad with that
board open. It starts after the file actions that come before the first other step.

``kicad_version = "9"`` (or ``"10"``) builds the fixture in that KiCad's file format, gives OKM that
release's kicad-cli, and opens the private KiCad with that release. Without it the newest installed
KiCad is used. When that release is not installed, the scenario's steps are ``skipped``.

``min_kicad = "10"`` marks a scenario that needs that release or newer: one that uses a feature
KiCad 9 lacks, expects KiCad 10's answer, or edits KiCad 10 file text. ``--kicad 9`` skips it.

``expect.error`` is one error kind, or a list of the kinds a correct server may give.

A step can have a ``name``. Later steps of the same scenario can then use what it returned:
``{steps.<name>.<path>}`` in an argument is replaced by the value at that dotted path of the named
step's result, for example ``expected_plan_revision = "{steps.dry.plan_revision}"``. An argument
that is only the reference keeps the value's type; inside other text the value is inserted as text.
A name that no earlier step has is an error in the file; a path that the result lacks fails the
step.
"""

from __future__ import annotations

import re
import stat
import tomllib
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from open_kicad_mcp.kicad.sexpr import parse_file

from .drivers import Reply
from .fixtures import FIXTURES

_STEP_KEYS = {
    "tool",
    "args",
    "list_tools",
    "write",
    "edit",
    "expect",
    "name",
    "from_reply",
}
KICAD_VERSIONS = ("9", "10")
#: The release under development, run from nightly builds (10.99.x) with KiCad 10 fixtures.
NIGHTLY = "11"
_REFERENCE = re.compile(r"\{steps\.([A-Za-z0-9_-]+)\.([^{}]+)\}")
_EXPECT_KEYS = {
    "error",
    "error_field",
    "error_reason",
    "values",
    "one_of",
    "count",
    "contains",
    "excludes",
    "prefix",
    "present",
    "files",
    "no_files",
    "path_exists",
    "path_absent",
    "unchanged",
    "notifications",
    "sexpr",
    "exports",
}

# KiCad's configuration folder: the one KICAD_CONFIG_HOME names, and the macOS default under the
# private home. Both are inside the case's private folder.
CONFIG_FOLDERS = ("config/10.0", "home/Library/Preferences/kicad/10.0")


MISSING = object()


class ScenarioError(ValueError):
    """A scenario file is wrong."""


def lookup(data: Any, path: str) -> Any:
    """Follow a dotted path. ``*`` collects a key from every list item or map value."""
    current = data
    parts = path.split(".") if path else []
    for index, part in enumerate(parts):
        if part == "*":
            items = current.values() if isinstance(current, dict) else current
            if not isinstance(current, dict | list):
                return MISSING
            rest = ".".join(parts[index + 1 :])
            found = [lookup(item, rest) for item in items]
            found = [item for item in found if item is not MISSING]
            return found if found or not items else MISSING
        if isinstance(current, dict) and part in current:
            current = current[part]
        elif isinstance(current, list) and part.isdigit() and int(part) < len(current):
            current = current[int(part)]
        else:
            return MISSING
    return current


@dataclass(frozen=True)
class Step:
    tool: str | None = None
    args: Mapping[str, Any] = field(default_factory=dict)
    list_tools: bool = False
    write: Mapping[str, str] | None = None
    edit: Mapping[str, str] | None = None
    from_reply: Mapping[str, str] = field(default_factory=dict)
    expect: Mapping[str, Any] = field(default_factory=dict)
    # Lets later steps use this step's result, as ``{steps.<name>.<path>}``.
    name: str | None = None

    @property
    def label(self) -> str:
        return self.tool or ("tools/list" if self.list_tools else "file action")


@dataclass(frozen=True)
class Scenario:
    id: str
    title: str
    fixture: str
    steps: tuple[Step, ...]
    # Result paths that only mean something on a machine with no KiCad running at all.
    needs_no_kicad: tuple[str, ...] = ()
    # The board to open in a private KiCad, relative to the fixture folder.
    kicad: str | None = None
    # Extra OKM settings.
    env: Mapping[str, str] = field(default_factory=dict)
    # The KiCad major release of the fixture, kicad-cli and the private KiCad; None for the newest.
    kicad_version: str | None = None
    # The oldest release the scenario applies to; None for every one.
    min_kicad: str | None = None
    # Set by the runner when the scenario does not apply to the release asked for.
    skip_reason: str | None = None

    @property
    def major(self) -> int:
        return int(self.kicad_version or KICAD_VERSIONS[-1])


def load_scenario(raw: dict[str, Any], source: str) -> Scenario:
    try:
        steps = []
        names: set[str] = set()
        for entry in raw.pop("step"):
            if unknown := entry.keys() - _STEP_KEYS:
                raise ScenarioError(f"{source}: unknown step keys {sorted(unknown)}")
            if unknown := entry.get("expect", {}).keys() - _EXPECT_KEYS:
                raise ScenarioError(f"{source}: unknown expectations {sorted(unknown)}")
            if sum(key in entry for key in ("tool", "list_tools", "write", "edit")) != 1:
                raise ScenarioError(f"{source}: a step does exactly one thing")
            for name, _ in references_in(entry.get("args", {})):
                if name not in names:
                    raise ScenarioError(f"{source}: no earlier step is named {name!r}")
            if (name := entry.get("name")) is not None:
                if name in names or not re.fullmatch(r"[A-Za-z0-9_-]+", str(name)):
                    raise ScenarioError(f"{source}: step name {name!r} is used twice or invalid")
                names.add(name)
            steps.append(Step(**entry))
        if "needs_no_kicad" in raw:
            raw["needs_no_kicad"] = tuple(raw["needs_no_kicad"])
        scenario = Scenario(steps=tuple(steps), **raw)
    except (KeyError, TypeError) as exc:
        raise ScenarioError(f"{source}: {exc}") from exc
    if scenario.fixture not in FIXTURES:
        raise ScenarioError(f"{source}: unknown fixture {scenario.fixture}")
    if scenario.kicad_version not in (None, *KICAD_VERSIONS):
        raise ScenarioError(f"{source}: kicad_version must be one of {list(KICAD_VERSIONS)}")
    if scenario.min_kicad not in (None, *KICAD_VERSIONS) or scenario.skip_reason is not None:
        raise ScenarioError(f"{source}: min_kicad must be one of {list(KICAD_VERSIONS)}")
    if scenario.kicad_version and scenario.min_kicad and scenario.major < int(scenario.min_kicad):
        raise ScenarioError(f"{source}: kicad_version is older than min_kicad")
    return scenario


def on_release(scenarios: Iterable[Scenario], release: str) -> list[Scenario]:
    """The scenarios for a run on one release: those that name none run on it, pinned ones keep
    theirs, and those that need a newer one are skipped."""
    found = []
    for scenario in scenarios:
        if not scenario.kicad_version:
            scenario = replace(scenario, kicad_version=release)
        if scenario.min_kicad and scenario.major < int(scenario.min_kicad):
            scenario = replace(scenario, skip_reason=f"needs KiCad {scenario.min_kicad} or newer")
        found.append(scenario)
    return found


def load_scenarios(folder: Path, domains: Collection[str] | None = None) -> list[Scenario]:
    """Every ``[[scenario]]`` of every file, or of the named domains, in order."""
    found: dict[str, Scenario] = {}
    for path in sorted(folder.glob("*.toml")):
        if domains is not None and path.stem not in domains:
            continue
        for raw in tomllib.loads(path.read_text("utf-8")).get("scenario", []):
            scenario = load_scenario(raw, f"{path.name}: {raw.get('id', '?')}")
            if scenario.id in found:
                raise ScenarioError(f"{path.name}: {scenario.id} is defined twice")
            found[scenario.id] = scenario
    return list(found.values())


def fill(value: Any, work: Path) -> Any:
    if isinstance(value, str):
        return value.replace("{work}", str(work))
    if isinstance(value, dict):
        return {key: fill(item, work) for key, item in value.items()}
    return [fill(item, work) for item in value] if isinstance(value, list) else value


class UnresolvedReference(LookupError):
    """A ``{steps.<name>.<path>}`` that the named step's result does not have."""


def references_in(value: Any) -> list[tuple[str, str]]:
    """Every ``(name, path)`` that ``value`` refers to."""
    if isinstance(value, str):
        return [(m[1], m[2]) for m in _REFERENCE.finditer(value)]
    items = value.values() if isinstance(value, dict) else value if isinstance(value, list) else []
    return [found for item in items for found in references_in(item)]


def resolve(value: Any, results: Mapping[str, Any]) -> Any:
    """``value`` with every step reference replaced by the result it names."""
    if isinstance(value, dict):
        return {key: resolve(item, results) for key, item in value.items()}
    if isinstance(value, list):
        return [resolve(item, results) for item in value]
    if not isinstance(value, str):
        return value

    def value_of(match: re.Match[str]) -> Any:
        name, path = match[1], match[2]
        found = lookup(results[name], path) if name in results else MISSING
        if found is MISSING:
            raise UnresolvedReference(f"step {name!r} returned no {path}")
        return found

    if whole := _REFERENCE.fullmatch(value):
        return value_of(whole)
    return _REFERENCE.sub(lambda m: str(value_of(m)), value)


def act(step: Step, work: Path) -> None:
    """Carry out a file action."""
    if step.write:
        for config in CONFIG_FOLDERS if "{config}" in step.write["file"] else ("",):
            path = work / step.write["file"].replace("{config}", str(work.parent / config))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(fill(step.write["text"], work), "utf-8")
    elif step.edit:
        path = work / step.edit["file"]
        text = path.read_text("utf-8")
        text, count = re.subn(step.edit["find"], step.edit["replace"], text)
        if not count:
            raise ScenarioError(f"{step.edit['file']} does not match {step.edit['find']!r}")
        path.write_text(text, "utf-8")


def without(step: Step, paths: Iterable[str]) -> tuple[Step, list[str]]:
    """The step without its expected values for ``paths``, and which were dropped."""
    values = step.expect.get("values", {})
    dropped = [path for path in paths if path in values]
    kept = {path: value for path, value in values.items() if path not in dropped}
    return replace(step, expect={**step.expect, "values": kept}), dropped


def contents(folder: Path) -> dict[str, bytes]:
    """Every regular file, used to see whether a step changed anything."""
    return {
        path.relative_to(folder).as_posix(): path.read_bytes()
        for path in folder.rglob("*")
        if stat.S_ISREG(path.lstat().st_mode)
    }


def _error_detail(reply: Reply) -> str:
    """The machine-readable reason and capability of a refusal, such as " (reason x)"."""
    error = reply.data.get("error") if isinstance(reply.data, dict) else None
    if not isinstance(error, dict):
        return ""
    found = [
        f"{key} {error[key]}"
        for key in ("reason", "capability")
        if isinstance(error.get(key), str) and re.fullmatch(r"[a-z0-9_]+", error[key])
    ]
    return f" ({', '.join(found)})" if found else ""


def check(step: Step, reply: Reply, work: Path, before: Mapping[str, bytes]) -> list[str]:
    """What OKM got wrong against the spec, as short sentences. Empty means it passed.

    ``exports`` needs kicad-cli, so the engine checks it.
    """
    if reply.failure:
        return [f"the call broke: {reply.failure}"]
    want = fill(step.expect, work)
    wrong: list[str] = []
    if "error" in want:
        wrong += _check_error(want, reply)
    elif not reply.ok:
        got = reply.error_kind or "an error without a kind"
        return [f"expected success, got {got}{_error_detail(reply)}"]
    data = reply.data

    for path, value in want.get("values", {}).items():
        found = lookup(data, path)
        # TOML has no null, so the text "null" stands for it.
        if found is MISSING or found != (None if value == "null" else value):
            wrong.append(f"{path} is {_show(found)}, expected {value!r}")
    for path, options in want.get("one_of", {}).items():
        if (found := lookup(data, path)) not in options:
            wrong.append(f"{path} is {_show(found)}, expected one of {options}")
    for path, count in want.get("count", {}).items():
        found = lookup(data, path)
        if not isinstance(found, list | dict) or len(found) != count:
            wrong.append(f"{path} has {_size(found)} items, expected {count}")
    for path, items in want.get("contains", {}).items():
        found = lookup(data, path)
        lacking = [i for i in items if not isinstance(found, list | dict) or i not in found]
        if lacking:
            wrong.append(f"{path} lacks {lacking}")
    for path, items in want.get("excludes", {}).items():
        found = lookup(data, path)
        if found is MISSING or [i for i in items if i in found]:
            wrong.append(f"{path} should not hold {items}")
    for path, prefix in want.get("prefix", {}).items():
        found = lookup(data, path)
        texts = found if isinstance(found, list) else [found]
        if not texts or not all(isinstance(t, str) and t.startswith(prefix) for t in texts):
            wrong.append(f"{path} does not start with {prefix!r}")
    for path in want.get("present", []):
        if lookup(data, path) in (MISSING, None):
            wrong.append(f"{path} is missing")
    for key, expected in (("path_exists", True), ("path_absent", False)):
        for path in want.get(key, []):
            found = lookup(data, path)
            if not isinstance(found, str) or Path(found).exists() is not expected:
                wrong.append(f"the file named by {path} should {'' if expected else 'not '}exist")
    wrong += [f"{name} was not created" for name in want.get("files", []) if not _at(work, name)]
    wrong += [f"{name} should not exist" for name in want.get("no_files", []) if _at(work, name)]
    if want.get("unchanged") and contents(work) != before:
        wrong.append("files changed")
    if "notifications" in want and reply.notifications != want["notifications"]:
        wrong.append(f"{reply.notifications} list_changed notifications")
    for name, paths in want.get("sexpr", {}).items():
        wrong += _check_sexpr(work / name, paths)
    return wrong


def _at(work: Path, name: str) -> bool:
    return (work / name).exists()


def _check_error(want: Mapping[str, Any], reply: Reply) -> list[str]:
    if reply.ok:
        return [f"expected {want['error']}, but the call succeeded"]
    wrong = []
    # A list names every kind a correct server may give, such as one per KiCad release.
    kinds = want["error"] if isinstance(want["error"], list) else [want["error"]]
    if reply.error_kind not in kinds:
        wrong.append(f"expected {' or '.join(kinds)}, got {reply.error_kind}")
    for key in ("field", "reason"):
        found = lookup(reply.data, f"error.{key}")
        expected = want.get(f"error_{key}")
        if expected and not (isinstance(found, str) and found.startswith(expected)):
            wrong.append(f"error.{key} is {_show(found)}, expected {expected!r}")
    return wrong


def _check_sexpr(path: Path, wanted: Mapping[str, list[str]]) -> list[str]:
    if not path.is_file():
        return [f"{path.name} does not exist"]
    wrong = []
    for heads, atoms in wanted.items():
        node = parse_file(path).root
        for head in heads.split("/"):
            node = node.find(head) if node is not None else None
        found = None if node is None else [atom.value for atom in node.atoms()]
        if found != atoms:
            wrong.append(f"{path.name}: ({heads}) is {found}, expected {atoms}")
    return wrong


def _show(value: Any) -> str:
    return "missing" if value is MISSING else repr(value)[:100]


def _size(value: Any) -> int | str:
    return len(value) if isinstance(value, list | dict) else "no"
