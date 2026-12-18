# Prompt evaluation

Gives Claude Code a written brief and only open-kicad-mcp, lets it build the whole design, then
scores, draws and reviews the result. Each run proposes concrete improvements to the server, its
skills, the briefs or the harness, and keeps a history so you can see whether a change helped.

`make prompt-eval BRIEF=ldo-breakout` runs one brief; `make help` lists the other targets.

```
uv run python -m harness.prompt_eval --list                  # every brief
uv run python -m harness.prompt_eval --show ldo-breakout     # the exact prompt; nothing runs
uv run python -m harness.prompt_eval ldo-breakout            # build, score, review one brief
uv run python -m harness.prompt_eval --all --model opus
uv run python -m harness.prompt_eval --review harness/runs/prompt-eval/<run>   # review again
```

Each brief costs one full Claude Code session (often 50 to 200 tool calls), plus a shorter one
for the review. Start with one brief.

## Watching the agent work

While a brief runs, the terminal shows the agent's narration, each tool call and each error as
they happen. The building agent is asked to narrate: a sentence or two before each step on what
it is doing and why (`--no-narrate` turns this off; `--quiet` prints one progress line a minute
instead). Afterwards `<run>/<brief>/trace.md` holds the whole timeline (narration, each call
with its arguments, each result, errors marked), and the report shows it too.

Claude Code does not pass the model's thinking text on in `--print` mode: the thinking blocks
arrive empty. The trace marks where thinking happened, and the narration gives the reasons.

## What a run does

1. **Build.** A headless `claude -p` session gets the brief as its message and fixed
   instructions (folder, what "finished" means) plus the plugin's skills as its system prompt.
2. **Score.** kicad-cli checks what is left in the folder: parts and footprints, ERC, outline,
   routing, DRC with schematic parity, Gerber export, fabrication outputs, and the brief's own
   limits (`[expect]`: layers, size, part count).
3. **Draw.** The schematic and both board sides as PNG, and 3D views of both sides.
4. **Review.** A second Claude session reads everything (pictures included) and rates the
   design on a fixed rubric (brief fit, electrical, schematic, layout, manufacturability,
   process, and an overall 1 to 10). It lists findings with evidence and proposes improvements,
   each tagged `server`, `skills`, `brief` or `harness`.
5. **Report.** `harness/runs/prompt-eval/<run>/report.html` shows, for each brief, the exact
   prompt, the pictures, the review, the checks, the session's numbers, Claude's own summary and
   every tool call. `feedback.md` collects all proposed improvements by target.
   `harness/runs/prompt-eval/history.jsonl` keeps one line per brief per run (commit, model,
   checks, ratings), and the report shows earlier runs of the same brief.

The improvement loop: read `feedback.md`, change the server or the skills, run the same briefs
again, and compare the ratings and checks in the report's history table.

## Reference briefs

A reference brief is written from a known open design, so the result can be compared with the
original. The designs come from the reference library that `harness/rebuild` uses
(`~/projects/okm-reference-designs`, outside this repository, with their own licences).

```
uv run python -m harness.prompt_eval --write-briefs sonde_xilinx
uv run python -m harness.prompt_eval ref-sonde_xilinx-functional ref-sonde_xilinx-detailed
```

`--write-briefs` runs a brief-writer agent on a throwaway copy of the design. It writes two
briefs beside the design, in `<library>/<design>/briefs/`, never in this repository:

- `functional`: what a customer would ask for: purpose, interfaces, power, size, layers.
- `detailed`: the same plus the full part list and how the parts connect.

Read both before running them. For a reference brief the report adds a measured comparison
(part kinds, value and footprint overlap, nets, layers, outline, and a pin-for-pin netlist match
when designators line up), the original's pictures, and the reviewer's similarity score
from 1 to 10.

## Isolation

- **The building session** has no built-in tools: no shell and no file access. It has no skills,
  plugins, hooks or user settings, and one MCP server, open-kicad-mcp. That server runs under the
  harness sandbox (see `harness/README.md`), can write only in the case's temporary folder, and
  reaches no KiCad. The session's `init` event is checked, and the session is stopped if it offers
  anything else.
- **The reviewer and the brief writer** can only read files in their own folder, and have no
  MCP servers.
- **Environment.** Claude Code runs with a scrubbed environment, so the server never sees the
  caller's KiCad or server settings.
- **Router.** Freerouting, if found in `~/.local/share/freerouting`, is copied into the case
  folder for the server. `--no-router` leaves it out.

Options: `--model`, `--review-model`, `--timeout-min` (default 45), `--no-skills`, `--no-narrate`, `--quiet`,
`--starter-kit` (list only the starter kit and let Claude load toolsets; see the decision log), `--no-review`, `--claude`,
`--output`, `--library`.

Briefs are TOML files in `briefs/`: `title`, `prompt`, and an optional `[expect]` table with
`copper_layers`, `max_width_mm`, `max_height_mm` and `min_components`.
