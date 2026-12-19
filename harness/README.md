# Harness

Runs open-kicad-mcp as a **black box** over MCP stdio against the scenarios, and checks each step against what the spec expects. kicad-cli and a private, sandboxed KiCad serve as oracles.
See `docs/development.md` for how the harness fits with the test suite.

```
uv run python -m harness.runner                                  # every scenario
uv run python -m harness.runner --scenario SC-PRJ-001
uv run python -m harness.runner --domain libraries               # one scenario file
uv run python -m harness.runner --kicad 9                        # on KiCad 9 (default: newest)
uv run python -m harness.runner --shard 2/3                      # every third scenario, from the second
```

It exits with 0 when every step passes, 1 when a step fails or a tool is missing, 2 for a bad request and 3 when isolation cannot be proven.

- `runner/`: the engine. `runner/scenarios.py` describes the scenario file format.
- `scenarios/<domain>.toml`: fixtures, tool-call steps, and what the spec expects.
- `rebuild/`: rebuilds KiCad's demo designs through the tools and compares the results (`docs/rebuild-scorecard.md`).
- `prompt_eval/`: Claude builds whole designs from written briefs through the server; the results are scored, drawn and reviewed (`prompt_eval/README.md`).
- `real_world/`: the catalog of public KiCad designs used by the `real_world` tests (`docs/real-world-testing.md`).
- `runs/`: report output (git-ignored).

Rules:
- A scenario with `kicad = "<board>"` starts a private KiCad for the run. The server reaches it
  through a relay socket in its own folder, so it can never reach another instance.
- `kicad_version = "9"` in a scenario builds its fixture in the KiCad 9 format, and gives OKM KiCad 9's
  `kicad-cli` and, with `kicad = ...`, a private KiCad 9. Without it the newest KiCad is used.
- `min_kicad = "10"` marks a scenario that needs KiCad 10: a feature KiCad 9 lacks, KiCad 10's answer,
  or KiCad 10 file text in its edits. `--kicad 9` reports its steps as skipped, with that reason.
- A step with `name = "dry"` can be used by later steps of the same scenario:
  `expected_plan_revision = "{steps.dry.plan_revision}"` takes that value from the named step's
  result (any dotted path works). A missing value fails the step. `runner/scenarios.py` has the
  details.
- `expect.exports` asks kicad-cli to plot the named files: KiCad itself must accept what OKM wrote.
- The server starts once per scenario.
- The server runs under an OS sandbox (`sandbox-exec` on macOS, bubblewrap on Linux) with no network, no access to the user's home or `/tmp/kicad`, and no way to signal other processes. A probe proves this before each run; without proof nothing starts.
