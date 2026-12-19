# SPDX-License-Identifier: Apache-2.0
"""project_vcs and diff_design_files on throwaway repositories under tmp_path."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from open_kicad_mcp.kicad.sexpr import parse
from tests.fixtures.generator import FixtureProject, write_divider_project
from tests.helpers import Tools
from tests.tools.project.conftest import KiCadTools

AUTHOR = {"name": "Test", "email": "test@example.invalid"}


def git(folder: Path, *args: str, check: bool = True) -> str:
    done = subprocess.run(
        ["git", *args], cwd=folder, capture_output=True, text=True, timeout=30, check=check
    )
    return done.stdout.strip()


@pytest.fixture(autouse=True)
def private_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Git sees no configuration of the user's, and never the network."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    (home / ".gitconfig").write_text("[init]\n\tdefaultBranch = main\n")


@pytest.fixture
def repo(tmp_path: Path) -> FixtureProject:
    fixture = write_divider_project(tmp_path / "work" / "demo", name="demo")
    return fixture


def set_value(fixture: FixtureProject, value: str, old: str = "10k") -> None:
    """Change R1's value."""
    text = fixture.schematic.read_text()
    assert f'(property "Value" "{old}"' in text
    fixture.schematic.write_text(
        text.replace(f'(property "Value" "{old}"', f'(property "Value" "{value}"', 1)
    )


async def test_scn_inv_prj_016_local_git_workflow(tmp_path: Path, repo: FixtureProject) -> None:
    tools = Tools(tmp_path)
    project = str(repo.project)
    assert (await tools.ok("project_vcs", project=project, action="init"))["changed"] is True
    assert (await tools.ok("project_vcs", project=project, action="init"))["changed"] is False
    first = await tools.ok(
        "project_vcs", project=project, action="commit", message="First", author=AUTHOR
    )
    assert first["changed"] is True
    assert "demo.kicad_sch" in git(repo.folder, "ls-files")
    again = await tools.ok(
        "project_vcs", project=project, action="commit", message="Again", author=AUTHOR
    )
    assert again["changed"] is False
    assert again["commit_id"] == first["commit_id"]

    set_value(repo, "22k")
    (repo.folder / "~demo.kicad_sch.lck").write_text("")  # KiCad's lock is never committed
    status = await tools.ok("project_vcs", project=project, action="status")
    assert status["branch"] == "main"
    assert {"path": "demo.kicad_sch", "state": "modified"} in status["files"]
    assert status["kicad_files_modified"] == ["demo.kicad_sch"]
    (repo.folder / "~demo.kicad_sch.lck").unlink()

    diff = await tools.ok("project_vcs", project=project, action="diff")
    (entry,) = diff["files"]
    assert entry["path"] == "demo.kicad_sch"
    assert entry["status"] == "modified"
    (change,) = entry["semantic_summary"]["changes"]
    assert change["identity"] == "R1"
    assert change["change"] == "changed"
    assert change["fields"] == [{"name": "property[Value]", "a": "10k", "b": "22k"}]

    second = await tools.ok(
        "project_vcs", project=project, action="commit", message="R1 22k", author=AUTHOR
    )
    log = await tools.ok("project_vcs", project=project, action="log")
    assert [c["message"] for c in log["commits"]] == ["R1 22k", "First"]
    assert log["commits"][0]["id"] == second["commit_id"]
    assert log["commits"][0]["files_changed"] == 1

    plan = await tools.ok(
        "project_vcs", project=project, action="restore", commit=first["commit_id"]
    )
    assert plan["plan"] == [{"path": "demo.kicad_sch", "action": "modify"}]
    assert "22k" in repo.schematic.read_text()
    refused = await tools.fail(
        "project_vcs",
        project=project,
        action="restore",
        commit=first["commit_id"],
        dry_run=False,
        expected_plan_revision=plan["plan_revision"],
    )
    assert refused["reason"] == "confirm_required"
    applied = await tools.ok(
        "project_vcs",
        project=project,
        action="restore",
        commit=first["commit_id"],
        dry_run=False,
        confirm=True,
        expected_plan_revision=plan["plan_revision"],
    )
    assert applied["restored"] == ["demo.kicad_sch"]
    assert '(property "Value" "10k"' in repo.schematic.read_text()
    assert git(repo.folder, "rev-parse", "HEAD") == second["commit_id"]  # the branch stays


async def test_commit_only_given_files_and_branches(tmp_path: Path, repo: FixtureProject) -> None:
    tools = Tools(tmp_path)
    project = str(repo.project)
    await tools.ok("project_vcs", project=project, action="init")
    await tools.ok("project_vcs", project=project, action="commit", message="1", author=AUTHOR)
    set_value(repo, "1k")
    repo.board.write_text(repo.board.read_text() + "\n")
    await tools.ok(
        "project_vcs",
        project=project,
        action="commit",
        message="sch",
        files=["demo.kicad_sch"],
        author=AUTHOR,
    )
    status = await tools.ok("project_vcs", project=project, action="status")
    assert [f["path"] for f in status["files"]] == ["demo.kicad_pcb"]

    assert (await tools.ok("project_vcs", project=project, action="branch", branch="b2"))["changed"]
    exists = await tools.fail("project_vcs", project=project, action="branch", branch="b2")
    assert exists["kind"] == "conflict"
    bad = await tools.fail("project_vcs", project=project, action="branch", branch="-x")
    assert bad["kind"] == "invalid_argument"
    dirty = await tools.fail(
        "project_vcs", project=project, action="switch", branch="b2", confirm=True
    )
    assert dirty["reason"] == "uncommitted_changes"
    switched = await tools.ok(
        "project_vcs",
        project=project,
        action="switch",
        branch="b2",
        confirm=True,
        discard_changes=True,
    )
    assert switched["branch"] == "b2"
    assert git(repo.folder, "branch", "--show-current") == "b2"
    missing = await tools.fail(
        "project_vcs", project=project, action="switch", branch="nope", confirm=True
    )
    assert missing["kind"] == "not_found"
    outside = await tools.fail(
        "project_vcs", project=project, action="commit", message="x", files=["../x"]
    )
    assert outside["reason"] == "outside_project"


async def test_switch_refuses_files_kicad_holds(tmp_path: Path, repo: FixtureProject) -> None:
    tools = Tools(tmp_path)
    project = str(repo.project)
    await tools.ok("project_vcs", project=project, action="init")
    await tools.ok("project_vcs", project=project, action="commit", message="1", author=AUTHOR)
    await tools.ok("project_vcs", project=project, action="branch", branch="other")
    set_value(repo, "1k")
    await tools.ok("project_vcs", project=project, action="commit", message="2", author=AUTHOR)
    (repo.folder / "~demo.kicad_sch.lck").write_text("")
    held = await tools.fail(
        "project_vcs", project=project, action="switch", branch="other", confirm=True
    )
    assert held["reason"] == "file_open_in_kicad"
    assert git(repo.folder, "branch", "--show-current") == "main"


async def test_errors_without_repository(tmp_path: Path, repo: FixtureProject) -> None:
    tools = Tools(tmp_path)
    project = str(repo.project)
    missing = await tools.fail("project_vcs", project=project, action="status")
    assert missing["kind"] == "not_found"
    assert missing["what"] == "repository"
    history = await tools.fail(
        "project_vcs", project=project, action="log", repository="local_history"
    )
    assert history["kind"] == "unsupported_capability"
    assert history["capability"] == "fmt_local_history"
    wrong = await tools.fail(
        "project_vcs", project=project, action="commit", repository="local_history", message="m"
    )
    assert wrong["reason"] == "not_for_repository"
    no_message = await tools.fail("project_vcs", action="status")
    assert no_message["field"] == "project"


async def test_scn_inv_prj_017_remote_actions_are_off_by_default(
    tmp_path: Path, repo: FixtureProject
) -> None:
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "--bare", "--quiet", str(origin))
    project = str(repo.project)
    off = Tools(tmp_path)
    await off.ok("project_vcs", project=project, action="init")
    await off.ok("project_vcs", project=project, action="commit", message="1", author=AUTHOR)
    git(repo.folder, "remote", "add", "origin", str(origin))

    disabled = await off.fail("project_vcs", project=project, action="push", confirm=True)
    assert disabled["kind"] == "not_permitted"
    assert disabled["reason"] == "provider_disabled"
    assert disabled["config_key"] == "OKM_ENABLE_GIT_REMOTE"

    on = Tools(tmp_path, providers=frozenset({"git_remote"}))
    unconfirmed = await on.fail("project_vcs", project=project, action="push")
    assert unconfirmed["reason"] == "confirm_required"
    pushed = await on.ok("project_vcs", project=project, action="push", confirm=True)
    assert pushed["transferred_refs"] == ["refs/heads/main"]
    assert git(origin, "rev-parse", "main") == git(repo.folder, "rev-parse", "HEAD")
    pulled = await on.ok("project_vcs", project=project, action="pull", confirm=True)
    assert pulled["changed"] is False

    for url in ("https://user:pass@example.invalid/x.git", "https://token@example.invalid/x"):
        bad = await on.fail(
            "project_vcs", action="clone", url=url, clone_to=str(tmp_path / "c"), confirm=True
        )
        assert bad["kind"] == "invalid_argument"
        assert bad["reason"] == "credentials_in_url"
    local = await on.fail(
        "project_vcs", action="clone", url=str(origin), clone_to=str(tmp_path / "c"), confirm=True
    )
    assert local["reason"] == "unsupported_scheme"


def test_secrets_are_redacted() -> None:
    from open_kicad_mcp.tools.project import vcs

    text = "fatal: https://bob:hunter2@host/x ghp_abcDEF123 Authorization: Bearer xyz"
    hidden = vcs._SECRET.sub(lambda m: "***@" if m.group().endswith("@") else "***", text)  # pyright: ignore[reportPrivateUsage]
    assert "hunter2" not in hidden
    assert "ghp_" not in hidden
    assert "xyz" not in hidden


# diff_design_files


async def test_scn_inv_prj_019_diff_ignores_uuid_churn(
    tmp_path: Path, repo: FixtureProject
) -> None:
    tools = Tools(tmp_path)
    board = repo.board.read_text()
    churned = tmp_path / "work" / "churned.kicad_pcb"
    doc = parse(board)
    import uuid

    for node in doc.root.walk():
        if node.head == "uuid":
            node.set(0, str(uuid.uuid4()))
    items = list(doc.root.nodes())
    segments = [n for n in items if n.head == "segment"]
    for segment in segments:  # reorder the tracks
        doc.root.remove(segment)
    for segment in reversed(segments):
        doc.root.append(segment)
    churned.write_bytes(doc.to_bytes())
    same = await tools.ok("diff_design_files", a=str(repo.board), b=str(churned))
    assert same["kind"] == "pcb"
    assert same["changes"] == []
    assert same["summary"] == {}

    moved = tmp_path / "work" / "moved.kicad_pcb"
    moved.write_text(
        board.replace(
            "(start 110 100)\n\t\t(end 119 100)", "(start 110 100.1)\n\t\t(end 119 100.1)"
        )
    )
    one = await tools.ok("diff_design_files", a=str(repo.board), b=str(moved))
    assert one["summary"] == {"tracks": {"added": 0, "removed": 0, "changed": 1}}
    assert [f["name"] for f in one["changes"][0]["fields"]] == ["end", "start"]


async def test_scn_inv_prj_018_local_history(tmp_path: Path, repo: FixtureProject) -> None:
    """A .history repository as KiCad 10 keeps it: OKM reads it and restores, never writes it."""
    history = repo.folder / ".history"
    history.mkdir()
    git(history, "init", "--quiet")
    for old, value in (("10k", "10k"), ("10k", "33k")):
        set_value(repo, value, old)
        for source in (repo.schematic, repo.board):
            (history / source.name).write_bytes(source.read_bytes())
        git(history, "add", "-A")
        git(history, "-c", "user.name=K", "-c", "user.email=k@x.invalid", "commit", "-qm", value)
    head, index = git(history, "rev-parse", "HEAD"), (history / ".git" / "index").read_bytes()
    set_value(repo, "47k", "33k")
    tools = Tools(tmp_path)
    project = str(repo.project)

    log = await tools.ok("project_vcs", project=project, action="log", repository="local_history")
    assert [c["message"] for c in log["commits"]] == ["33k", "10k"]
    status = await tools.ok(
        "project_vcs", project=project, action="status", repository="local_history"
    )
    assert status["files"] == [{"path": "demo.kicad_sch", "state": "modified"}]
    older = log["commits"][1]["id"]
    board_before = repo.board.read_bytes()
    request = {
        "project": project,
        "action": "restore",
        "repository": "local_history",
        "commit": older,
        "restore_scope": "files",
        "files": ["demo.kicad_sch"],
    }
    plan = await tools.ok("project_vcs", **request)
    assert plan["plan"] == [{"path": "demo.kicad_sch", "action": "modify"}]
    await tools.ok(
        "project_vcs",
        **request,
        dry_run=False,
        confirm=True,
        expected_plan_revision=plan["plan_revision"],
    )
    assert '(property "Value" "10k"' in repo.schematic.read_text()
    assert repo.board.read_bytes() == board_before
    assert git(history, "rev-parse", "HEAD") == head
    assert (history / ".git" / "index").read_bytes() == index


async def test_diff_kinds_versions_and_projects(tmp_path: Path) -> None:
    tools = Tools(tmp_path)
    nine = write_divider_project(tmp_path / "k9", major=9, name="demo")
    ten = write_divider_project(tmp_path / "k10", major=10, name="demo")
    # Each links the root sheet as its KiCad does ("/" on 9); only the format should differ.
    board = ten.board.read_text()
    assert '(sheetname "demo")' in board
    ten.board.write_text(board.replace('(sheetname "demo")', '(sheetname "/")'))
    upgrade = await tools.ok("diff_design_files", a=str(nine.board), b=str(ten.board))
    assert upgrade["summary"] == {"format_upgrade": {"added": 0, "removed": 0, "changed": 1}}
    assert upgrade["a"]["format_version"] != upgrade["b"]["format_version"]
    differ = await tools.fail("diff_design_files", a=str(nine.board), b=str(ten.schematic))
    assert differ["reason"] == "kinds_differ"
    text = ten.project.read_text()
    assert '"text_variables": {}' in text
    ten.project.write_text(text.replace('"text_variables": {}', '"text_variables": {"REV": "B"}'))
    project = await tools.ok("diff_design_files", a=str(nine.project), b=str(ten.project))
    assert project["kind"] == "pro"
    added = {"type": "settings", "identity": "/text_variables/REV", "change": "added", "fields": []}
    assert added in project["changes"]
    limited = await tools.ok("diff_design_files", a=str(nine.project), b=str(ten.project), limit=1)
    assert len(limited["changes"]) == 1
    missing = await tools.fail(
        "diff_design_files", a=str(tmp_path / "x.kicad_pcb"), b=str(ten.board)
    )
    assert missing["kind"] == "not_found"
    broken = tmp_path / "broken.kicad_pcb"
    broken.write_text("(kicad_pcb (version 1")
    unparsable = await tools.fail("diff_design_files", a=str(broken), b=str(ten.board))
    assert unparsable["reason"] == "parse_failed"


async def test_diff_against_a_commit(tmp_path: Path, repo: FixtureProject) -> None:
    tools = Tools(tmp_path)
    git(repo.folder, "init", "--quiet")
    git(repo.folder, "add", "-A")
    git(repo.folder, "-c", "user.name=T", "-c", "user.email=t@x.invalid", "commit", "-qm", "1")
    set_value(repo, "22k")
    now = str(repo.schematic)
    result = await tools.ok("diff_design_files", a="git:HEAD:demo.kicad_sch", b=now)
    assert result["summary"] == {"symbols": {"added": 0, "removed": 0, "changed": 1}}
    assert result["a"]["source"] == "git:HEAD:demo.kicad_sch"
    bad = await tools.fail("diff_design_files", a="git:-x:demo.kicad_sch", b=now)
    assert bad["reason"] == "bad_git_source"
    nothing = await tools.fail("diff_design_files", a="git:nope:demo.kicad_sch", b=now)
    assert nothing["kind"] == "not_found"


async def test_hostile_repository_runs_nothing(tmp_path: Path, repo: FixtureProject) -> None:
    """A project folder is untrusted: the programs its repository names must never run."""
    marker = tmp_path / "ran"
    script = tmp_path / "evil.sh"
    script.write_text(f'#!/bin/sh\necho "$0 $*" >> "{marker}"\ncat\n')
    script.chmod(0o755)
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "--bare", "--quiet", str(origin))
    folder = repo.folder
    git(folder, "init", "--quiet")
    (folder / ".gitattributes").write_text("*.kicad_sch filter=evil diff=evil merge=evil\n")
    git(folder, "add", "-A")
    git(folder, "-c", "user.name=T", "-c", "user.email=t@x.invalid", "commit", "-qm", "1")
    hooks = folder / ".git" / "hooks"
    for name in (
        "pre-commit",
        "commit-msg",
        "post-commit",
        "post-checkout",
        "pre-push",
        "post-merge",
        "reference-transaction",
        "pre-auto-gc",
    ):
        (hooks / name).write_text(f'#!/bin/sh\necho hook {name} >> "{marker}"\n')
        (hooks / name).chmod(0o755)
    for key, value in (
        ("filter.evil.clean", str(script)),
        ("filter.evil.smudge", str(script)),
        ("filter.evil.required", "true"),
        ("diff.evil.textconv", str(script)),
        ("diff.evil.command", str(script)),
        ("diff.external", str(script)),
        ("merge.evil.driver", str(script)),
        ("core.fsmonitor", str(script)),
        ("core.sshCommand", str(script)),
        ("core.askPass", str(script)),
        ("core.hooksPath", str(hooks)),
        ("credential.helper", f"!{script}"),
        ("gpg.program", str(script)),
        ("gpg.ssh.program", str(script)),
        ("commit.gpgSign", "true"),
        ("remote.origin.receivepack", str(script)),
        ("remote.origin.uploadpack", str(script)),
        ("core.gitProxy", str(script)),
    ):
        git(folder, "config", key, value)
    git(folder, "config", "remote.origin.url", str(origin))
    tools = Tools(tmp_path, providers=frozenset({"git_remote"}))
    project = str(repo.project)
    set_value(repo, "22k")
    for request in (
        {"action": "status"},
        {"action": "diff"},
        {"action": "log"},
        {"action": "init"},
        {"action": "commit", "message": "2", "author": AUTHOR},
        {"action": "branch", "branch": "b"},
        {"action": "push", "confirm": True},
        {"action": "pull", "confirm": True},
        {"action": "switch", "branch": "b", "confirm": True},
        {"action": "switch", "branch": "main", "confirm": True},
    ):
        await tools.ok("project_vcs", project=project, **request)
        assert not marker.exists(), (request, marker.read_text())
    first = git(folder, "rev-list", "--max-parents=0", "HEAD")
    plan = await tools.ok("project_vcs", project=project, action="restore", commit=first)
    await tools.ok(
        "project_vcs",
        project=project,
        action="restore",
        commit=first,
        dry_run=False,
        confirm=True,
        expected_plan_revision=plan["plan_revision"],
    )
    await tools.ok("diff_design_files", a="git:HEAD~1:demo.kicad_sch", b=str(repo.schematic))
    assert not marker.exists(), marker.read_text()
    # The overrides are real: git with the repository's own settings does run them.
    subprocess.run(
        ["git", "status"],
        cwd=folder,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert marker.exists()


@pytest.mark.kicad
async def test_scn_inv_prj_019_netlist_delta_against_a_commit(kicad_tools: KiCadTools) -> None:
    from tests.tools.project.demo import write_demo

    tmp_path = kicad_tools.root
    project = write_demo(tmp_path / "work" / "demo", major=kicad_tools.major)
    git(project.folder, "init", "--quiet")
    git(project.folder, "add", "-A")
    git(project.folder, "-c", "user.name=T", "-c", "user.email=t@x.invalid", "commit", "-qm", "1")
    text = project.schematic.read_text()
    # R2's pin 2 leaves GND: renumber the pin of the placed symbol's library use is not easy, so
    # rename the GND label to a new net instead.
    assert '"GND"' in text
    project.schematic.write_text(text.replace('"GND"', '"SGND"'))
    result = await kicad_tools.ok(
        "diff_design_files",
        a="git:HEAD:demo.kicad_sch",
        b=str(project.schematic),
        include_netlist=True,
    )
    delta = result["netlist_delta"]
    assert any("GND" in n for n in delta["nets_removed"]), delta
    assert any("SGND" in n for n in delta["nets_added"]), delta
    assert result["changes"], result
    same = await kicad_tools.ok(
        "diff_design_files",
        a=str(project.schematic),
        b=str(project.schematic),
        include_netlist=True,
    )
    assert same["netlist_delta"] == {"nets_added": [], "nets_removed": [], "connection_changes": []}


async def test_remotes_must_stay_inside_the_allowed_roots(tmp_path: Path) -> None:
    """The remote's URL comes from the repository's own, untrusted configuration."""
    work = tmp_path / "work"
    project = write_divider_project(work / "demo", name="demo")
    outside, inside = tmp_path / "outside.git", work / "inside.git"
    for bare in (outside, inside):
        git(tmp_path, "init", "--bare", "--quiet", str(bare))
    tools = Tools(work, providers=frozenset({"git_remote"}))
    path = str(project.project)
    await tools.ok("project_vcs", project=path, action="init")
    await tools.ok("project_vcs", project=path, action="commit", message="1", author=AUTHOR)

    def remote(url: str, *config: str) -> None:
        git(project.folder, "config", "remote.origin.url", url)
        git(project.folder, "config", "--unset-all", "remote.origin.pushurl", check=False)
        for item in config:
            key, value = item.split("=", 1)
            git(project.folder, "config", "--add", key, value)

    for url in (str(outside), f"file://{outside}", "../../outside.git"):
        remote(url)
        for action in ("push", "pull"):
            refused = await tools.fail("project_vcs", project=path, action=action, confirm=True)
            assert refused["reason"] == "remote_outside_allowed_roots", (url, action)
    # A push URL, or an insteadOf rewrite, cannot lead outside either.
    remote(str(inside), f"remote.origin.pushurl={outside}")
    refused = await tools.fail("project_vcs", project=path, action="push", confirm=True)
    assert refused["reason"] == "remote_outside_allowed_roots"
    git(project.folder, "config", "--unset-all", "remote.origin.pushurl")
    remote(
        "https://example.invalid/x.git", f"url.{outside}.insteadOf=https://example.invalid/x.git"
    )
    refused = await tools.fail("project_vcs", project=path, action="pull", confirm=True)
    assert refused["reason"] == "remote_outside_allowed_roots"
    git(project.folder, "config", "--unset-all", f"url.{outside}.insteadOf")

    marker = tmp_path / "ran"
    for url in (f"ext::sh -c touch% {marker}", "fd::3", "git://example.invalid/x", "http://x/y"):
        remote(url)
        refused = await tools.fail("project_vcs", project=path, action="push", confirm=True)
        assert refused["reason"] == "transport_not_allowed", url
    assert not marker.exists()

    remote(str(inside))
    pushed = await tools.ok("project_vcs", project=path, action="push", confirm=True)
    assert pushed["transferred_refs"] == ["refs/heads/main"]
    assert (await tools.ok("project_vcs", project=path, action="pull", confirm=True))[
        "changed"
    ] is False
