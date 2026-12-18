# SPDX-License-Identifier: Apache-2.0
"""The rules shared by every export, with a stand-in for kicad-cli."""

from __future__ import annotations

import sys
from collections.abc import Mapping
from pathlib import Path

import pytest

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.cli import CliRunner, Output
from open_kicad_mcp.kicad.export import Options, output_path
from open_kicad_mcp.settings import Settings

from .test_cli import fake_cli


def test_options_keep_order_and_skip_what_was_not_given() -> None:
    options = (
        Options()
        .switch("--a", True)
        .switch("--b", False)
        .value("--c", None, field="c")
        .value("--d", "", field="d")
        .value("--e", "-", field="e")
        .joined("--f", ["x", "y"], field="f")
        .variables({"A": "1", "B": "two words"})
    )
    assert options.args == [
        "--a", "--d", "", "--e", "-", "--f", "x,y",
        "--define-var", "A=1", "--define-var", "B=two words",
    ]  # fmt: skip
    for bad in (
        lambda: Options().value("--c", "-x", field="c"),
        lambda: Options().joined("--c", ["a,b"], field="c"),
        lambda: Options().variables({"1A": "x"}),
    ):
        with pytest.raises(OkmError) as caught:
            bad()
        assert caught.value.kind is ErrorKind.INVALID_ARGUMENT


def test_output_path_refuses_design_files_links_and_the_wrong_kind(tmp_path: Path) -> None:
    settings = Settings(allowed_roots=(tmp_path,))
    link = tmp_path / "link.csv"
    link.symlink_to(tmp_path / "real.csv")
    for name in ("a.kicad_pro", "A.KICAD_PCB", "sym-lib-table", "link.csv"):
        with pytest.raises(OkmError) as caught:
            output_path(str(tmp_path / name), settings)
        assert caught.value.reason == "output_is_design_file"
    (tmp_path / "file").write_text("x")
    for name, kind in ((".", "file"), ("file", "directory")):
        with pytest.raises(OkmError, match="must be a"):
            output_path(str(tmp_path / name), settings, kind=kind)  # type: ignore[arg-type]
    with pytest.raises(OkmError) as caught:
        output_path(str(tmp_path / "file"), settings, overwrite=False)
    assert caught.value.kind is ErrorKind.CONFLICT
    with pytest.raises(OkmError) as caught:
        output_path(str(tmp_path.parent / "x"), settings)
    assert caught.value.kind is ErrorKind.PATH_NOT_ALLOWED
    assert output_path(str(tmp_path / "new/x.csv"), settings) == tmp_path.resolve() / "new/x.csv"


@pytest.mark.skipif(sys.platform == "win32", reason="the fake CLI is a script")
async def test_placement_chooses_names_and_can_stop_the_publication(tmp_path: Path) -> None:
    body = "for n in 'ab': open(os.path.join(args[0], n), 'w').write(n)"
    runner = CliRunner(fake_cli(tmp_path, body))
    out = tmp_path / "out"

    def only_b(staged: Mapping[str, Path]) -> dict[str, Path]:
        assert sorted(staged) == ["a", "b"]
        return {"b": out / "renamed"}

    result = await runner.run([Output("d", only_b, "directory")])
    assert result.files == (out.resolve() / "renamed",)
    assert [p.name for p in out.iterdir()] == ["renamed"]

    def refuse(staged: Mapping[str, Path]) -> dict[str, Path]:
        raise OkmError(ErrorKind.EXTERNAL_TOOL_FAILED, "no")

    with pytest.raises(OkmError, match="no"):
        await runner.run([Output("d", refuse, "directory")])

    (out / "x").symlink_to(tmp_path / "design.kicad_sch")
    with pytest.raises(OkmError) as caught:
        await runner.run([Output("d", lambda staged: {"a": out / "x"}, "directory")])
    assert caught.value.reason == "output_is_design_file"


@pytest.mark.skipif(sys.platform == "win32", reason="the fake CLI is a script")
async def test_late_failure_says_what_was_published(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    real = os.replace

    def flaky(source: Path, target: Path) -> None:
        if Path(target).name == "b":
            raise OSError(5, "boom")
        real(source, target)

    monkeypatch.setattr(os, "replace", flaky)
    body = "for n in 'ab': open(os.path.join(args[0], n), 'w').write(n)"
    with pytest.raises(OkmError) as caught:
        await CliRunner(fake_cli(tmp_path, body)).run([Output("d", tmp_path / "o", "directory")])
    assert caught.value.kind is ErrorKind.OUTCOME_UNCERTAIN
    assert [Path(p).name for p in caught.value.fields["published"]] == ["a"]
    assert [p.name for p in (tmp_path / "o").iterdir()] == ["a"]
