# SPDX-License-Identifier: Apache-2.0
"""Run a scenario against open-kicad-mcp in its own copy of the fixture, and check each step."""

from __future__ import annotations

import contextlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from itertools import takewhile
from pathlib import Path
from typing import Any

import psutil

from open_kicad_mcp.errors import OkmError
from open_kicad_mcp.kicad.cli import Output
from open_kicad_mcp.kicad.sandbox import SandboxInstall, SandboxUnavailable

from .drivers import Reply, Server, ServerConfig, connect
from .fixtures import FIXTURES
from .isolation import new_root, remove_root
from .live import private_kicad
from .oracles import Oracles
from .scenarios import (
    MISSING,
    Scenario,
    Step,
    UnresolvedReference,
    act,
    check,
    contents,
    fill,
    lookup,
    resolve,
    without,
)


@dataclass
class StepResult:
    scenario: str
    step: int
    tool: str
    verdict: str
    problems: list[str] = field(default_factory=list)
    # Expectations that need a machine with no KiCad running.
    not_checked: list[str] = field(default_factory=list)


@dataclass
class Results:
    okm: list[StepResult] = field(default_factory=list)
    version: str | None = None


def kicad_is_running() -> bool:
    """Whether any KiCad window process exists. Reads the process list only."""
    names = {(p.info["name"] or "").lower() for p in psutil.process_iter(["name"])}
    return bool(names & {"kicad", "pcbnew", "eeschema", "kicad.exe", "pcbnew.exe"})


def with_reply(step: Step, reply: Reply) -> Step:
    """The step with its ``from_reply`` arguments. A value that is not there is left out."""
    found = {name: lookup(reply.data, path) for name, path in step.from_reply.items()}
    found = {name: value for name, value in found.items() if value is not MISSING}
    return replace(step, args={**step.args, **found})


class Engine:
    def __init__(
        self,
        okm: ServerConfig,
        oracles: Oracles | None,
        installs: Sequence[SandboxInstall] = (),
    ) -> None:
        self.okm = okm
        self.oracles = oracles
        self.installs = tuple(installs)
        self.results = Results()

    def install(self, scenario: Scenario) -> SandboxInstall | None:
        """The KiCad of a scenario: the newest one, or the newest of the release it names."""
        if scenario.kicad_version is None:
            return self.installs[0] if self.installs else None
        return next((i for i in self.installs if str(i.series) == scenario.kicad_version), None)

    async def run(self, scenario: Scenario) -> None:
        root = new_root(self.okm.name.replace("_", "-"))
        try:
            await self._run(scenario, root)
        finally:
            remove_root(root)

    def _record(self, record: StepResult, root: Path) -> None:
        record.problems = [_redact(problem, root) for problem in record.problems]
        self.results.okm.append(record)

    async def _run(self, scenario: Scenario, root: Path) -> None:
        reason = scenario.skip_reason
        if reason is None and scenario.kicad_version is not None and self.install(scenario) is None:
            reason = f"KiCad {scenario.kicad_version} is not installed"
        if reason is not None:
            for number, step in enumerate(scenario.steps, 1):
                self._record(StepResult(scenario.id, number, step.label, "skipped", [reason]), root)
            return
        work = root / "work"
        work.mkdir()
        FIXTURES[scenario.fixture](work, scenario.major)
        results: dict[str, Any] = {}
        install = self.install(scenario)
        quiet = scenario.needs_no_kicad if kicad_is_running() else ()
        done = 0
        last = Reply(True)

        async def observe(server: Server | None, step: Step) -> None:
            nonlocal done, last
            number = done + 1
            before = contents(work)
            record = StepResult(scenario.id, number, step.label, "pass")
            if server is None or step.write or step.edit:
                act(step, work)
                reply = Reply(True)
            else:
                if step.from_reply:
                    step = with_reply(step, last)
                reply = await self._step(server, step, work, results)
                if reply is None:
                    record.verdict = "missing"
                    self._record(record, root)
                    done += 1
                    return
            if step.name is not None and reply.ok:
                results[step.name] = reply.data
            wanted, record.not_checked = without(step, quiet)
            record.problems = check(wanted, reply, work, before)
            record.problems += await self._exports(step, work)
            record.verdict = "fail" if record.problems else "pass"
            self._record(record, root)
            last = reply
            done += 1

        try:
            async with contextlib.AsyncExitStack() as stack:
                okm_env = dict(scenario.env)
                if scenario.kicad_version is not None and install is not None:
                    okm_env.setdefault("OKM_KICAD_CLI", str(install.cli))
                socket = None
                if scenario.kicad is not None:
                    for step in takewhile(lambda s: s.write or s.edit, scenario.steps):
                        await observe(None, step)
                    board = work / scenario.kicad
                    socket = await stack.enter_async_context(private_kicad(install, board, root))
                server = await stack.enter_async_context(
                    connect(
                        self.okm,
                        root,
                        work=work,
                        okm_env=okm_env,
                        launched=[socket] if socket else [],
                        endpoint=f"ipc://{socket}" if socket else None,
                    )
                )
                self.results.version = server.version
                await server.list_tools()
                for step in scenario.steps[done:]:
                    await observe(server, step)
        except Exception as exc:  # a broken server ends its scenario, not the run
            failure = str(exc) if isinstance(exc, SandboxUnavailable) else type(exc).__name__
            for number, step in enumerate(scenario.steps[done:], done + 1):
                problems = [f"the server broke: {failure}"]
                self._record(StepResult(scenario.id, number, step.label, "fail", problems), root)

    async def _step(
        self, server: Server, step: Step, work: Path, results: Mapping[str, Any]
    ) -> Reply | None:
        """The reply to a step, or None when OKM does not have the tool."""
        if step.tool is None:
            return await server.list_tools()
        try:
            arguments = fill(resolve(step.args, results), work)
        except UnresolvedReference as exc:
            return Reply(failure=f"an argument cannot be filled in: {exc}")
        # Asked again because a toolset may have been loaded since.
        await server.list_tools()
        if step.tool not in server.schemas:
            return None
        return await server.call(step.tool, arguments)

    async def _exports(self, step: Step, work: Path) -> list[str]:
        """KiCad itself must accept these files."""
        wrong = []
        for name in step.expect.get("exports", []):
            if self.oracles is None:
                return ["kicad-cli is not available to check exports"]
            path = work / name
            if path.suffix == ".kicad_sch":
                command = ["sch", "export", "pdf"]
            else:
                command = ["pcb", "export", "pdf", "--layers", "F.Cu,Edge.Cuts"]
                command.append("--mode-single")
            try:
                await self.oracles.runner.run([*command, "-o", Output("out.pdf"), path])
            except OkmError as exc:
                wrong.append(f"kicad-cli cannot export {name}: {exc.kind}")
        return wrong


def _redact(value: str, root: Path) -> str:
    """Case folders differ on each run, so their paths are written as ``{root}``."""
    return value.replace(str(root), "{root}")
