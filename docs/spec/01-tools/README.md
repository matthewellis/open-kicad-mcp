# 01-tools: tool catalogue conventions

SPDX-License-Identifier: Apache-2.0

This folder is the tool contract for open-kicad-mcp (OKM). There is one file per domain. Every tool entry follows the template below. Cross-cutting rules (units, grid, UUIDs, safety, configuration) are in `../02-behaviours.md`. Architecture (adapters, registry, transports, error model, handles) is in `../00-architecture.md`. Algorithms referenced as "A-xx" are in `../03-algorithms.md`. Scenario IDs "SC-xx" are in `../04-acceptance-scenarios.md`.

| File | Domain | Toolsets |
|---|---|---|
| `meta.md` | Always-visible meta-tools | (none; always listed) |
| `project.md` | Project files, live KiCad status, editor navigation, import, GUI driver (excluded by owner ruling), version control | `project`, `editor`, `import`, `vcs` |
| `config.md` | Design preferences and design guidelines; KiCad's own settings files | `config`, `kicad_settings` |
| `schematic.md` | Schematic editing, wiring, analysis, hierarchy, layout, views, variants, templates, design blocks, simulation, drawing sheets | `sch_edit`, `sch_wiring`, `sch_analysis`, `sch_layout`, `sch_hierarchy`, `templates`, `design_blocks`, `simulation`, `drawing_sheets` |
| `pcb.md` | Board setup, graphics, footprints, schematic-to-board sync, board render | `pcb_board`, `pcb_footprints` |
| `routing.md` | Nets, tracks, vias, zones, net classes, autorouting | `routing`, `autoroute` |
| `placement.md` | Placement scoring, planners, ratsnest, clearance pre-checks | `placement` |
| `libraries.md` | Library browsing, library tables, symbol and footprint authoring, footprint generators, image conversion, KiCad Plugin and Content Manager | `libraries`, `library_authoring`, `pcm` |
| `verification.md` | ERC, DRC, design rules, readiness gate, file validation | `verification` |
| `export-manufacturing.md` | Plots, fabrication outputs, BOM, netlists, manufacturing package, jobsets, Gerber viewing and comparison | `export`, `manufacturing`, `jobsets`, `gerber` |
| `parts-sourcing.md` | JLCPCB catalogue, datasheets, part qualification, registry, Digi-Key | `parts`, `parts_online` |
| `review.md` | Design audits, consolidated review, design requirements | `review` |
| `calculators.md` | Engineering calculators (track current, vias, transmission lines, resistors, regulators, attenuators, fusing, propagation, reference tables) | `calculators` |

The starter kit (loaded at startup) is `project` and `config`, plus the meta-tools.

Tool count: 415 active tools: 302 core tools, 111 added from the KiCad feature inventory (in the sections "Inventory-derived additions" at the end of each domain file, and in `calculators.md`), plus `undo_last_edit` and `remove_design_guideline`. Inventory coverage per feature is in `docs/coverage.md`.

## Entry template

```
### `tool_name`
- **Toolset:** <toolset> · **Mode class:** read | export | write (meta.md §M4; when omitted in an entry it is derived: `readOnlyHint` true → read; tools in `export`/`manufacturing` → export; otherwise write) · **Access:** read | write-file | write-live | write-project-file | external · **Board access class:** (PCB tools only) live_only | live_preferred | file_only | project_file | n/a
- **Annotations:** readOnlyHint, destructiveHint, idempotentHint, openWorldHint (true/false each)
- **Purpose:** one or two sentences.
- **Input:**
  | Field | Type | Req | Default | Notes (units) |
- **Output:** fields of `structuredContent` (always JSON; also mirrored as one text item).
- **Side effects:** files written, live board changes, external processes.
- **Errors:** error kinds from the table below, with the trigger for each.
- **KiCad versions:** 10 baseline; 9 behaviour; 11 notes; capability needed.
- **Aliases:** other names accepted for this tool (informational; aliases are not registered unless `OKM_COMPAT_ALIASES=1`).
- **Notes:** (optional) design choices that need explaining, and why.
- **Scenarios:** SC-ids.
```

## Shared input conventions

- **Paths.** `project` (path to `.kicad_pro` or its directory), `schematic` (`.kicad_sch`), `board` (`.kicad_pcb`), `library` (`.kicad_sym` file or `.pretty` directory), `output` (file or directory). Paths must be absolute, or relative to the project directory when `project` is given. Every path is canonicalised and checked against the allowed roots (`OKM_ALLOWED_ROOTS`; 02-behaviours §8). A path outside them fails with `path_not_allowed`.
- **Lengths** in millimetres (float). **Angles** in degrees, counter-clockwise as shown on screen. **Coordinates** are KiCad sheet/board coordinates, +Y down. There is no per-call unit switch.
- **Optimistic concurrency.** Every mutating file tool accepts `expected_revision` (string, optional). If given and the file's current revision differs, the call fails with `conflict` and writes nothing. Every successful mutation returns the new `revision`. Revisions are defined in 00-architecture §6.
- **Plan/apply.** Tools that make multi-object or hard-to-undo changes take `dry_run` (bool, default `true`). A dry run returns a `plan` and a `plan_revision`. Applying requires `dry_run: false` and `expected_plan_revision` equal to a freshly computed plan revision; otherwise `stale_target`.
- **Board source selector** for board reads: `board_source`: `auto` (default; live if KiCad has this exact board open, else saved file) | `live` | `saved`.
- **Batch tools** take an `items` array. Atomicity is declared per tool: `atomic` (all-or-nothing, the default for anything that touches connectivity) or `per_item` (good items applied, failures reported in `outcome`).
- **Field names** are snake_case. References use `reference` (designator), pins use `pin` (pin number as string), nets use `net`.

## Shared output conventions

- Success: `isError: false`, `structuredContent` matches the tool's `outputSchema`.
- Every mutating tool returns `revision` (new file revision, or live board commit id) and `changed` (bool). A no-op returns `changed: false` and is still a success.
- Mutating tools that can partially succeed include `outcome`: `{status: complete|partial|failed|uncertain, requested, completed, failed_items: [{index, kind, message}], retry: {safe, scope, instruction} | null}`.
- Values are read back from the written file or the live board after the change, not echoed from input.
- Warnings go in `warnings: [{code, message}]`.

## Error kinds (summary; full model in 00-architecture §7)

An unparseable input file is `invalid_argument` with `reason: parse_failed`. A missing kicad-cli (or Java, Freerouting) is `external_tool_failed` with `reason: kicad_cli_not_found` (`java_not_found`, `freerouting_not_found`) and the locations searched; a present kicad-cli that lacks a needed subcommand or flag is `unsupported_capability`. An unset service endpoint uses `credentials_missing`.


| kind | Typical trigger | Retry safe |
|---|---|---|
| `invalid_argument` | schema or semantic validation failed (`field`, `reason`) | after fixing input |
| `not_found` | file, reference, pin, net, UUID, library item missing (`what`, `name`) | after fixing input |
| `path_not_allowed` | path outside allowed roots | no |
| `conflict` | revision mismatch, KiCad lock file present, target exists | after re-reading |
| `ambiguous_target` | identifier matches several objects (`candidates`) | after disambiguating |
| `stale_target` | plan revision or instance metadata out of date | after re-planning |
| `plan_blocked` | safety rule refused the change (net merge, locked item, routed pad) (`reasons`) | no, unless the input changes |
| `kicad_unavailable` | live KiCad required but unreachable or board not open (`ipc_failure`) | yes, once KiCad is ready |
| `wrong_document` | KiCad has a different document open | after opening the right one |
| `unsafe_file_fallback` | file edit refused because KiCad may own the board but cannot be shown to (board lost after being seen live; ambiguous document list) | no |
| `unsupported_capability` | KiCad version or build lacks the feature (`capability`, `required_version`) | no |
| `external_tool_failed` | kicad-cli, Freerouting, Java failed (`tool`, `exit_code`, `stderr_tail`) | maybe |
| `outcome_uncertain` | a write may or may not have landed (`board_state`, `retry_safe: false`) | no; inspect first |
| `readback_mismatch` | post-write verification failed | no; inspect first |
| `credentials_missing` | online service needs keys not configured | after configuring |
| `network_error` | online service unreachable or rate-limited | yes |
| `invalid_configuration` | a server config or design-preference file exists but is unusable (`path`, `reason`) | after fixing the file |
| `not_permitted` | tool hidden by `OKM_MODE`, or process launch under `OKM_TEST_SANDBOX` (`tool`, `mode`, `mode_class`); file open in KiCad and not writable over IPC (`reason: file_open_in_kicad`, `path`, hint to close it in KiCad; no override); network provider not enabled (`reason: provider_disabled`, `config_key`) | after closing the file in KiCad / enabling the provider |
| `toolset_not_loaded` | tool exists but its toolset is not loaded (`toolset`) | after `load_toolset` |
| `unknown_tool` | no such tool | no |
| `internal_error` | unexpected server fault | maybe |

`isError: true` means nothing was committed, except `outcome_uncertain`, which means the server cannot prove either way.

## Board access classes (PCB tools)

- `live_only`: KiCad must be running with this exact board open. No file fallback.
- `live_preferred`: live when KiCad holds the board; file edit only when it is provably safe (00-architecture §5.4); otherwise `not_permitted` (`file_open_in_kicad`) when KiCad is shown to hold it (lock file), or `unsafe_file_fallback` when that cannot be decided.
- `file_only`: edits the saved `.kicad_pcb`; refused while KiCad has the board open (`not_permitted`, `reason: file_open_in_kicad`).
- `project_file`: edits `.kicad_pro` / `.kicad_dru` only, never the board.
