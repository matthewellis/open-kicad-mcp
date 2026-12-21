# Plan: IPC support for every tool that can have it

The goal is that an assistant can work while the user keeps the design open in KiCad. Today the rule is: change an open document through KiCad's IPC API where the API covers the change, otherwise refuse (`not_permitted`, `file_open_in_kicad`) rather than write a file KiCad holds. This plan widens the first half of that rule as far as KiCad allows, release by release. It does not relax the second half.

Background and the first measurements are in [live-editing-evaluation.md](live-editing-evaluation.md). The handler table below comes from `scripts/probe_ipc_handlers.py`, which anyone can rerun against another KiCad release.

## Where things stand

Of the 416 tools, the ones that change a design fall into these groups:

| Group | Tools | With the document open today |
|---|---|---|
| Board items: tracks, vias, footprints, zones, graphics, text, dimensions, groups, placement (`live_preferred` / `live_only`) | 94 | Live, one undo step per call, read back. A few item kinds and settings are refused (Phase 1). |
| Board settings kept in the `.kicad_pcb` (`file_only`): stackup, board setup, imports, `add_net`, undo, upgrade | 8 | Refused, except the title block |
| Project files (`project_file`): net classes, design rules, predefined sizes, check settings, exclusions, tuning profiles, component classes | 18 | Refused while KiCad holds the project (the PCB editor locks the `.kicad_pro`) |
| Schematic writes | 79 | Refused while the schematic editor has the file open |
| Checks and exports (DRC, readiness, via audit, Gerbers, PDFs, BOM, jobsets, reports) | about 30 | Run on the saved file, with a warning that unsaved changes are not included |
| Libraries, configuration, parts sourcing, project creation, imports, archives, version control | about 70 | Not affected: they don't write documents an editor holds |

## What KiCad 10.0.6 answers (measured)

Every command in kicad-python 0.9.3 was sent to sandboxed PCB and schematic editors, each with its document open. Each request named the document and carried an empty payload. Commands that could open a dialog or that are known to be harmful were left out.

| Command family | PCB editor | Schematic editor |
|---|---|---|
| Items: get, create, update, delete; commits; selection; hit test; bounding box | Handled | Unhandled, or no answer (`CreateItems`, `UpdateItems`, `DeleteItems`, `BeginCommit` and `HitTest` time out) |
| `ParseAndCreateItemsFromString`, `SaveSelectionToString` | Handled | Unhandled |
| Save, save copy, revert, save to string | Handled | Unhandled |
| Title block get / set | Handled | Unhandled |
| Origin, enabled layers, visible and active layer, stackup **read**, nets, connectivity, pad shapes, refill zones, flip, DRC markers | Handled | n/a |
| `UpdateBoardStackup` (stackup **write**) | **Unhandled** | n/a |
| Net classes get | Handled (set: see below) | Unhandled |
| Text variables get / set, variants, library tables and searches | Unhandled | Unhandled |
| Embedded files | Unhandled on 10.0.6; handled from 10.0.7 (decision log) | Unhandled |
| `UpdateBoardFromSchematic`, `UpdateSchematicFromBoard`, cross-probing, `RefreshEditor` | Unhandled | Unhandled |
| `SetNetClasses` | Handled, but the next save hangs KiCad (4 of 4 runs) | n/a |

The decision log already records that newer 10.0.x releases answer more: embedded files from 10.0.7, footprints with a `units` block from 10.0.8, and variant commands on 10.0.9. So the first step is to rerun the probe on the latest 10.0.x.

## Phases

Each phase is shippable alone. Every new live route follows the existing pattern:
- a capability name, probed on first use, so a release that lacks the command gives `unsupported_capability` and not a crash;
- a version gate where the probe can't tell, for example a command that answers but misbehaves;
- a read back after the change;
- a KiCad-backed test on the sandbox board.

### Phase 0: measure the latest releases (small)

1. Install the latest 10.0.x (10.0.9 at the time of writing) beside 10.0.6, and run `scripts/probe_ipc_handlers.py` against both editors.
2. Rerun the `SetNetClasses` save probe on it.
3. Record the results in this file and in the version table (00-architecture §5). Everything in Phases 2 and 4 depends on them.

### Phase 1: fill the gaps in live board tools (KiCad 10, PCB editor)

These tools are already live but refuse some cases.

| Gap | Tools | Route to try |
|---|---|---|
| ~~Item kinds the item API cannot build~~ (blocked: see below): points, tables, hatched zone fills, footprints holding an element the API drops | board drawing tools (points), `set_board_table`, `add_zone` / `edit_zone` (hatched fill), `place_footprint`, `replace_footprint`, `update_footprints_from_library` | `ParseAndCreateItemsFromString` with the item's S-expression, inside a commit. First probe: does it join the commit (one undo step), keep UUIDs, and accept each kind? |
| Footprint text visibility, moving a footprint's own graphics between layers, footprint variants | `set_footprint_field_visibility`, `edit_placed_footprint_graphic`, `edit_footprint`, `swap_board_layers` with `footprint_items` | Rebuild the footprint from its S-expression (as above) when `UpdateItems` drops the field. |
| Refill some zones, not all | `refill_zones` with `zone_uuids` | Measured (P3): select the zones, then `RunAction("pcbnew.ZoneFiller.zoneFill")`; one undo step. |
| Tuning pattern rebuild | `set_tuning_pattern` | Measured (P3): select each generator, then `RunAction("pcbnew.Generator.regenerateSelected")`. Today's `regenerateAllTuning` is a no-op, so live `rebuild_all` changes nothing. Parameter updates stay refused. Board-editing actions stay out of `run_editor_action`. |
| Net table edits (`add_net`, `edit_board_net`) | 2 | KiCad 10 boards have no net table; a net exists when an item names it. `edit_board_net` rename can become `UpdateItems` on every item of the net, in one commit. `add_net` has no meaning on a KiCad 10 board. |

**Wave 1 result (P1):** `ParseAndCreateItemsFromString` answers but creates nothing on 10.0.6 and 9.0.6, so the first row is blocked until a release implements it (Phase 0: 10.0.7 adds tables and points to the item API, 10.0.8 footprint units).

Expected result: most of the remaining `unsupported_capability` refusals on open boards go away, with no change to the safety rules. Size: medium; the `ParseAndCreateItemsFromString` probe decides most of it.

### Phase 2: board and project settings (depends on Phase 0)

| Setting | Tools | Command | Status on 10.0.6 |
|---|---|---|---|
| Stackup rows | `set_stackup_layer`, `set_board_setup` (stackup), `add_layer` and `set_board_layers` adding copper to a board with a stackup | `UpdateBoardStackup` | Unhandled. Ship when a release handles it. |
| Net classes | `create_netclass`, `assign_net_to_class`, `set_net_color`, and the net class part of `set_tuning_profile` | `SetNetClasses` | Handled, but saving afterwards hangs KiCad. Ship only on a release where the save works, gated on that release. Pattern assignments have no field in the message, so `assign_net_to_class` by pattern stays file-only. |
| Text variables | `set_kicad_project_settings` (text variables) | `SetTextVariables` | Unhandled |
| Design variants (board side) | variant tools that touch the board | variant commands | Unhandled on 10.0.6, answered on 10.0.9 |
| Embedded files | `manage_embedded_files` | embedded file commands | Live from 10.0.7 already |
| Design rules, predefined sizes, check settings, exclusions, layer constraints, voltage clearances, custom rules (`.kicad_pro`, `.kicad_dru`) | 10 `project_file` tools | none in kicad-python 0.9.3 | No command. Stays refused, unless Phase 3 is adopted. |
| Other board setup sections (solder mask, zone hatch offsets, castellated pads) | `set_board_setup` | none | No command. Stays refused, unless Phase 3 is adopted. |

### Phase 3: save, edit the file, revert (needs an owner ruling)

For what no command covers (Phase 2's last two rows, `import_gerbers_to_board`, `upgrade_kicad_files`, `undo_last_edit` on an open board), the PCB editor could:
1. save the board (`SaveDocument`);
2. let the server edit the file;
3. reload it (`RevertDocument`).

All three commands are handled on 10.0.6. The risks and mitigations are in [live-editing-evaluation.md](live-editing-evaluation.md), option 2. It would be opt-in per call, never the default, and refused when the board's revision changed between the read and the save. This changes the safety rule, so it needs the owner's decision before any work starts.

### Phase 4: checks and exports that include unsaved changes (KiCad 10, PCB editor)

Today DRC, readiness, via audit, board reports, jobsets and every board export use the saved file and warn `unsaved_editor_changes_not_checked`. With the board open, the server can instead:
1. write a copy with `SaveCopyOfDocument` into its private temporary folder (the project file comes with it);
2. run `kicad-cli` on that copy.

The user's file and editor state don't change. Tools would report `source: "live_copy"`, and the warning goes away. This covers about 30 tools and needs no new KiCad command: `save_board_as` already uses `SaveCopyOfDocument`. Size: medium. Check that the copy carries the project's rules and that a copy of a large board is fast enough to make per call.

### Phase 5: schematic (KiCad 11)

On KiCad 10 the schematic editor answers only `GetOpenDocuments`, title block and project reads. The item commands are unhandled or never answer, so nothing changes for KiCad 10 beyond two small fixes:

- the refusal message should say to close the **schematic editor**, and that the PCB editor can stay open;
- schematic reads should warn when the editor has the file open, because unsaved changes aren't included.

kicad-python ships a schematic API marked "KiCad 11". When KiCad 11 nightlies answer it:
1. Probe the item commands, commits and `UpdateBoardFromSchematic` with the script.
2. Add a live route to the schematic edit layer (`kicad/schematic/edit.py`), modelled on the board's: snapshot, plan, one commit, read back. All 79 schematic write tools go through that layer, so most of them gain the route together.
3. Map `update_pcb_from_schematic` to `UpdateBoardFromSchematic`, which is the one call that needs both editors.
4. Gate everything on the probe, not on the version number (00-architecture §5).

Size: large, and it can't start until a nightly answers. Start with the probe, and track kicad-python releases.

### Not planned

- **Libraries:** symbol and footprint library files aren't held by the schematic or PCB editor. The library commands are read-only, and unhandled on 10.0.6.
- **Configuration, parts sourcing, calculators, external tools, project creation, imports, archives and version control:** none of them writes a document an editor holds, so IPC adds nothing.

## Running the work in parallel with subagents

The phases split into small, independent pieces of work. The main session acts as the integrator: it writes the briefs, starts the agents, merges their branches and runs the full test suite. Each agent works on its own branch in its own git worktree (`isolation: "worktree"`), so agents never share a checkout.

### Waves

**Status (2026-12-21):** Waves 1 and 2 are done and merged. The probes (P1 to P3), schematic messages (S1), live net rename (N1), live tuning rebuild and zone subset refill (T1), and live copies for checks (L1) and exports (L2) are in; C1 and C2 were cancelled by P1's finding. The decision log has an entry for each. Phase 0 is done (10.0.9 measured, decision log 2026-12-21). Wave 3 is done as far as 10.0.9 allows: K2 (`create_netclass` live from 10.0.9; assignments, net colours and tuning profiles have no API) and K4 (board variants live from 10.0.9 with `target: live_board`; the project's list stays file-only) are merged. K1 (stackup) and K3 (text variables) stay blocked: 10.0.9 has no handler for their commands. Found on the way: KiCad's save-a-copy also writes unsaved project settings into the user's `.kicad_pro`, so live copies now take the board as text (decision log). Wave 4's probe (P5) found that 10.0.9's schematic editor answers item commands but rejects every schematic type, and 10.0.6's crashes on them, so live schematic edits wait for KiCad 11 as Phase 5 says (decision log 2026-12-21).

Work runs in waves. Inside a wave every agent runs at the same time; a wave starts when the probes it depends on have reported.

**Wave 1: probes and small fixes (4 agents, all at once)**

| Agent | Work | Writes code? | Owns |
|---|---|---|---|
| P1 parse-create probe | Does `ParseAndCreateItemsFromString` join a commit (one undo step), keep UUIDs, and accept points, tables, hatched fills and footprints with every child kind? | No: a report and a probe script | `scripts/probe_*` |
| P2 live-copy probe | Does `SaveCopyOfDocument` carry the project's rules, leave the editor's file name and modified state alone, and how long does it take on a large board? | No | `scripts/probe_*` |
| P3 action probe | Which `RunAction` names rebuild tuning patterns without opening a dialog? | No | `scripts/probe_*` |
| S1 schematic messages | Refusal names the schematic editor; schematic reads warn when the editor has the file open (Phase 5, KiCad 10 part) | Yes | `kicad/schematic/edit.py` refusal path, schematic read warnings, their tests and spec rows |

Phase 0 (measuring 10.0.9) runs beside Wave 1, but it needs KiCad 10.0.9 installed. Installing software is the owner's call, so it waits for them.

**Wave 2: implementation (up to 5 agents, at once, each after its probe)**

| Agent | Starts after | Work | Owns |
|---|---|---|---|
| L1 live-copy core | P2 | Helper that copies the open board with `SaveCopyOfDocument` into a private folder; DRC, readiness and via audit use it (`source: "live_copy"`) | a new `kicad/live_copy.py`, `tools/verification/` |
| L2 live-copy exports | L1's helper is merged (a few hours) | Board exports, jobsets and board report use the helper | `tools/export_manufacturing/` |
| ~~C1 parse-create core~~ (cancelled: P1) | P1 | A `BoardEdit` route that creates an item from its S-expression inside the commit, with read back | `kicad/board/access.py`, `kicad/board/footprint_messages.py` |
| ~~C2 parse-create adoption~~ (cancelled: P1) | C1 merged | Points, tables, hatched fills, footprint text visibility, footprint graphics layers, footprint variants | `tools/pcb/board_drawing.py`, `board_table.py`, `footprint_edit.py`, `tools/routing/zones.py`, `kicad/board/layer_edits.py` |
| N1 net rename | none | `edit_board_net` renames through `UpdateItems` on every item of the net, in one commit | `tools/routing/net_edit.py` |
| T1 tuning rebuild | P3 | `set_tuning_pattern` rebuild through `regenerateSelected`, and `refill_zones` with `zone_uuids` through `zoneFill` | `tools/routing/tuning_pattern.py` |

L2 and C2 wait for L1 and C1, so the wave runs as two lanes: L1 then L2, and C1 then C2, with N1 and T1 beside them. At most 4 agents run at once.

**Wave 3: settings, as KiCad releases allow (1 agent each, only for rows Phase 0 marks possible)**

| Agent | Work | Owns |
|---|---|---|
| K1 stackup | `UpdateBoardStackup` for `set_stackup_layer` and stackup rows when layers are added | `tools/pcb/board_setup.py`, `board_layers.py`, `kicad/board/stackup.py` |
| K2 net classes | `SetNetClasses`, gated on the first release whose save works | `kicad/netclasses.py`, `tools/routing/netclass_tools.py` |
| K3 text variables | `SetTextVariables` | `tools/project/settings.py` |
| K4 variants | board-side variant commands | variant tools |

**Wave 4: schematic on KiCad 11 (when a nightly answers)**

First one probe agent, then one agent for the live route in the schematic edit layer, then up to 4 agents adopting it by tool family: symbols, wiring, sheets and other items. They come later, under their own brief.

### Rules for every brief

Each brief states:
- **The rules of this project**, copied in full: the clean-room rules (from the local instructions), the KiCad safety rules (only a sandboxed KiCad the agent launched; never the user's), SPDX headers, and never pushing or creating a remote.
- **The files the agent owns.** It may read anything allowed, but change only those files, their tests, and its own tools' spec entries. If it needs a change elsewhere, it reports it and does not make it.
- **Shared files.** It does not edit `docs/decision-log.md`, `docs/ipc-plan.md` or `kicad/capabilities.py`. It puts the decision-log entry and any new capability name in its final report; the integrator adds them when merging, so parallel branches don't conflict there.
- **Tests.** Targeted unit tests, plus the KiCad-backed tests for the files it touched (`-m kicad -k ...`). Not the full suite: several agents running every test on every core would slow each other down. The integrator runs the full suite.
- **Check-ins:** one line to the main session (`SendMessage` to `main`) at each milestone (probe done, first test green, ready to merge, blocked), not only at the end.
- **Done** means: lint and pyright clean, its tests green, a commit on its branch, and a report saying what changed, what was measured, the decision-log text and any open question.

### KiCad sandboxes running at once

Each agent's KiCad tests start their own sandboxed KiCad. Starts take turns under a lock in `/tmp`, so instances don't take each other's sockets. Every instance has its own config folder and socket. Each KiCad takes a few hundred MB, so the integrator keeps at most 4 agents running KiCad tests at the same time.

### Integration

After each agent reports, the integrator:
1. reads the report and the diff;
2. merges the branch into `main` locally (`--no-ff`), adding the decision-log entry and capability names;
3. runs lint, `make test` and the KiCad tests;
4. starts any agent that was waiting on that merge.

Merges go one at a time in this order: S1, N1, L1, then the rest as they finish. Nothing is pushed without the owner's confirmation.

### Cost

About 9 agents for Waves 1 and 2, each at most a few hours. Wave 3 adds one agent per row that Phase 0 opens up. Probe agents are cheap. C1 and L1 are the largest pieces, because they change shared code paths.
