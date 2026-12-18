# SPDX-License-Identifier: Apache-2.0
"""``run_netlist_generator``: allowlisted generators only, and XSLT that cannot reach out."""

from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path

import pytest

from open_kicad_mcp.errors import OkmError
from open_kicad_mcp.kicad.discovery import private_env
from open_kicad_mcp.kicad.sandbox import SandboxInstall
from open_kicad_mcp.settings import NetlistGenerator
from open_kicad_mcp.tools.export_manufacturing import generators
from open_kicad_mcp.tools.export_manufacturing.generators import Places, run_program, transform
from tests.fixtures.generator import write_divider_project
from tests.helpers import Tools

from .conftest import KiCadTools

#: Written for these tests (Apache-2.0): one CSV row per part.
BOM_XSL = """<?xml version="1.0"?>
<xsl:stylesheet version="1.0" xmlns:xsl="http://www.w3.org/1999/XSL/Transform">
  <xsl:output method="text"/>
  <xsl:param name="separator" select="','"/>
  <xsl:template match="/">
    <xsl:text>Reference</xsl:text><xsl:value-of select="$separator"/><xsl:text>Value&#10;</xsl:text>
    <xsl:for-each select="export/components/comp">
      <xsl:value-of select="@ref"/><xsl:value-of select="$separator"/>
      <xsl:value-of select="value"/><xsl:text>&#10;</xsl:text>
    </xsl:for-each>
  </xsl:template>
</xsl:stylesheet>
"""
NETLIST = b"""<?xml version="1.0"?>
<export version="E"><components>
<comp ref="R1"><value>10k</value></comp><comp ref="R2"><value>4k7</value></comp>
</components></export>
"""


def _stylesheet(folder: Path, body: str) -> Path:
    path = folder / "probe.xsl"
    path.write_text(
        '<xsl:stylesheet version="1.0" xmlns:xsl="http://www.w3.org/1999/XSL/Transform" '
        'xmlns:exsl="http://exslt.org/common" extension-element-prefixes="exsl">'
        f'<xsl:output method="text"/><xsl:template match="/">{body}</xsl:template>'
        "</xsl:stylesheet>"
    )
    return path


def _places(tmp_path: Path) -> Places:
    project, staging = tmp_path / "project", tmp_path / "staging"
    for folder in (project, staging / "in", staging / "out"):
        folder.mkdir(parents=True)
    intermediate = staging / "in" / "bom.xml"
    intermediate.write_bytes(NETLIST)
    (project / "notes.xml").write_text("<a>inside</a>")
    return Places(intermediate, staging / "out", "bom", project)


def _xslt(places: Places, path: Path, *args: str) -> None:
    generator = NetlistGenerator("probe", "xslt", path, args)
    transform(generator, places, (places.project, path.parent, places.intermediate.parent))


# XSLT in this process ---------------------------------------------------------------------------


def test_a_stylesheet_reads_the_netlist_and_the_project(tmp_path: Path) -> None:
    places = _places(tmp_path)
    bom = tmp_path / "bom2csv.xsl"
    bom.write_text(BOM_XSL)
    _xslt(places, bom, "%O.csv", "separator=;")
    assert (places.out_dir / "bom.csv").read_text() == "Reference;Value\nR1;10k\nR2;4k7\n"
    body = "<xsl:value-of select=\"document(concat($dir, '/notes.xml'))/a\"/>"
    path = _stylesheet(tmp_path, body)
    path.write_text(
        path.read_text().replace("<xsl:template", '<xsl:param name="dir"/><xsl:template')
    )
    _xslt(places, path, "%O", "dir=%P")
    assert (places.out_dir / "bom").read_text() == "inside"


@pytest.mark.parametrize(
    "source",
    [
        "/etc/passwd",
        "file:///etc/passwd",
        "{outside}",
        "{project}/../secret.xml",
        "{link}",
        "http://127.0.0.1:9/x.xml",
        "ftp://127.0.0.1/x.xml",
    ],
)
def test_a_stylesheet_cannot_read_outside_the_project(tmp_path: Path, source: str) -> None:
    places = _places(tmp_path)
    secret = tmp_path / "secret.xml"
    secret.write_text("<a>secret</a>")
    (places.project / "link.xml").symlink_to(secret)
    url = source.format(outside=secret, project=places.project, link=places.project / "link.xml")
    styles = tmp_path / "styles"
    styles.mkdir()
    path = _stylesheet(styles, f"<xsl:value-of select=\"document('{url}')\"/>")
    with pytest.raises(OkmError) as error:
        _xslt(places, path)
    assert error.value.reason == "xslt_failed"
    assert not list(places.out_dir.iterdir())


def test_a_stylesheet_cannot_write_files(tmp_path: Path) -> None:
    places = _places(tmp_path)
    for href in ("{out}/bom.txt", "{root}/written.txt", "sub/new.txt"):
        target = href.format(out=places.out_dir, root=tmp_path)
        body = f'<exsl:document href="{target}" method="text">x</exsl:document>'
        with pytest.raises(OkmError):
            _xslt(places, _stylesheet(tmp_path, body))
    assert not list(places.out_dir.iterdir())
    assert not (tmp_path / "written.txt").exists()
    assert not (tmp_path / "sub").exists()


def test_entities_are_not_expanded(tmp_path: Path) -> None:
    places = _places(tmp_path)
    places.intermediate.write_text(
        '<?xml version="1.0"?><!DOCTYPE x [<!ENTITY e SYSTEM "file:///etc/passwd">]>'
        '<export><components><comp ref="&e;"><value>1</value></comp></components></export>'
    )
    bom = tmp_path / "bom2csv.xsl"
    bom.write_text(BOM_XSL)
    with pytest.raises(OkmError, match="external entity"):
        _xslt(places, bom, "%O.csv")
    assert not list(places.out_dir.iterdir())


def test_the_result_stays_in_the_output_folder(tmp_path: Path) -> None:
    places = _places(tmp_path)
    bom = tmp_path / "bom2csv.xsl"
    bom.write_text(BOM_XSL)
    with pytest.raises(OkmError, match="output folder"):
        _xslt(places, bom, str(tmp_path / "elsewhere.csv"))


# Programs ---------------------------------------------------------------------------------------


def _script(tmp_path: Path, text: str) -> NetlistGenerator:
    path = tmp_path / "gen.py"
    path.write_text(text)
    return NetlistGenerator("py", "python", path, ("%I", "%O.txt", "%B", "%P"))


async def test_a_python_generator_gets_its_arguments_and_a_clean_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OKM_JLCPCB_SECRET_KEY", "s3cret")
    monkeypatch.setenv("KICAD_API_TOKEN", "t0ken")
    monkeypatch.setenv("AWS_PROFILE", "x")
    places = _places(tmp_path)
    generator = _script(
        tmp_path,
        "import os, sys\n"
        "i, o, b, p = sys.argv[1:]\n"
        "open(o, 'w').write('\\n'.join([open(i).read()[:5], b, p, os.getcwd(), "
        "','.join(sorted(os.environ))]))\n"
        "print('done')\n",
    )
    ran = await run_program(generator, places, tmp_path, 30)
    assert ran.exit_code == 0
    assert ran.stdout_tail.strip() == "done"
    assert ran.argv[:2] == [sys.executable, "-I"]
    head, base, project, cwd, names = (places.out_dir / "bom.txt").read_text().split("\n")
    assert head == "<?xml"
    assert base == "bom"
    assert project == cwd == str(places.project)
    passed = set(names.split(",")) - {"__CF_USER_TEXT_ENCODING", "LC_CTYPE"}
    assert passed <= {"PATH", "HOME", "LANG", "LC_ALL", "TMPDIR"} | {
        n for n in passed if n.startswith("KICAD")
    }
    assert not {"OKM_JLCPCB_SECRET_KEY", "KICAD_API_TOKEN", "AWS_PROFILE"} & passed


async def test_a_hanging_generator_is_killed_with_its_children(tmp_path: Path) -> None:
    places = _places(tmp_path)
    marker = tmp_path / "child.pid"
    generator = _script(
        tmp_path,
        "import subprocess, sys, time\n"
        f"child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(600)'])\n"
        f"open({str(marker)!r}, 'w').write(str(child.pid))\n"
        "time.sleep(600)\n",
    )
    started = time.monotonic()
    with pytest.raises(OkmError) as error:
        await run_program(generator, places, tmp_path, 1.5)
    assert error.value.reason == "timeout"
    assert time.monotonic() - started < 15
    pid = int(marker.read_text())
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        await asyncio.sleep(0.1)
    else:
        pytest.fail("the generator's child survived")


# The tool ---------------------------------------------------------------------------------------


async def test_scn_sc_inv_exp_009(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = write_divider_project(tmp_path / "p")
    script = tmp_path / "gen.py"
    script.write_text("")
    configured = (
        NetlistGenerator("bom", "xslt", tmp_path / "missing.xsl"),
        NetlistGenerator("py", "python", script),
        NetlistGenerator("touch", "command", Path("/usr/bin/touch"), (str(tmp_path / "ran"),)),
    )
    launched: list[object] = []
    monkeypatch.setattr(generators.subprocess, "Popen", lambda *a, **k: launched.append(a))
    tools = Tools(tmp_path, netlist_generators=configured)
    args = {"schematic": str(project.schematic), "output": str(tmp_path / "bom.csv")}
    error = await tools.fail("run_netlist_generator", **args, generator="rm_everything")
    assert (error["kind"], error["reason"]) == ("not_permitted", "generator_not_allowlisted")
    assert error["configured"] == ["bom", "py", "touch"]
    monkeypatch.setenv("OKM_TEST_SANDBOX", "1")
    for name in ("py", "touch"):
        error = await tools.fail("run_netlist_generator", **args, generator=name)
        assert (error["kind"], error["reason"]) == ("not_permitted", "test_sandbox")
    assert not launched
    assert not (tmp_path / "ran").exists()
    error = await tools.fail("run_netlist_generator", **args, generator="bom")
    assert error["kind"] == "not_found"
    bad = {**args, "output": str(tmp_path / "-rf.csv")}
    error = await tools.fail("run_netlist_generator", **bad, generator="bom")
    assert error["reason"] == "unsafe_output_name"
    error = await Tools(tmp_path).fail("run_netlist_generator", **args, generator="bom")
    assert error["configured"] == []


async def test_xslt_needs_lxml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = write_divider_project(tmp_path / "p")
    style = tmp_path / "bom2csv.xsl"
    style.write_text(BOM_XSL)
    monkeypatch.setattr(generators.importlib.util, "find_spec", lambda name: None)
    tools = Tools(tmp_path, netlist_generators=(NetlistGenerator("bom", "xslt", style),))
    error = await tools.fail(
        "run_netlist_generator",
        schematic=str(project.schematic),
        output=str(tmp_path / "bom.csv"),
        generator="bom",
    )
    assert (error["kind"], error["capability"]) == ("unsupported_capability", "xslt")


@pytest.mark.kicad
async def test_scn_sc_inv_exp_008(
    kicad_install: SandboxInstall, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value in private_env(tmp_path / "env").items():
        monkeypatch.setenv(name, value)
    style = tmp_path / "bom2csv.xsl"
    style.write_text(BOM_XSL)
    tools = KiCadTools(
        tmp_path,
        kicad_cli=str(kicad_install.cli),
        netlist_generators=(NetlistGenerator("csv_bom", "xslt", style, ("%O.csv",)),),
    )
    project = write_divider_project(tmp_path / "p", major=int(kicad_install.version.split(".")[0]))
    output = tmp_path / "out" / "bom.csv"
    done = await tools.ok(
        "run_netlist_generator",
        schematic=str(project.schematic),
        generator="csv_bom",
        output=str(output),
    )
    rows = output.read_text().splitlines()
    assert rows[0] == "Reference,Value"
    assert {"R1,10k", "R2,4k7"} <= set(rows)
    assert done["process"]["exit_code"] == 0
    assert done["generator"] == {
        "name": "csv_bom",
        "kind": "xslt",
    }
    assert sorted(p.name for p in output.parent.iterdir()) == ["bom.csv"]
    assert done["intermediate_xml"] is None
    assert done["kicad_cli"]["exit_code"] == 0


@pytest.mark.kicad
async def test_kept_intermediate_and_variants(
    kicad_install: SandboxInstall, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value in private_env(tmp_path / "env").items():
        monkeypatch.setenv(name, value)
    style = tmp_path / "bom2csv.xsl"
    style.write_text(BOM_XSL)
    major = int(kicad_install.version.split(".")[0])
    tools = KiCadTools(
        tmp_path,
        kicad_cli=str(kicad_install.cli),
        keep_intermediate=True,
        netlist_generators=(NetlistGenerator("csv_bom", "xslt", style, ("%O.csv",)),),
    )
    project = write_divider_project(tmp_path / "p", major=major)
    args = {
        "schematic": str(project.schematic),
        "generator": "csv_bom",
        "output": str(tmp_path / "bom.csv"),
    }
    done = await tools.ok("run_netlist_generator", **args)
    kept = Path(done["intermediate_xml"])
    assert kept.is_relative_to(tmp_path / "data")
    assert b"<export" in kept.read_bytes()
    if major == 9:
        error = await tools.fail("run_netlist_generator", **args, variant="Lite")
        assert error["kind"] == "unsupported_capability"
    else:
        error = await tools.fail("run_netlist_generator", **args, variant="Nope")
        assert error["reason"] == "unknown_variant"
