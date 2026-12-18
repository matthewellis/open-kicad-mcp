# Contributing

Thanks for helping. [docs/development.md](docs/development.md) explains how the server is put together, how to add a tool and how the tests are organised.

## Licensing
- Contributions must be your own work, or come from a source whose licence is compatible with Apache-2.0, with its notices kept.
- Every source file starts with `# SPDX-License-Identifier: Apache-2.0`.
- New dependencies must have a licence compatible with Apache-2.0: MIT, BSD, Apache-2.0, ISC, PSF, or MPL-2.0 used unmodified. An LGPL library may be used only unmodified and separately installed. Do not add GPL or AGPL runtime dependencies.
- By contributing, you agree your contribution is licensed under Apache-2.0 (section 5 of the licence).

## Development
```sh
uv sync --all-extras
uv run pytest                 # unit tests
uv run pytest -m kicad        # needs a KiCad install; the tests launch their own sandboxed instance
uv run ruff check . && uv run ruff format --check . && uv run pyright
```

Tests never connect to a KiCad they did not start. Don't change that.

## Continuous integration
`.github/workflows/tests.yml` runs `lint` and `unit` on every push and pull request. The two KiCad jobs take over an hour, so they run only when the workflow is started by hand (Actions, tests, Run workflow, or `gh workflow run tests --ref <branch>`); start them before merging a change that touches the KiCad layer or the tools. The workflow has read-only access to the repository, cancels runs that a newer push replaces, and caches uv's downloads by `uv.lock`.

| Job | Runs on | What it does |
|---|---|---|
| `lint` | ubuntu-latest | `uv sync --all-extras --locked`, `ruff check`, `ruff format --check`, `pyright`, `scripts/check_coverage.py` |
| `unit` | ubuntu-latest, Python 3.11 to 3.14 | `pytest -m "not kicad"` |
| `kicad 10 (tests)` | ubuntu-24.04 | installs KiCad 10 and its stock libraries from `ppa:kicad/kicad-10.0-releases`, then runs `pytest -m kicad` under `xvfb-run` |
| `kicad 10 (harness)` | ubuntu-24.04 | the same install, then the harness for every domain |

CI runs on Linux only. macOS is covered by local runs (the full suite and the harness, as in [docs/development.md](docs/development.md)). The PPA carries the latest KiCad 10 release, which can be newer than a local install, so tests that depend on a KiCad release check the installed version.

The harness job uploads the harness's JSON and Markdown reports as the `harness-reports` artifact.

Notes:
- **Private KiCads only.** Each KiCad test starts its own private KiCad, with its own home, config folder and `TMPDIR`. On Linux, KiCad's API socket is in its temporary folder, so it stays in the sandbox's folder. Xvfb gives KiCad a display.
- **No silent skips.** The `kicad 10` jobs set `OKM_REQUIRE_KICAD=1`. A KiCad test that would skip because a KiCad major in `OKM_TEST_KICADS` is missing or would not start fails instead. Every other skip reason is listed with `-rs`.
- **Harness isolation on Linux.** The harness runs each server under bubblewrap (`bwrap`): a read-only file system, an empty home, `/tmp` and `/run`, and no network. The job allows the user namespaces that bubblewrap needs, which Ubuntu 24.04 limits by default. The harness proves the isolation before it starts any server, as it does with `sandbox-exec` on macOS.
- **Never in CI:**
  - the `real_world` suite, which reads designs fetched by hand (`tests/real_world` is ignored; see [docs/real-world-testing.md](docs/real-world-testing.md));
  - `kicad-cli pcb upgrade`.

To run a `kicad`-job step locally on Linux, use `xvfb-run -a uv run pytest -m kicad`.

See [docs/development.md](docs/development.md) for the architecture and the per-domain layout.
