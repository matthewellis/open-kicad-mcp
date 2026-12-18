# SPDX-License-Identifier: Apache-2.0
"""audit_via_nets against a file and against git."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from open_kicad_mcp.kicad.board import BoardDoc
from tests.fixtures.generator import FixtureProject, write_divider_project
from tests.helpers import Tools

from .fixtures import edit_board_file, uid, via


def write_vias(folder: Path, major: int) -> FixtureProject:
    project = write_divider_project(folder, major=major)

    def add(doc: BoardDoc) -> None:
        for i, net in enumerate(("/VIN", "/OUT", "/GND")):
            via(doc, net, (108 + i, 97), f"via{i}")

    edit_board_file(project.board, add)
    return project


def change_net(doc: BoardDoc) -> None:
    node = doc.item(uid("via0"))
    assert node is not None
    old = node.find("net")
    assert old is not None
    node.replace(old, doc.net_node("/GND"))


@pytest.mark.parametrize("major", [9, 10])
async def test_scn_sc_ver_021(tmp_path: Path, major: int) -> None:
    tools, project = Tools(tmp_path), write_vias(tmp_path / "p", major)
    old = tmp_path / "old.kicad_pcb"
    old.write_bytes(project.board.read_bytes())

    def change(doc: BoardDoc) -> None:
        change_net(doc)
        moved, gone = doc.item(uid("via1")), doc.item(uid("via2"))
        assert moved is not None
        assert gone is not None
        at = moved.find("at")
        assert at is not None
        at.set(0, 112)
        doc.root.remove(gone)

    edit_board_file(project.board, change)
    result = await tools.ok("audit_via_nets", board=str(project.board), reference=str(old))
    assert (result["vias_reference"], result["vias_board"], result["vias_compared"]) == (3, 2, 2)
    assert result["net_changed_count"] == 1
    assert result["net_transitions"] == {"/VIN -> /GND": 1}
    assert result["net_changed"][0]["matched_by"] == "uuid"
    assert result["moved_count"] == 1
    assert result["moved"][0]["to"] == {"x": 112, "y": 97}
    assert result["removed_count"] == 1
    assert result["removed"][0]["net"] == "/GND"
    assert result["added_count"] == 0

    # Without its UUID a via is still the one at its place.
    def forget(doc: BoardDoc) -> None:
        node = doc.item(uid("via0"))
        assert node is not None
        mark = node.find("uuid")
        assert mark is not None
        mark.set(0, uid("new"))

    edit_board_file(project.board, forget)
    result = await tools.ok("audit_via_nets", board=str(project.board), reference=str(old))
    assert result["net_changed"][0]["matched_by"] == "position"
    old.write_text("(kicad_pcb (version 2")
    error = await tools.fail("audit_via_nets", board=str(project.board), reference=str(old))
    assert error["reason"] == "not_a_board"


async def test_scn_sc_ver_022(tmp_path: Path) -> None:
    tools, project = Tools(tmp_path), write_vias(tmp_path / "repo" / "p", 10)
    board = str(project.board)

    async def refused(reference: str) -> str:
        error = await tools.fail("audit_via_nets", board=board, reference=reference)
        assert error["kind"] == "invalid_argument"
        return error["reason"]

    assert await refused("HEAD") == "not_a_git_repository"
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
    for command in (
        ("init", "-q"),
        ("add", "."),
        ("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "first"),
    ):
        subprocess.run(["git", *command], cwd=tmp_path / "repo", env=env, check=True)
    edit_board_file(project.board, change_net)
    result = await tools.ok("audit_via_nets", board=board, reference="HEAD")
    assert result["net_changed_count"] == 1
    assert result["reference"].startswith("git:HEAD (")
    assert await refused("--output=x") == "bad_reference"
    assert await refused("") == "bad_reference"
    assert await refused("no-such-branch") == "unknown_revision"
