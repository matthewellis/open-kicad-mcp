# Development guide

How open-kicad-mcp is put together, how to add a tool, and how it is tested. The functional contract for every tool is in `docs/spec/`; the standing decisions are in `docs/DECISIONS.md`, and smaller choices are in `docs/decision-log.md`.

## Setup

```sh
uv sync --all-extras
make test                         # tests that need no KiCad, in parallel (about 2 minutes)
make test-kicad                   # KiCad-backed tests; they start their own sandboxed KiCad (WORKERS=4 for parallel)
uv run ruff check . && uv run ruff format --check . && uv run pyright
uv run python scripts/check_coverage.py
```

`make help` lists every target. `make test` runs the unit tests on every CPU core (pytest-xdist; `WORKERS=4` to limit) and logs each test as it starts and finishes to `test-logs/unit.log`; it prints the `tail -f` command to watch it. `make test-running` lists the tests that have started but not finished, which shows a hang at once. Any pytest run logs the same way when `OKM_TEST_LOG` names a file. Tests taking 5 s or more are marked `SLOW` in the log.

`make test-kicad` runs serially by default. `WORKERS=4` runs it on four workers (`--dist loadfile`, so each test file stays on one worker), each starting its own sandboxed KiCad; starts take turns under a lock, and every instance has its own config folder and socket. That takes about 15 minutes instead of 26 on the development Mac, but only on a quiet machine: with another KiCad test suite running alongside, KiCads starved of CPU stopped answering and 2 to 9 tests failed per run.

## Repository layout

```
src/open_kicad_mcp/
  server.py           builds the MCP server and registers the discovered toolsets
  toolsets.py         ToolSpec / Toolset contract and domain discovery
  settings.py         OKM_* settings and config files
  errors.py           the shared error model
  handles.py          revisions and opaque state handles
  kicad/              adapter layer: sexpr, formats, cli, ipc, sandbox, safety, and the
                      schematic, board and library models
  tools/<domain>/     one package per domain, exporting TOOLSETS
  providers/          opt-in online parts providers
  data/standards/     transcribed standards tables, one file per standard
tests/
  tools/<domain>/     domain tests
  kicad/              adapter tests
  fixtures/           fixture generator (projects are generated, never copied)
  harness/            tests of the harness itself
  real_world/         opt-in tests against public designs (docs/real-world-testing.md)
harness/
  runner/             scenario harness engine
  scenarios/          scenarios per domain
  rebuild/            rebuilds KiCad's demo designs through the tools (docs/rebuild-scorecard.md)
  prompt_eval/        Claude builds designs from written briefs; scored, drawn and reviewed
  real_world/         catalog of public KiCad designs
plugin/               Claude Code plugin and skills
scripts/              coverage check and real-world tooling
docs/
  spec/  DECISIONS.md  decision-log.md  kicad-feature-inventory.md  coverage.md
```

## Architecture rules

- **Tools are thin.** A tool validates inputs, calls the adapter layer in `open_kicad_mcp.kicad`, and shapes the result. Tool code never parses S-expressions, shells out to `kicad-cli` or opens IPC sockets itself.
- **Stateless protocol (MCP 2026-07-28).** No tool depends on what an earlier call did on the same connection. Project and board identity is an explicit `project` path argument, or an opaque handle returned by a previous call and passed back.
- **Units are millimetres** unless the spec says otherwise. Angles are degrees, counter-clockwise, matching KiCad's convention.
- **Errors** use the shared error model in `errors.py` (kind, message, hint, and structured details such as `reason`). Never return a success result for a partial failure.
- **Version handling** lives only in `kicad/formats.py` (the file-format table) and the IPC capability probe. Tools ask for capabilities by name, never by comparing version numbers.
- **KiCad access** goes through public interfaces only: the IPC API (kicad-python), `kicad-cli`, and KiCad's documented file formats. On KiCad 9 and 10 the IPC API covers only the PCB editor, so schematic work is file and kicad-cli based.

## Toolsets and discovery

Each domain is a package under `src/open_kicad_mcp/tools/` that exports `TOOLSETS: list[Toolset]`. Domains are discovered automatically (`toolsets.discover`); there is no central registry to edit, only `TOOLSET_ORDER` in `toolsets.py`, which fixes the listing order.

A `ToolSpec` declares:
- `name` (snake_case and unique), `description`, and Pydantic `input` and `output` models derived from `ToolInput` and `ToolOutput`. Input models are closed and strict; the published JSON schemas come from them.
- `handler`, an async function taking the validated input and a `ToolContext` (settings, KiCad access, warnings).
- `mode_class` (`read`, `export` or `write`), which decides which server modes list the tool (`OKM_MODE`: `readonly`, `manufacturing`, `write`), plus `access`, `destructive`, `idempotent` and `open_world`, which become the MCP tool annotations.

`tools/list` returns every tool the mode allows, in a fixed order. `OKM_EAGER_TOOLSETS=0` gives the small starter kit instead, and clients then load toolsets through the meta-tools.

## How writes work

- **Atomic writes.** Files are written to a temporary file, synced, then renamed into place (`kicad/safety.py`).
- **Format versions.** A file is never written in a newer format version than the one it was read in. Unknown tokens are kept on round-trip; the S-expression reader and writer (`kicad/sexpr.py`) give a byte-identical round trip on untouched files.
- **Transactions, journal and backups.** Edits that touch several files run as one transaction. Every edit is journalled under `<project>/.okm/`, and a timestamped backup goes to the per-user data folder before any destructive write. `undo_last_edit` uses the journal and backups.
- **Revisions and plans.** Results carry a revision (a hash of the file's bytes). Write tools refuse a stale revision with `conflict`, and many accept a dry run that returns a plan and the revision to apply it against.
- **Files open in KiCad.** A file that KiCad holds open is never written on disk. Where the IPC API covers the change, it is made live in KiCad and read back; otherwise the tool returns `not_permitted` with a hint to close the file.

## Adding a tool

1. Find or write its entry in the domain's spec file under `docs/spec/01-tools/`: inputs, outputs, behaviour and errors.
2. Add the input and output models and the handler in the domain package, keeping file and KiCad work in `open_kicad_mcp.kicad`.
3. Register a `ToolSpec` in the domain's `TOOLSETS`. A new toolset also needs its name in `TOOLSET_ORDER`.
4. Map the KiCad features it covers in `docs/coverage.md` / `docs/coverage.tsv`. `scripts/check_coverage.py` fails when a feature, a spec tool or a registered tool is not accounted for.
5. Write the tests below, and add harness scenarios for the tool in `harness/scenarios/<domain>.toml`.

Every source file starts with `# SPDX-License-Identifier: Apache-2.0`.

## Tests

Each tool has:
1. **Unit tests** that need no KiCad, using generated fixtures (`tests/fixtures/generator.py`) and file-level assertions. `tests/helpers.py` runs tools through the server's own dispatch.
2. **KiCad-backed tests** (`@pytest.mark.kicad`), which use the `kicad_sandbox` fixture. They check results with KiCad's own oracles: `kicad-cli` ERC, DRC and netlist export must accept the files the server writes, and live edits are read back from KiCad. `OKM_TEST_KICADS` picks the KiCad majors to test (default `all`, every installed KiCad; or a list such as `10` or `9,10`; a `10.99.x` nightly counts as `11`; a full version such as `9.0.9` picks one of two installs of a major). `OKM_TEST_SHARD=i/n` keeps share i of n of the selected tests, whole test files at a time (CI splits the KiCad tests this way). `OKM_REQUIRE_KICAD=1` turns a skip for a missing or unstartable KiCad into a failure.
3. **Acceptance scenarios** from `docs/spec/04-acceptance-scenarios.md`, implemented as tests named `test_scn_<id>`.
4. **Harness scenarios** in `harness/scenarios/`, run with `uv run python -m harness.runner` (see `harness/README.md`). `--kicad 9` runs the scenarios that name no KiCad release on KiCad 9. `--kicad 11` runs them on a KiCad 11 nightly build (version `10.99.x`), with fixtures in the KiCad 10 format.

5. **Prompt evaluation** (`harness/prompt_eval/`): end-to-end runs where Claude Code builds a whole design from a written brief, using only this server. See "Prompt evaluation" below.

The `real_world` marker selects opt-in tests that read public KiCad designs in place. They never run in CI; see `docs/real-world-testing.md`.

## Prompt evaluation

The tests and the harness check that each tool does what the spec says. The prompt evaluation checks something else: whether Claude, given a plain-language brief and only this server, can produce a finished design, and where the server or the skills get in its way.

```
uv run python -m harness.prompt_eval --list
uv run python -m harness.prompt_eval --show ldo-breakout   # read the exact prompt first
uv run python -m harness.prompt_eval ldo-breakout   # or: make prompt-eval BRIEF=ldo-breakout
```

For each brief, a run:
1. starts a headless Claude Code session with no built-in tools, no skills or user settings, and one MCP server: this one, inside the harness sandbox;
2. scores what the session left behind with kicad-cli;
3. draws the schematic and board;
4. has a second Claude session review and rate the result and propose improvements, each tagged `server`, `skills`, `brief` or `harness`;
5. writes `harness/runs/prompt-eval/<run>/report.html`, `feedback.md` and a `trace.md` per brief (the agent's narration, calls and results, which the terminal also shows live), and appends to `history.jsonl`.

Briefs live in `harness/prompt_eval/briefs/`. Reference briefs are written by an agent (`--write-briefs <design>`) from a design in the reference library, outside this repository, and are stored beside that design; their runs are also compared with the original. Review a brief with `--show` before running it.

Use it as a loop: run the briefs, act on `feedback.md` (a tool's errors or defaults, a skill's guidance), run them again, and compare the history in the report. Every brief costs a full Claude session, so run one at a time while iterating. `harness/prompt_eval/README.md` has the options and the isolation details.

## The KiCad sandbox

Tests and the harness never connect to a KiCad they did not launch. The user may have real projects open.

- `kicad/sandbox.py` launches a private KiCad PCB editor with its own home, config folder, `TMPDIR` and IPC socket, and proves that the socket is its own. On macOS it runs under a `sandbox-exec` profile that keeps it off KiCad's default socket; on Linux a private `TMPDIR` holds the socket.
- `tests/conftest.py` clears every KiCad socket variable for each test and sets sandbox mode, so the server refuses any socket the sandbox did not create.
- Throwaway scripts that start the server must set `OKM_TEST_SANDBOX=1` as well, or the server may find the user's own KiCad.
- Never run `kicad-cli pcb upgrade` on KiCad 10 in tests: it can hang for good.

KiCad 10 is the baseline and KiCad 9 is supported. Installs are found on PATH and in the usual locations (`/Applications/KiCad` on macOS; `/usr/bin` and `/usr/local/bin` on Linux).
