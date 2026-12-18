# SPDX-License-Identifier: Apache-2.0
"""manage_jobset and run_jobset."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.errors import OkmError
from open_kicad_mcp.kicad.cli import publish_files
from open_kicad_mcp.kicad.jobset import JOB_TYPES
from open_kicad_mcp.kicad.sexpr import Node
from open_kicad_mcp.settings import Settings, load_settings
from open_kicad_mcp.tools.export_manufacturing.jobset_commands import command_problem
from tests.helpers import Tools
from tests.kicad.test_cli import fake_cli

from .boards import write_fab_project
from .conftest import KiCadTools, has_ply_export
from .fixtures import edit


def _files(folder: Path) -> dict[str, bytes]:
    return {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


class Jobset:
    """One jobset of a fab project, edited and run through the tools."""

    def __init__(self, tools: Tools, major: int) -> None:
        self.tools = tools
        self.project = write_fab_project(tools.root / "p", major=major)
        self.folder = self.project.folder
        self.file = self.folder / "outputs.kicad_jobset"

    def _args(self, action: str, more: dict[str, Any]) -> dict[str, Any]:
        project = str(self.project.project)
        return {"path": self.file.name, "project": project, "action": action, **more}

    async def do(self, action: str, **more: Any) -> dict[str, Any]:
        return await self.tools.ok("manage_jobset", **self._args(action, more))

    async def refuse(self, action: str, **more: Any) -> dict[str, Any]:
        return await self.tools.fail("manage_jobset", **self._args(action, more))

    async def job(self, kind: str, **settings: Any) -> str:
        return (await self.do("add_job", job={"type": kind, "settings": settings}))["id"]

    async def folder_to(self, output_path: str, **more: Any) -> str:
        destination = {"type": "folder", "output_path": output_path, **more}
        return (await self.do("add_destination", destination=destination))["id"]

    def write(self, jobs: list[dict[str, Any]], output_path: str = "out") -> None:
        rows = [{"id": f"j{i}", "description": "", **job} for i, job in enumerate(jobs)]
        target = {"id": "d", "type": "folder", "settings": {"output_path": output_path}}
        self.file.write_text(json.dumps({"jobs": rows, "outputs": [target]}))

    def _run(self, more: dict[str, Any]) -> dict[str, Any]:
        return {"project": str(self.project.project), "jobset": self.file.name, **more}

    async def run(self, **more: Any) -> dict[str, Any]:
        return await self.tools.ok("run_jobset", **self._run(more))

    async def fail(self, **more: Any) -> dict[str, Any]:
        return await self.tools.fail("run_jobset", **self._run(more))


VERSION = "if args == ['version']: print('{v}'); sys.exit()\n"
HELP = """if '--help' in args:
    print('Subcommands:\\n  jobset  x\\n  run  x\\nOptional arguments:')
    print('  --file  x\\n  --stop-on-error  x\\n  --define-var  x')
"""


@pytest.fixture
def offline(tmp_path: Path) -> Jobset:
    """kicad-cli leaves a file behind when it is asked to run a jobset."""
    ran = f"open({str(tmp_path / 'ran')!r}, 'w').close()\n"
    cli = fake_cli(tmp_path, VERSION.format(v="10.0.6") + HELP + "else:\n    " + ran)
    return Jobset(Tools(tmp_path, kicad_cli=cli), 10)


# manage_jobset ----------------------------------------------------------------------------------


async def test_scn_sc_inv_exp_010_edit(offline: Jobset) -> None:
    first = await offline.do("create")
    gerbers = await offline.do(
        "add_job", job={"type": "gerbers", "settings": {"layer_selection": "fabrication"}}
    )
    await offline.job("drill")
    await offline.do(
        "add_destination",
        destination={"type": "archive", "output_path": "fab/${PROJECTNAME}.zip"},
    )
    got = await offline.do("get")
    assert [j["type"] for j in got["jobset"]["jobs"]] == ["gerbers", "drill"]
    (destination,) = got["jobset"]["destinations"]
    assert (destination["jobs"], destination["type"]) == ([], "archive")
    assert len({first["revision"], gerbers["revision"], got["revision"]}) == 3
    assert not got["changed"]
    layers = got["jobset"]["jobs"][0]["settings"]["layers"]
    assert set(layers) == {*("F.Cu", "B.Cu", "F.Mask", "B.Mask", "F.SilkS", "B.SilkS", "Edge.Cuts")}
    assert (await offline.refuse("create"))["reason"] == "target_exists"


def _foreign() -> dict[str, Any]:
    return {
        "extra": {"z": 1, "a": [1.50, None]},
        "jobs": [
            {"id": "g", "type": "pcb_export_gerbers", "description": "G", "settings": {"q": 1}},
            {"id": "n", "type": "future_job", "new": True, "settings": {"deep": {"x": [1]}}},
            {"id": "d", "type": "pcb_export_drill", "description": "D", "settings": {"zz": 3}},
        ],
        "meta": {"filename": "outputs.kicad_jobset", "version": 1, "more": 2},
        "outputs": [
            {"id": "o", "type": "folder", "settings": {"output_path": "x"}, "only": ["g", "d"]}
        ],
    }


async def test_scn_sc_inv_exp_011(offline: Jobset) -> None:
    before = _foreign()
    offline.file.write_text(json.dumps(before))
    await offline.do("move_job", job={"id": "d"}, position=0)
    await offline.do("update_job", job={"id": "d", "description": "Holes"})
    removed = await offline.do("remove_job", job={"id": "g"})
    assert removed["warnings"][0]["code"] == "job_removed_from_destinations"
    jobs = (await offline.do("get"))["jobset"]["jobs"]
    assert [(j["id"], j["type"]) for j in jobs] == [("d", "drill"), ("n", "future_job")]
    assert jobs[1]["kicad_settings"] == {"deep": {"x": [1]}}
    after = json.loads(offline.file.read_text())
    assert after["jobs"] == [{**before["jobs"][2], "description": "Holes"}, before["jobs"][1]]
    assert after["outputs"] == [{**before["outputs"][0], "only": ["d"]}]
    assert {k: after[k] for k in ("extra", "meta")} == {k: before[k] for k in ("extra", "meta")}
    error = await offline.refuse("update_job", job={"id": "d", "settings": {"bogus": 1}})
    assert (error["kind"], error["reason"]) == ("invalid_argument", "unknown_setting")
    # Without its last job the destination would collect every job.
    error = await offline.refuse("remove_job", job={"id": "d"})
    assert error["reason"] == "only_job_of_destination"


async def test_scn_sc_inv_exp_012(tmp_path: Path) -> None:
    cli = fake_cli(tmp_path, VERSION.format(v="10.0.6"))
    jobset = Jobset(Tools(tmp_path, kicad_cli=cli), 9)
    await jobset.do("create")
    before = jobset.file.read_bytes()
    error = await jobset.refuse("add_job", job={"type": "stats"})
    assert (error["kind"], error["required_version"]) == ("unsupported_capability", "10")
    lock = jobset.folder / "~demo.kicad_pro.lck"
    lock.write_text('{"hostname": "h", "username": "u"}')
    error = await jobset.refuse("add_job", job={"type": "drill"})
    assert (error["kind"], error["reason"]) == ("not_permitted", "file_open_in_kicad")
    assert jobset.file.read_bytes() == before


@pytest.mark.parametrize(
    ("action", "more", "kind", "reason"),
    [
        ("add_job", {}, "invalid_argument", "job_required"),
        ("add_job", {"job": {}}, "invalid_argument", "type_required"),
        ("add_job", {"job": {"type": "pdf"}}, "invalid_argument", "unknown_job_type"),
        ("add_job", {"job": {"type": "schematic_hpgl"}}, "unsupported_capability", None),
        ("add_job", {"job": {"type": "copy_files"}}, "invalid_argument", "required"),
        ("update_job", {"job": {"id": "nope"}}, "not_found", None),
        ("move_job", {"job": {"id": "g"}, "position": 3}, "invalid_argument", "out_of_range"),
        ("add_destination", {"destination": {}}, "invalid_argument", "required"),
        ("remove_destination", {"destination": {"id": "nope"}}, "not_found", None),
        (
            "update_destination",
            {"destination": {"id": "o", "jobs": ["nope"]}},
            "invalid_argument",
            "unknown_job",
        ),
        ("get", {"expected_revision": "old"}, "conflict", "revision_mismatch"),
    ],
)
async def test_bad_edits(
    offline: Jobset, action: str, more: dict[str, Any], kind: str, reason: str | None
) -> None:
    offline.file.write_text(json.dumps(_foreign()))
    before = offline.file.read_bytes()
    error = await offline.refuse(action, **more)
    assert (error["kind"], error.get("reason")) == (kind, reason)
    assert offline.file.read_bytes() == before


@pytest.mark.parametrize(
    "settings",
    [
        {"layers": ["No.Such"]},
        {"layers": "F.Cu"},
        {"x2": 1},
        {"layer_selection": "some"},
        {"output": "../../up"},
        {"output": "/etc/x"},
    ],
)
async def test_bad_settings(offline: Jobset, settings: dict[str, Any]) -> None:
    await offline.do("create")
    error = await offline.refuse("add_job", job={"type": "gerbers", "settings": settings})
    assert error["kind"] in ("invalid_argument", "path_not_allowed")
    assert json.loads(offline.file.read_text())["jobs"] == []


async def test_kicad_9_names_the_schematic_pdf_itself(tmp_path: Path) -> None:
    cli = fake_cli(tmp_path, VERSION.format(v="9.0.6"))
    jobset = Jobset(Tools(tmp_path, kicad_cli=cli), 9)
    await jobset.do("create")
    job = {"type": "schematic_pdf", "settings": {"output": "docs/a.pdf"}}
    assert (await jobset.refuse("add_job", job=job))["reason"] == "bad_setting"


@pytest.mark.parametrize("text", ["", "[]", '{"jobs": 1}', '{"jobs": [{"id": "a"}]}', "{" * 9999])
async def test_unreadable_jobset(offline: Jobset, text: str) -> None:
    offline.file.write_text(text)
    assert (await offline.refuse("get"))["reason"] == "parse_failed"
    assert (await offline.fail())["reason"] == "parse_failed"


@pytest.mark.parametrize("kind", [k for k, t in JOB_TYPES.items() if t.until is None])
async def test_a_new_job_reads_back_as_itself(offline: Jobset, kind: str) -> None:
    await offline.do("create")
    needed = {"copy_files": {"source": "a"}, "execute_command": {"command": "x"}}.get(kind, {})
    await offline.job(kind, **needed)
    (job,) = (await offline.do("get"))["jobset"]["jobs"]
    assert (job["type"], job["kicad_settings"]) == (kind, {})
    assert needed.items() <= job["settings"].items()


# run_jobset: refused before kicad-cli starts ----------------------------------------------------


def _ran(jobset: Jobset) -> bool:
    return (jobset.tools.root / "ran").exists()


def _command(text: str) -> dict[str, Any]:
    return {"type": "special_execute", "settings": {"command": text}}


async def test_scn_sc_inv_exp_014_refused(offline: Jobset) -> None:
    await offline.do("create")
    added = await offline.do(
        "add_job", job={"type": "execute_command", "settings": {"command": "echo hi"}}
    )
    assert [w["code"] for w in added["warnings"]] == ["execute_command_not_allowlisted"]
    await offline.folder_to("out")
    error = await offline.fail()
    assert (error["kind"], error["reason"]) == ("not_permitted", "command_not_allowlisted")
    assert error["job"] == added["id"]
    assert not _ran(offline)


async def test_a_project_cannot_allow_its_own_commands(offline: Jobset) -> None:
    """Neither the config file that is found in a project folder nor one that is named there."""
    offline.write([_command("echo hi")])
    config = offline.folder / "open-kicad-mcp.toml"
    config.write_text('jobset_commands = ["echo"]\n')
    env = {"HOME": str(offline.tools.root)}
    found = load_settings(env=env, cwd=offline.folder)
    assert found.config_path == config
    assert found.jobset_commands == ()
    named = load_settings({"config": str(config)}, env=env, cwd=offline.folder)
    for settings in (found, named):
        tools = Tools(
            offline.tools.root,
            kicad_cli=offline.tools.root / "fake-cli",
            test_sandbox=False,
            config_path=settings.config_path,
            jobset_commands=settings.jobset_commands,
        )
        offline.tools = tools
        error = await offline.fail()
        assert error["reason"] == "command_not_allowlisted"
    assert not _ran(offline)


@pytest.mark.parametrize(
    "command",
    [
        *("echo hi; touch x", "echo hi | sh", "echo $(id)", "echo `id`", "echo ${HOME}"),
        *("cat x", "echo && id"),
        *(
            "echo @{1}",
            "echo hi\nid",
            "X=1 echo hi",
            "./echo",
            "",
            "echo 'a",
            "echo *",
            "echo && id",
        ),
    ],
)
async def test_only_an_allowed_program_with_plain_arguments(offline: Jobset, command: str) -> None:
    offline.tools.server.settings = _allowing(offline, "echo")
    offline.write([_command(command)])
    assert (await offline.fail())["reason"] == "command_not_allowlisted"
    assert not _ran(offline)


async def test_allowed_commands_do_not_run_in_the_sandbox(offline: Jobset) -> None:
    offline.tools.server.settings = _allowing(offline, "echo")
    offline.write([_command("echo hi")])
    assert (await offline.fail())["reason"] == "test_sandbox"
    assert not _ran(offline)


def _allowing(jobset: Jobset, *commands: str) -> Any:
    from dataclasses import replace

    return replace(jobset.tools.server.settings, jobset_commands=commands)


async def test_scn_sc_inv_exp_015_destination(offline: Jobset) -> None:
    offline.write([{"type": "pcb_export_drill"}], "/etc/okm-test")
    assert (await offline.fail())["kind"] == "path_not_allowed"
    offline.write([{"type": "pcb_export_drill"}], "../../../../../../etc/okm-test")
    assert (await offline.fail())["kind"] == "path_not_allowed"
    (offline.folder / "link").symlink_to("/etc")
    offline.write([{"type": "pcb_export_drill"}], "link/okm-test")
    assert (await offline.fail())["kind"] == "path_not_allowed"
    offline.write([{"type": "pcb_export_drill"}], "${NOPE}/x")
    assert (await offline.fail())["reason"] == "unresolved_variable"
    offline.write([{"type": "pcb_export_drill"}], "demo.kicad_pcb")
    assert (await offline.fail())["reason"] == "output_is_design_file"
    for folder in (".git", "sub/.GIT/hooks"):  # git runs what it finds there
        offline.write([{"type": "pcb_export_drill"}], folder)
        assert (await offline.fail())["reason"] == "git_folder"
    assert not _ran(offline)


def test_no_file_is_published_into_a_git_folder(tmp_path: Path) -> None:
    source = tmp_path / "staged"
    source.write_text("x")
    (tmp_path / "link").symlink_to(tmp_path / ".git")
    for target in (".git/config", "link/hooks/pre-commit"):
        pairs = [(source, tmp_path / "ok"), (source, tmp_path / target)]
        with pytest.raises(OkmError) as caught:
            publish_files(pairs, overwrite=True)
        assert caught.value.reason == "git_folder"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["link", "staged"]


def test_no_command_runs_where_the_quoting_means_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Settings(jobset_commands=("echo",))
    assert command_problem("echo 'a & b'", settings, None) is None
    with monkeypatch.context() as patch:
        patch.setattr("open_kicad_mcp.tools.export_manufacturing.jobset_commands.os.name", "nt")
        problem = command_problem("echo 'a & b'", settings, None)
    assert problem is not None
    assert "macOS and Linux" in problem


@pytest.mark.parametrize(
    ("job", "kind"),
    [
        ({"type": "zork"}, "unsupported_capability"),
        ({"type": "sch_export_plot_hpgl"}, "unsupported_capability"),
        ({"type": "pcb_drc", "settings": {"save_board": True}}, "not_permitted"),
        ({"type": "pcb_export_drill", "settings": {"output_dir": "../x"}}, "path_not_allowed"),
        ({"type": "pcb_export_drill", "settings": {"output_dir": "/tmp/x"}}, "path_not_allowed"),
        ({"type": "pcb_export_drill", "settings": {"report_filename": "../x"}}, "path_not_allowed"),
        ({"type": "pcb_export_drill", "settings": {"output_dir": "${UP}"}}, "path_not_allowed"),
        ({"type": "pcb_export_drill", "settings": {"output_dir": "${NO}"}}, "invalid_argument"),
        ({"type": "special_copyfiles", "settings": {"source": "/etc/hosts"}}, "path_not_allowed"),
        ({"type": "special_copyfiles", "settings": {"source": "leak/*"}}, "path_not_allowed"),
        (
            {"type": "special_copyfiles", "settings": {"source": "a", "dest": "../x"}},
            "path_not_allowed",
        ),
    ],
)
async def test_jobs_that_are_not_run(offline: Jobset, job: dict[str, Any], kind: str) -> None:
    leak = offline.folder / "leak"
    leak.mkdir()
    (leak / "hosts").symlink_to("/etc/hosts")
    offline.write([job])
    error = await offline.fail(define_vars={"UP": "../../x"})
    assert (error["kind"], error.get("job")) == (kind, "j0"), error
    assert not _ran(offline)


async def test_a_drc_job_that_would_hang_kicad(offline: Jobset) -> None:
    """KiCad 10 hangs for good on a creepage rule when the board has no closed outline."""

    def no_outline(root: Node) -> None:
        for item in list(root.nodes()):
            if any(n.head == "layer" and n.get() == "Edge.Cuts" for n in item.walk()):
                root.remove(item)

    edit(offline.project.board, no_outline)
    rules = "(version 1)\n(rule c (constraint creepage (min 2mm)))\n"
    offline.project.board.with_suffix(".kicad_dru").write_text(rules)
    offline.write([{"type": "pcb_export_drill"}, {"type": "pcb_drc"}])
    error = await offline.fail()
    assert (error["reason"], error["job"]) == ("creepage_needs_outline", "j1")
    assert not _ran(offline)
    offline.write([{"type": "pcb_export_drill"}])
    await offline.fail()  # the fake kicad-cli reports no job
    assert _ran(offline)


async def test_gencad_is_refused_on_kicad_9(tmp_path: Path) -> None:
    """It crashes KiCad 9 in a way that leaves a process that cannot be ended."""
    cli = fake_cli(tmp_path, VERSION.format(v="9.0.6") + HELP)
    jobset = Jobset(Tools(tmp_path, kicad_cli=cli), 9)
    jobset.write([{"type": "pcb_export_gencad"}])
    assert (await jobset.fail())["kind"] == "unsupported_capability"


async def test_kicad_cli_without_jobsets(tmp_path: Path) -> None:
    cli = fake_cli(tmp_path, VERSION.format(v="10.0.6") + "print('')")
    jobset = Jobset(Tools(tmp_path, kicad_cli=cli), 10)
    jobset.write([{"type": "pcb_export_drill"}])
    assert (await jobset.fail())["capability"] == "cli_jobset_run"


async def test_missing_parts(offline: Jobset) -> None:
    assert (await offline.fail())["what"] == "jobset"
    offline.write([{"type": "pcb_export_drill"}])
    assert (await offline.fail(destination="nope"))["what"] == "destination"
    offline.file.write_text('{"jobs": []}')
    assert (await offline.fail())["reason"] == "no_destination"


# run_jobset with KiCad --------------------------------------------------------------------------


@pytest.fixture
async def jobset(tools: KiCadTools) -> Jobset:
    made = Jobset(tools, tools.major)
    await made.do("create")
    return made


@pytest.mark.kicad
async def test_scn_sc_inv_exp_010_and_013(jobset: Jobset) -> None:
    await jobset.job("gerbers", layer_selection="fabrication")
    await jobset.job("drill")
    await jobset.do(
        "add_destination",
        destination={"type": "archive", "output_path": "fab/${PROJECTNAME}.zip"},
    )
    before = _files(jobset.folder)
    done = await jobset.run()
    assert [j["status"] for j in done["jobs"]] == ["ok", "ok"]
    assert done["outcome"] == {"status": "complete", "failed_items": []}
    assert done["status_source"] == "inferred"
    (destination,) = done["destinations"]
    archive = jobset.folder / "fab" / "demo.zip"
    assert destination["status"] == "ok"
    assert destination["files"] == [{"path": str(archive), "bytes": archive.stat().st_size}]
    names = {Path(n).name for n in zipfile.ZipFile(archive).namelist()}
    assert {"demo-PTH.drl", "demo-NPTH.drl", "demo-job.gbrjob"} <= names
    assert any("F_Cu" in n for n in names)
    after = _files(jobset.folder)
    del after["fab/demo.zip"]
    assert after == before


@pytest.mark.kicad
async def test_drill_job_matches_the_export_tool(jobset: Jobset) -> None:
    await jobset.job("drill")
    await jobset.folder_to("out")
    await jobset.run()
    direct = jobset.folder / "direct"
    await jobset.tools.ok("export_drill", board=str(jobset.project.board), output=str(direct))

    def holes(folder: Path) -> dict[str, list[str]]:
        return {
            p.name: [x for x in p.read_text().splitlines() if not x.startswith(";")]
            for p in folder.glob("*.drl")
        }

    assert holes(jobset.folder / "out") == holes(direct)
    assert "METRIC" in holes(direct)["demo-PTH.drl"]


@pytest.mark.kicad
async def test_gerber_job_matches_the_export_tool(jobset: Jobset) -> None:
    await jobset.job("gerbers")
    await jobset.folder_to("out")
    await jobset.run()
    direct = jobset.folder / "direct"
    await jobset.tools.ok(
        "export_gerbers", board=str(jobset.project.board), output=str(direct), include_drill=False
    )

    def plots(folder: Path) -> dict[str, list[str]]:
        stamps = ("%TF.CreationDate", "G04 Created by")
        return {
            p.name: [x for x in p.read_text().splitlines() if not x.startswith(stamps)]
            for p in folder.iterdir()
            if p.suffix != ".gbrjob"
        }

    assert plots(jobset.folder / "out") == plots(direct)


@pytest.mark.kicad
async def test_scn_sc_inv_exp_014_allowed(tools: KiCadTools, monkeypatch: Any) -> None:
    monkeypatch.delenv("OKM_TEST_SANDBOX", raising=False)  # only for this KiCad's own commands
    monkeypatch.setenv("OKM_SECRET_THING", "x")
    monkeypatch.setenv("SOME_API_KEY", "x")
    monkeypatch.setenv("DATABASE_URL", "x")
    tools.server.settings = _free(tools)
    jobset = Jobset(tools, tools.major)
    await jobset.do("create")
    for command, name in (("echo 'hi  there; ok'", "e"), ("env", "v"), ("pwd", "p")):
        job = {"command": command, "record_output": True, "output_path": f"{name}.txt"}
        added = await jobset.do("add_job", job={"type": "execute_command", "settings": job})
        assert added["warnings"] == []
    await jobset.folder_to("out")
    done = await jobset.run()
    assert [j["status"] for j in done["jobs"]] == ["ok"] * 3
    if tools.major == 9:
        return  # KiCad 9 records nothing
    out = jobset.folder / "out"
    assert (out / "e.txt").read_text() == "hi  there; ok\n"
    assert Path((out / "p.txt").read_text().strip()).samefile(jobset.folder)
    environment = (out / "v.txt").read_text()
    assert "SECRET" not in environment
    assert "API_KEY" not in environment
    assert "DATABASE_URL" not in environment
    assert "HOME=" in environment


def _free(tools: Tools) -> Any:
    from dataclasses import replace

    allowed = ("echo", "env", "pwd")
    return replace(tools.server.settings, test_sandbox=False, jobset_commands=allowed)


@pytest.mark.kicad
async def test_scn_sc_inv_exp_015_stop_on_error(jobset: Jobset) -> None:
    """The fixture has unconnected items, so its DRC job fails."""
    drc = await jobset.job("drc", fail_on_violations=True)
    await jobset.job("drill")
    await jobset.folder_to("out")
    error = await jobset.fail(stop_on_error=True)
    assert (error["kind"], error["reason"]) == ("external_tool_failed", "job_failed")
    assert error["outcome"]["status"] == "partial"
    assert [f["index"] for f in error["outcome"]["failed_items"]] == [0]
    assert [(j["id"] == drc, j["status"]) for j in error["jobs"]] == [
        (True, "failed"),
        (False, "not_run"),
    ]
    assert not (jobset.folder / "out").exists()


@pytest.mark.kicad
async def test_a_failed_destination_is_left_as_it_was(jobset: Jobset) -> None:
    drc = await jobset.job("drc")
    drill = await jobset.job("drill")
    bad = await jobset.folder_to("bad", jobs=[drc, drill])
    good = await jobset.folder_to("good", jobs=[drill])
    old = jobset.folder / "bad" / "demo-PTH.drl"
    old.parent.mkdir()
    old.write_text("old")
    done = await jobset.run()
    assert {d["id"]: d["status"] for d in done["destinations"]} == {bad: "failed", good: "ok"}
    assert done["outcome"]["status"] == "partial"
    assert _files(old.parent) == {old.name: b"old"}
    assert (jobset.folder / "good" / old.name).stat().st_size
    only = await jobset.run(destination=good)
    assert [j["status"] for j in only["jobs"]] == ["skipped", "ok"]
    assert only["outcome"]["status"] == "complete"


@pytest.mark.kicad
async def test_variables_and_copied_files(jobset: Jobset) -> None:
    (jobset.folder / "notes.txt").write_text("n")
    await jobset.job("copy_files", source="${WHAT}.txt", destination="docs")
    await jobset.folder_to("rel-${REV}")
    assert (await jobset.fail())["reason"] == "unresolved_variable"
    done = await jobset.run(define_vars={"WHAT": "notes", "REV": "2"})
    assert "define_vars_in_paths_only" in [w["code"] for w in done["warnings"]]
    (file,) = done["destinations"][0]["files"]
    assert Path(file["path"]).is_relative_to(jobset.folder / "rel-2")
    assert Path(file["path"]).read_text() == "n"


@pytest.mark.kicad
async def test_copied_design_files_replace_nothing(jobset: Jobset) -> None:
    await jobset.job("copy_files", source="demo.kicad_sch", destination="")
    await jobset.folder_to("release")
    await jobset.run()
    await jobset.run()  # the same content again is fine
    copy = jobset.folder / "release" / "demo.kicad_sch"
    copy.write_text("mine")
    assert (await jobset.fail())["reason"] == "output_is_design_file"
    assert copy.read_text() == "mine"


@pytest.mark.kicad
async def test_open_project_is_reported(jobset: Jobset) -> None:
    await jobset.job("drill")
    await jobset.folder_to("out")
    (jobset.folder / "~demo.kicad_pcb.lck").write_text("{}")
    done = await jobset.run()
    assert "open_in_kicad" in [w["code"] for w in done["warnings"]]


@pytest.mark.kicad
async def test_every_job_type_runs(jobset: Jobset) -> None:
    """One run with each type that this KiCad has, with the settings of a new job."""
    major = jobset.tools.major  # pyright: ignore
    special = ("gencad", "copy_files", "execute_command", "drc", "erc", "schematic_hpgl")
    kinds = [k for k, t in JOB_TYPES.items() if t.since <= major and k not in special]
    if not has_ply_export(jobset.tools.cli):  # pyright: ignore
        kinds.remove("ply")  # this KiCad's Open CASCADE is older than 7.7
    for kind in kinds:
        await jobset.job(kind, output=kind)
    for kind in ("drc", "erc"):
        await jobset.job(kind, fail_on_violations=False, output=kind)
    await jobset.folder_to("out")
    done = await jobset.run()
    made = {
        p.relative_to(jobset.folder / "out").parts[0] for p in (jobset.folder / "out").rglob("*")
    }
    assert {j["type"]: j["status"] for j in done["jobs"] if j["status"] != "ok"} == {}
    assert {k for k in (*kinds, "drc", "erc") if not any(m.startswith(k) for m in made)} == set()
