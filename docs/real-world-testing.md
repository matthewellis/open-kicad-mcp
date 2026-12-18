# Testing against real-world KiCad designs

Besides the fixtures it generates, open-kicad-mcp is tested against public KiCad designs from GitHub: hand-edited, plugin-written and odd-version files from real use. This page covers the catalog of those designs, how to fetch them, how to run the tests, and the rules for using them.

## The catalog

| Path | What |
|---|---|
| `harness/real_world/catalog.json` | 412 repos: name, URL, tier, category, licence, KiCad version, pinned commit, main board path and size, file counts. The source of truth. |
| `harness/real_world/README.md` | Readable table generated from the catalog. Regenerate it when the catalog changes; don't edit it by hand. |
| `harness/real_world/__init__.py` | Loads the catalog, screens it and finds each design's files. |
| `scripts/fetch_real_world.py` | Sparse, blob-filtered, depth-1 clone of each repo at its pinned commit, checking out only KiCad files (`*.kicad_pro/sch/pcb/prl/dru/sym/mod`, lib tables) plus top-level LICENSE/README. Re-running skips repos already at the pinned commit. Standard library only. |
| `~/.local/share/okm-real-world/<owner>__<repo>/` | The downloaded designs, **outside the repo**. `OKM_REAL_WORLD_DIR` points elsewhere. |

**Tiers**
- **A (69):** 67 designs on KiCad 8, 9 or 10 with a recognised licence, at least 100 stars and a main board of at least 150 KB. Plus two corpora: `KiCad/kicad-source-mirror` (about 480 boards and 500 schematics from KiCad's own QA and demos, GPL-3.0) and `hackclub/OnBoard` (about 240 small student boards, no licence).
- **B (238):** KiCad 6 or later, with a recognised licence or at least 200 stars, and a main board of at least 50 KB.
- **C (105):** the other KiCad 6+ repos. Listed but not fetched by default.

Tier A covers KiCad 8, 9 and 10 in roughly equal numbers (25, 22, 22). Across the whole catalog KiCad 6 and 7 are common, so tier B is where the upgrade paths get exercised. `category` is `design`, `corpus` or `tooling`. Tooling covers plugin and library repos such as KiKit and kicad-jlcpcb-tools, which carry test boards. The tooling flag comes from a keyword heuristic, so expect a few misfiles.

Tooling repos (AI, agent or MCP projects for KiCad) are left out of the catalog, which only holds designs. `harness/real_world/__init__.py` screens the catalog again before any design is opened: it drops entries whose name, description or topics match the screen keywords, tooling repos that mention AI, agents or MCP, and repos with `ai` as a name part. Keep that screen when extending the catalog.

## Fetching

Tiers A and B together are about 2,900 boards and 4,200 schematics, 6 GB on disk.

```sh
uv run python scripts/fetch_real_world.py --tier B        # tiers A and B; skips repos already current
uv run python scripts/fetch_real_world.py --only-tier C   # tier C only
uv run python scripts/fetch_real_world.py --name owner/repo
```

The catalog is a snapshot of default-branch heads. The commits are pinned, so fetching is reproducible; repos that are later deleted or force-pushed will fail to fetch. Rebuilding the catalog means rerunning the collection: GitHub search by topics and keywords, plus code search for `.kicad_pro`, `.kicad_sch` and `.kicad_pcb`; then a metadata pass; then each repo's tree at its head commit.

## Running the tests

- **pytest suite.** Tests in `tests/real_world/` carry the `real_world` marker and are off by default. Run them with `uv run pytest -m real_world tests/real_world`, or set `OKM_REAL_WORLD=1`. They are parametrised per design (tiers A and B, after the screen) and skip when the designs are not fetched. `OKM_REAL_WORLD_DIR` overrides the designs folder.
- **S-expression round trip.** `uv run python scripts/real_world_roundtrip.py [--name owner/repo]` parses and rewrites every schematic, board, symbol library and footprint, checks that the result is byte-identical, and times it. The report goes to `harness/runs/real_world/` (not committed).
- **Read-only tools.** `uv run python scripts/real_world_reads.py [--name owner/repo ...]` calls the read-only project, schematic, board, review and verification tools on each design through the stdio server and checks the counts against kicad-cli's netlist. Its report goes outside version control.

Reports give counts and failures by repo and file kind. None of this runs in CI: CI ignores `tests/real_world` by path, because naming `real_world` in `-m`, even as `not real_world`, turns the suite on.

## Rules

- **Never copied into the repo.** Every fixture is created fresh. Never copy a real-world file, or a trimmed or edited derivative of one, into `tests/`, `harness/scenarios/` or anywhere else in the repository. Tests read the designs in place and skip when they are missing.
- **Licences.** Each design keeps its own licence (`license` / `license_class` in the catalog). Repos marked `none` are all rights reserved, so read them locally and never redistribute them. Don't quote design content (part values, net names, text) in committed docs or test expectations. Behaviour counts, such as "parsed", "round-trip identical" or "DRC count matches kicad-cli", are fine.
- **KiCad safety.** Anything that opens these designs in KiCad uses the sandbox fixture (private config dir and IPC socket, `OKM_TEST_SANDBOX=1`), as every other KiCad-backed test does. Work on a throwaway copy (the `throwaway` fixture), never the fetched tree: the server writes files, and KiCad writes `.kicad_prl`, lock and backup files.

## Known limits

- The KiCad version comes from the largest board's `generator_version`. When that is missing (KiCad 6 and 7), it is mapped from the `(version YYYYMMDD)` date: 20211014 is 6, 20221018 is 7, 20240108 is 8 and 20241229 is 9. Later dates count as 10. A repo can hold older or newer boards besides its largest one.
- Repos under 30 stars, forks, KiCad 5-only designs and repos without both a schematic and a board were dropped as a quality filter, which also dropped some good small designs.
- Some projects depend on libraries outside the repo (a global sym-lib or fp-lib that isn't vendored). Expect missing-library warnings. That is realistic input, not a fetch bug.
- The largest boards (main board above 10 MB) are useful for edit latency; the read-only runner skips boards over 30 MB and the round trip skips files over 50 MB.
