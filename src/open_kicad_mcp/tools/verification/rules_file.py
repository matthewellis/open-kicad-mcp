# SPDX-License-Identifier: Apache-2.0
"""Changing a ``.kicad_dru`` safely: one way in and out for the three tools that write it."""

from __future__ import annotations

from pathlib import Path

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import file_revision
from open_kicad_mcp.kicad.board import BoardDoc, board_path
from open_kicad_mcp.kicad.custom_rules import RulesFile, parse_rules
from open_kicad_mcp.kicad.design_rules import refuse_open_project, revision_conflict
from open_kicad_mcp.kicad.drc import RulesVerdict, try_rules
from open_kicad_mcp.kicad.netclasses import read_project
from open_kicad_mcp.kicad.safety import write_document
from open_kicad_mcp.kicad.sexpr import read_bytes
from open_kicad_mcp.projects import ProjectFiles
from open_kicad_mcp.server import ToolContext


def decode(data: bytes) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise OkmError(
            ErrorKind.PLAN_BLOCKED,
            "The rules file is not UTF-8 text. Nothing was changed.",
            reason="rules_file_unparseable",
        ) from exc


class RulesEdit:
    """The rules file beside a board, as it is now."""

    def __init__(self, ctx: ToolContext, board: Path) -> None:
        self.ctx = ctx
        self.board = board
        self.doc = BoardDoc.parse(read_bytes(board), file_revision, path=str(board))
        self.path = board.with_suffix(".kicad_dru")
        data = read_bytes(self.path) if self.path.is_file() else None
        self.revision = None if data is None else file_revision(data)
        self.text = "" if data is None else decode(data)
        self.file: RulesFile = parse_rules(self.text)

    @classmethod
    async def open(cls, ctx: ToolContext, raw: str, expected: str | None) -> RulesEdit:
        """For writing: refuses when KiCad has the project open or the file has changed."""
        board = board_path(ctx, raw)
        await refuse_open_project(ctx, ProjectFiles(board.with_suffix(".kicad_pro")))
        edit = cls(ctx, board)
        if expected is not None and expected != edit.revision:
            raise revision_conflict(edit.path, expected, edit.revision)
        return edit

    async def ask_kicad(self, text: str) -> RulesVerdict | None:
        """What KiCad makes of ``text``, or None when there is no kicad-cli to ask."""
        try:
            runner = self.ctx.kicad.cli_runner()
        except OkmError:
            return None
        project = self.board.with_suffix(".kicad_pro")
        variables = None
        if project.is_file():
            try:
                variables = read_project(project)[0].get("text_variables")
            except OkmError:
                variables = None  # KiCad cannot read it either
        layers, major = self.doc.root.find("layers"), self.doc.info.major
        return await try_rules(runner, text, layers, major, variables)

    async def check(self, text: str) -> None:
        """Refuse text that KiCad would skip, because then no rule would be checked at all."""
        verdict = await self.ask_kicad(text)
        if verdict is None:
            self.ctx.warn(
                "rules_unconfirmed",
                "kicad-cli was not found, so nothing proves that KiCad accepts the rules file.",
            )
        elif not verdict.works:
            raise rejected(verdict)

    def save(self, text: str) -> str:
        """Write the file when it changed, and return its revision."""
        if text == self.text and self.revision is not None:
            return self.revision
        return write_document(
            self.path,
            text.encode(),
            lock_dir=self.ctx.settings.lock_dir,
            expected_revision=self.revision,
            must_not_exist=self.revision is None,
            backup=self.ctx.settings.backup_policy,
        )


def rejected(verdict: RulesVerdict) -> OkmError:
    return OkmError(
        ErrorKind.PLAN_BLOCKED,
        "KiCad would not apply these rules. Nothing was changed. " + " ".join(verdict.messages),
        reason="kicad_rejected",
        messages=list(verdict.messages),
    )
