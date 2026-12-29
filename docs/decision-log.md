# Decision log

Findings and choices made during implementation. `docs/DECISIONS.md` remains binding.

### 2026-12-16: MCP 2026-07-28 re-check (OQ-13)

Sources: the specification pages on modelcontextprotocol.io (index, changelog, basic, versioning, discover, both transports, authorization, tools, subscriptions, cancellation) and the installed `mcp` 2.3.0 package. The pages present the revision as current, but none of those read uses the word "final". The caching and schema pages have not been read yet.

**Confirmed**
- No `initialize` handshake. Servers must implement `server/discover`; the SDK registers it.
- Every request carries `io.modelcontextprotocol/protocolVersion` and `.../clientCapabilities` in `_meta`. HTTP also needs `MCP-Protocol-Version`, `Mcp-Method` and, for `tools/call`, `Mcp-Name`.
- HTTP errors: missing `_meta` 400/-32602, header mismatch 400/-32020, unsupported version 400/-32022, unknown method 404/-32601, bad Origin 403.
- No session id. GET and DELETE on the MCP endpoint return 405.
- `io.github.open-kicad-mcp/toolset_profile` is a valid, non-reserved `_meta` key. The text read neither permits nor forbids custom client keys on `tools/list` and `tools/call`.
- Authorization needs RFC 9728 protected-resource metadata and audience validation.

**Conflicts with our spec (items 2 to 4 are implemented as proposed)**
1. `tools/list` must not vary per connection or as a side effect of other requests; the stated exception is the authorization presented. The stdio process-state toolset set (meta.md M2) conflicts with this. Selection by a handle in each request's `_meta` has no such side effect, but is not expressly allowed either. Settled: see "Toolset visibility" below.
2. `notifications/tools/list_changed` goes only to clients that opened `subscriptions/listen` and asked for it, on stdio too. meta.md M6 and SC-META-003 assume it is unsolicited. Proposed: publish through the SDK's subscription bus.
3. An unknown tool is a protocol error (-32602). 00-architecture §7.1 makes it an `isError` result of kind `unknown_tool`. Proposed: follow MCP and put our kind in the error data.
4. `ping` is removed at this revision. SC-X-001's `ping` step applies only to older clients through the SDK's compatibility layer.

### 2026-12-16: package name
00-architecture §2 uses import package `okm`; the scaffold and DECISIONS.md use `open_kicad_mcp`. Keep `open_kicad_mcp` and map the spec's module layout onto it.

### 2026-12-16: toolset visibility (owner decision: follow MCP's recommendation)
- Sources: the tools and caching specification pages and "Client Best Practices" for 2026-07-28. The server lists everything; the host fetches it, defers the definitions and offers its own tool search.
- Every tool the mode allows is listed by default, with `ttlMs` 300000. `OKM_EAGER_TOOLSETS=0` gives the starter kit instead.
- Requests at revision 2026-07-28, on stdio and HTTP, are stateless: they see the default set unless `_meta` carries a profile handle.
- Only older stdio clients, which have a connection, change process state with `load_toolset`. They get one `list_changed` after the response.
- Handles keep the load order.

### 2026-12-16: server and protocol
- The server uses the SDK's low-level `Server`, because tool visibility depends on each request.
- SC-META scenarios that name the `import` toolset run against test-only toolsets until that toolset exists.
- The spec gives two ring-buffer sizes: 200 (architecture §12) and 100 (meta.md). We keep 100.
- User preferences live in `config.json` (config.md), not `preferences.json`.
- `kicad-python` is a core dependency, not an extra: the health tools need it.

### 2026-12-16: finding and running KiCad
- The environment beats the config file for the kicad-cli path, as for every other setting. A-META-04 says the reverse.
- Version and capability probes run kicad-cli with a private home, config and documents folder. With the user's own, KiCad 10 can hang while it scans add-on libraries.
- A kicad-cli that dies from a signal counts as a failure even if it left output.
- KiCad can answer OK and still reject items, so live edits must check each item's status and read back.
- Edit commands are probed against a board that is not open, so a probe cannot change anything.
- Sandbox mode refuses KiCad's default socket even when it is listed as allowed.
- The harness may import helpers from `open_kicad_mcp.kicad`.

### 2026-12-16: files
- KiCad 9 and later formats are writable. Older files are read-only.
- KiCad 9 and 10 library tables are both version 7, so the caller must say which KiCad it targets.
- A crash injected by `OKM_TEST_FAULT` is reported as `outcome_uncertain`, reason `transaction_interrupted`.
- Rolling back a transaction can leave empty folders that it created.
- Added `OKM_BACKUPS` and `OKM_BACKUP_MAX_*` settings: the spec describes backups but names no settings.

### 2026-12-16: project tools
- `create_project` also writes `.okm/.gitignore` (architecture §11.6). It is not listed in `files`.
- `create_project` accepts template boards in the KiCad 9 and 10 formats only.
- `open_project` returns `pending_transactions`, and reports a socket refused by the sandbox as `ipc_failure.kind: access_denied`. `get_kicad_status` fails with `not_permitted`, as SC-X-008 asks.
- `get_kicad_status` reports `write_route: refused` when KiCad does not answer in time, because the board might be open.

### 2026-12-16: M0 scenarios that wait for later tools
- SC-X-004, 005 and 006 name schematic and board edit tools (M2 onward). M0 covers the same rules in the file layer's tests, and the revision conflict through `set_project_config`.
- SC-X-007 runs against `create_project` instead of `add_hierarchical_sheet`.
- SC-X-008's `launch_kicad` step, SC-X-010 and SC-X-011 wait for their tools.

### 2026-12-16: harness
- The harness imports the KiCad adapter and `errors` from `open_kicad_mcp`, and the test fixture generator. Architecture §14 says it never imports our internals. Shared parsing and sandbox code outweighs that for now; tool code is still tested only through MCP.
- Where the spec is silent on two `create_project` defaults, KiCad 10.0.6's bundled templates and demos decide: `pad_to_mask_clearance` is 0 (as in 18 of the 19 boards that set it), and the project file's `meta.version` is 3 (as in 19 of 20).
- SC-PRJ-006 expects `kicad_major: 10` for the project file too. That file does not record a KiCad version, so we return null there.
- SC-META-001, 003 and 006 need tools from later milestones. They stay in the suite and fail until then; HX-META-002 covers load and unload with `config`.
- New projects keep `net_settings.meta.version` 4, as in KiCad 10's bundled projects. KiCad 10 writes 5 when it saves.

### 2026-12-16: milestones run without a pause (owner)
The owner approved working through M1 to M14 without stopping after each one, with regular progress updates. Slices whose dependencies are met may start before their milestone. Pushing still needs approval each time.

### 2026-12-16: geometry and raster libraries (OQ-29)
- `pyclipper` (MIT) for polygon booleans and offsets, as the spec proposes.
- `resvg-py` 0.5.0 (MIT) for SVG to PNG. Its bundled component list shows permissive licences only. It is the one rasteriser, behind `kicad/raster.py`.
- No LGPL dependency is needed, so that question is moot for now.

### 2026-12-16: calculators
- Two expected values in the spec contradicted its own formulas and are corrected, after an independent recomputation: SC-INV-CALC-008 (2) is 46.77 Ω, and the SC-INV-CALC-013 errors are -0.0878 % and -0.0999 %.
- **Standards tables come from secondary sources; nobody has checked them against the standards.** IPC-2221B spacing: complete, three reproductions agree. Galvanic series and board classes: incomplete, unverified values are null, and the tool warns `table_incomplete`. Each file lists its sources.
- `calc_track_current` has `standard: ipc2152`, a fit by Brooks and Adam (2015) for external tracks; it always warns.
- Colour-code tolerances follow IEC 60062:2016, not the spec's grey 0.05 %.
- Large resistor searches look only at the three decades around the target and report `search_narrowed`.
- Wire gauge defaults to -3 to 40, as the scenario says.
- Given but unused inputs give an `input_ignored` warning.

### 2026-12-16: library reading
- Rows disabled in a library table are left out of listings, search and resolution, as in KiCad. `list_library_table` still shows them.
- Libraries found through KiCad's own tables and stock folders may be read outside the allowed roots. Paths given as arguments are still checked.
- One-letter nicknames are not accepted in `Lib:Name`, because they look like Windows drive letters (A-LIB-03). `get_symbol_info` reaches them through `library`.
- `body_style` 0 means common to all styles.
- `search_symbols include_external` only reports `provider_disabled` until M12. SC-INV-LIB-022 waits for it.

### 2026-12-16: KiCad 10 footprint features
- The `fmt_*` capability rows were checked by loading each token in KiCad 9.0.6 and 10.0.6. KiCad 9 drops a press-fit property silently and does load inner-layer graphics; both are refused on 9, as the spec asks.
- Nothing imports KiCad's `pcbnew` Python module. It can hang unkillably outside KiCad, and the spec does not need it.

### 2026-12-16: kicad-cli runs, checks and schematic exports
- KiCad 10's kicad-cli rewrites `<input>.kicad_prl` beside the design on every command tried; KiCad 9 does not. CliRunner puts the file back, unless a lock file shows that KiCad is open there. Runs are serialised per file within one server process only.
- kicad-cli exports a partial design without a message when a sheet is missing, and only the given root of a project with several. `run_erc` then reports `incomplete`, and exports warn `incomplete_design`.
- `run_erc`: the counts are `error_count` and `warning_count`. KiCad 9 never reports excluded violations, so there they are `unverified`.
- `export_bom` refuses `sort_ascending: false`, and `include_excluded_from_bom` on KiCad 10, because kicad-cli gets them wrong.
- kicad-cli exports the base design for an unknown variant, so unregistered variant names are refused.
- KiCad 9 has no `sch upgrade`, so schematic validation has no kicad-cli confirmation there (`ran: false`).

### 2026-12-16: undo
- Every write through `safety.write_document` or `run_transaction` inside a project is recorded in `.okm/journal/edits/` (newest 200). One transaction is one undo step. Live KiCad edits and files outside a project are not recorded.
- Undo refuses when a file is not as our last edit left it. A crash between a write and its record leads to that refusal.
- `write_document` now always fails with `conflict` when the file changes during the write.

### 2026-12-16: live board edits
- KiCad's API silently drops some properties (via free flag and teardrops, track mask openings, zone lock and smoothing). A live edit that would lose an existing value is refused.
- The reply to a live delete has no status per item, so the read-back is the proof.

### 2026-12-16: Gerber tools
- Archives are checked and read in memory; nothing is unpacked to disk.
- Clear (negative) objects are cut out with polygon booleans, so PNG, SVG and PDF share one drawing path. With a tolerance above 0, XOR areas read slightly low because corners are rounded.
- Drill diameters within 0.0015 mm count as equal, because KiCad's 4-decimal inch sizes would otherwise show as changes.
- Positions use the files' own axes (Y up): a board point (x, y) is (x, -y). `alignment` is how far set B lies from set A.
- `counts` are taken after step-and-repeats and blocks are expanded, and are null for drill files. `identical` is false when a file could only be partly read. With `ignore_attributes: false`, an attribute change makes the layer `different`.
- Added output fields: `polarity` on query hits, `objects` per component, and exact totals beside capped lists.
- Accepted colours: #rgb, #rrggbb, rgb() and 23 basic names. A PDF cannot have a transparent background.
- Not covered: IPNEG images are reported but measured as drawn; very dense layers can take tens of seconds.
- resvg as bundled in `resvg-py` is Apache-2.0 OR MIT, not MPL-2.0; the architecture table is corrected.

### 2026-12-16: config file in the working directory (changes spec 9.1)
- The spec let `./open-kicad-mcp.toml` set everything and hide the user's own config. A downloaded project could then choose the program run as `kicad-cli`, widen the allowed folders, switch on network access, or undo a read-only mode.
- That file now only adds to the user's config, and only harmless keys (listed in 02-behaviours 9.1). Anything else needs the user's own config folder, `--config`, `OKM_CONFIG`, an environment variable or a flag.
- `jobset_commands` follows the same rule. Its default is empty, which refuses every command job.

### 2026-12-16: credentials
- Argument names that look like credentials are refused whatever their case and separators, and at any depth. Every error result has configured credential values replaced with `***`.

### 2026-12-16: board tools
- A file-only tool on a board that is open in KiCad gives `not_permitted` / `file_open_in_kicad`, not the `conflict` of SC-PCB-024. If KiCad rejects the check for open boards the answer is `kicad_unavailable`, never a fall back to the file.
- Live reads parse KiCad's snapshot. Only the format and generator versions come from the saved file, and `sources` says so.
- Live writes: items KiCad rejects give `plan_blocked` / `kicad_refused_item`. What its API would drop gives `api_unrepresentable_item` (hatched fills, multi-layer items, rounded rectangles, arcs in polygons, text-box border and margins). Dimensions cannot be edited live.
- Locks protect geometry and deletion only. Text-box rotation is refused; knockout needs a KiCad 10 board. Outline parameters that do not fit the shape are refused.
- `add_layer` adds one copper and one dielectric row per new copper layer (0.1 mm prepreg, FR4, 4.5/0.02) and updates the board thickness, with a warning. `get_board_info` prefers the general thickness; `get_board_stackup` sums the rows.
- SVG import ignores `<style>` sheets with a warning, and counts but does not draw `use`, images, text and open strokes.
- `render_board`: 2D keeps the board's aspect ratio, 3D fills the box. Inline images are capped at 1 MB. Highlighted nets are #FF00FF over a dimmed board. kicad-cli ignores an unknown preset silently, so we warn. Output has an added `render_options`.
- Not settled: whether KiCad's undo covers origin changes. The tool reports 0 undo steps.

### 2026-12-16: KiCad command-line DRC
- kicad-cli 9 and 10 skip a `.kicad_dru` they cannot parse, with exit code 0 and no message. `run_drc` must detect this and report the result as incomplete.
- A creepage rule on a board without an outline hangs kicad-cli 10 in a process that cannot be killed. Every DRC path refuses that case before launching KiCad.

### 2026-12-16: placing symbols
- The stored angle of a field stays the library's. KiCad turns the text with the symbol, so adding the rotation, as A-SCH-15 says, would turn it twice (seen in a 10.0.6 render).
- `exclude_from_sim`, `in_bom`, `on_board` and `in_pos_files` are copied from the library symbol instead of the spec's fixed defaults, so a logo stays out of the BOM.
- Instance entries under another project's name count when the symbol has none under the current project.

### 2026-12-16: symbol and library table authoring
- KiCad 10.0.6 has no escapes in library tables: `\"` makes it skip the whole table, and `\\` is read as two backslashes. Double quotes in uri, description and options are refused (`unsupported_character`). On KiCad 10 a file whose name holds a backslash is not found; `/` works everywhere.
- `project` is optional wherever a nickname is accepted; `create_symbol` takes a path only. One-letter nicknames are accepted, but text with a slash or backslash is never a lib id.
- `set_symbol_pin_type` and `repair_flat_symbols` also accept files from before KiCad 9. The other symbol tools refuse them.
- `remove_library_table_entry` removes every row of a duplicated nickname; register and set refuse duplicates. `replace_existing` also corrects the row type, in KiCad's spelling ("EAGLE" for symbols).
- `create_symbol`: positions for all pins of a unit or none. Automatic layout stacks pins with the same number and keeps ends on the 1.27 mm grid. Gates get a separate power unit. Power symbols default to `#PWR`. New extra properties are hidden.
- `copy_symbol` keeps parents already in the target (`parent_kept`); copying from 10 to 9 is refused.
- A bulk `set_symbol_property` returns `symbol` and `action` as null, plus `results[]`.
- These tools make backups, following the owner's ruling, not the spec's "no backups".

### 2026-12-16: footprint authoring
- A new footprint uses the KiCad 9 format if its library holds only files from before KiCad 10. Press-fit pads and inner-layer graphics are refused in 9 files: KiCad 9 silently drops the first and silently loads the second.
- KiCad 9 refuses a table that has its own id, so it is left out there. A dimension and its text share one id, as in KiCad.
- Arguments that an action would ignore are refused. Lengths are limited to 2000 mm either way and names to 200 bytes. An explicit courtyard reports `clearance: null, rule: explicit`.
- Pads: pads that share a number still share it after renumbering, and net-tie and jumper groups follow. `push_properties` keeps number, position, rotation, id and die length. BGA letters skip I, O, Q, S, X and Z. Padstacks need a hole.
- Graphics: a plain replace or delete touches only shapes; everything else must be named in `uuids`. Cleanup skips grouped items and reports what it did.
- Models outside the allowed roots give a warning. Images: PNG and JPEG only, at most 64 MiB and 16 MP, checked before decoding.

### 2026-12-17: offline parts sourcing
- `set_part_selection` on a sheet open in KiCad returns `not_permitted` / `file_open_in_kicad` (owner ruling), not the `conflict` of SC-PRT-023.
- A catalogue counts as stale after 14 days (parts-sourcing.md); 02-behaviours said 30.
- `value` checks capacitance, inductance and resistance only; `100n` takes its unit from a C_, L_ or R_ footprint. Ratings that disagree within one description are `unknown`.
- The evidence file is written after the schematic and is not undone with it. If that write fails the error is `outcome_uncertain`.
- The catalogue is replaced in one atomic step. The optional full-text index is left out.
- `jlcpcb_api` and `lcsc_api` come with M14 and say so when their provider is on.
- **To check before release:** the community feed's default URL and file names were written from general knowledge, because the spec does not give them. The download has only been tested against a local server.

### 2026-12-17: schematics and stuck processes
- A pin of type `no_connect` is on no net, whatever touches it. A label there still names the wires that meet there.
- A new sheet may not hold a net with contradicting names, except where the sheet it was copied from has them too. Those are named in a warning.
- A killed process gets 5 seconds to end. After that it is given up and the error names its pid, because a crashed kicad-cli can be unkillable until a restart.

### 2026-12-17: first harness triage
- Bold board text now gets a stroke of 20 % of its size, as in KiCad. The spec's 15 % for all text made bold text look the same as normal text.
- Limits: PDF and SVG exports are compared by presence only, live edits by reply values.

### 2026-12-17: schematic analysis
- Netlists are read from kicadxml. A sheet outside the allowed roots is refused.
- A global label outranks a power symbol in naming a net, as in KiCad; the spec said the reverse. A sheet pin names a net only when nothing else does. `lib_name` is honoured before `lib_id`.
- Labels on the middle of a wire follow KiCad 10. Where KiCad 9 differs or depends on file order, the result warns `unclear_contact`.
- KiCad 10 jumpered pins are joined within a unit. Repeated pin numbers are all kept. Other pins of the same symbol do not count as a connection.
- Bus labels are not nets. `list_schematic_nets` with `include_pins` lists same-named separate nets separately and adds the full name as `net`.
- A sheet used several times shows its first use's references, with a warning. Several top-level sheets give `incomplete_design`.
- `fix_connectivity` refuses (`connection_lost`) a move that would pull the wire off something on its middle, skips pins marked open, and moves only one of two ends that miss each other.
- Known gaps: buses are not followed between sheets (`buses_not_traced`); nets with conflicting names across sheets may be named differently by KiCad (`conflicting_names`).

### 2026-12-17: KiCad behaviour to remember
- Without `--all-track-errors`, kicad-cli drops some track violations at random from run to run.
- Live KiCad 10 gives a new or moved via the net of a filled foreign zone it lands in. Those zones are unfilled and refilled around the edit.

### 2026-12-17: project and KiCad settings tools
- Git questions never run a program that the repository itself names (filters, fsmonitor, submodules, fetches). Filters from the user's own git configuration, such as git-lfs, still run.
- `set_kicad_settings` refuses while a KiCad of the same major version runs; one of unknown version counts as the same.
- Undo depth is limited by backup pruning, and there is no undo when backups are off. `save_board` makes no backup, because KiCad writes the file.
- `rename_project` also rewrites `top_level_sheets`; sheets outside the project are left alone, with a warning. Templates leave out `.kicad_prl`. Unarchiving skips `.git`, `.okm` and `.history`.
- `expand_text` follows KiCad 10: no `&&`, `||` or `!`, and system names win over project variables. Environment and path variables are not expanded, so their values cannot leak.
- `pin_swap` is a KiCad preference, so `set_kicad_project_settings` refuses it. `bus_aliases` and `annotation` need a KiCad 10 project.
- Legacy `.sch` files are refused, because kicad-cli cannot convert them. Each sheet is upgraded separately, because `sch upgrade` rewrites only the file it is given.
- Gaps: hotkey conflicts are found only among the user's own hotkeys; settings were not checked through a start and quit of the KiCad GUI; `KICAD_STOCK_DATA_HOME` is not supported yet.

### 2026-12-17: mounting holes
- Generated text sits 1 mm beyond the pad edge, not the drill edge of A-PCB-11, so a wide pad's mask does not clip it.
- With `geometry: auto`, a failure to use the stock footprint falls back to a generated one, and `geometry_note` says why. `geometry: library` with `plated` or another pad size gives `no_stock_footprint`; a named `footprint` with `geometry: generated` gives `conflicting_arguments`.
- A live edit that KiCad's API cannot represent is always `plan_blocked` / `api_unrepresentable_item`, also where SC-PCB-066 names `api_unrepresentable_footprint`.

### 2026-12-17: schematic editing
- The stored field angle stays the library's, and KiCad turns it with the symbol. Attribute flags are copied from the library symbol. Definitions are compared without regard to order, at 4 decimals.
- Instance entries under another project name count only if the current project has none. Repairs use the current name.
- Of pins that share a number, only zero-length twins of a longer pin are dropped.
- `annotate_schematic` keeps existing numbers free from reuse, unless the project allows reuse (`reuse_designators`); numbers of parts that were deleted earlier are unknown to it. Power references are not reported as duplicates.
- A region move carries a wire rigidly only if it is wholly inside and on no stationary pin. Buses, bus entries, sheets and other graphics stay. Single moves drag attached stubs.
- Dragged wiring that touches something new is `unintended_contact`, and a connection that cannot follow is `connection_lost`; both are `plan_blocked`. Turning a wired two-pin part by 180 degrees gives `net_merge` unless `allow_net_merge` is set, because its pins swap nets.
- Texts without `justify` are reported as `center`, which is how KiCad 9 and 10 draw them; the spec said `left bottom`.
- Setting the field Reference with `set_schematic_component_property` is a real rename. `edit` refuses `fields: {Reference}` in favour of `new_reference`.
- The plan revision of `update_symbols_from_library` covers the planned sheets, so a library change makes it stale too.
- Not checked: a sheet that is really open in KiCad (only a fake server and a lock file), and nothing in the schematic editor's window.

### 2026-12-17: footprint tools
- In a live commit, KiCad's own commands run before updates. On 10.0.6 a flip sent after an update was lost.
- KiCad 9.0.6's API drops custom fields, the schematic link, slotted holes and `allow_soldermask_bridges`; 10.0.6's drops units, variants, the component class, groups and dimensions inside footprints, pad teardrops, hatched fills and the pad fabrication property. Such live edits are `plan_blocked`; the file route works once the board is closed. A lost default line style or text box margin only gives the warning `api_rewrite_lossy`.
- Inner layers mirror as In(k) to In(N+1-k), checked on a 6-layer board; the spec said N-1-k.
- Keep-upright text turns over for angles from 180 up to 360.
- `place_footprint` on B.Cu negates the rotation; in `set_footprint_placements` the rotation is the final one.
- Variants of a footprint are changed in files only. Thermal gap and spoke width for a whole footprint are refused, because KiCad 9 and 10 drop them.
- Output names `changed_footprints` and `source_footprint` replace `changed[]` and `source`, which clash with P14.
- Datasheet and Description can be emptied, not removed. Arrays stop at 2000. Footprints with text boxes turn only in steps of 90 degrees, because 10.0.6 hung on one at 45.
- Not checked: position files for variants.

### 2026-12-17: embedded files and live reads
- KiCad's checksum for embedded files is MurmurHash3 with a seed and padding of its own. Both were worked out from files that KiCad wrote. New dependencies: `zstandard` (BSD-3-Clause) and `mmh3` (MIT).
- `sch upgrade` of kicad-cli 10.0.6 drops a schematic's embedded files; `upgrade_kicad_files` puts them back. `pcb upgrade` of 10.0.6 hangs on a board with a wrong checksum.
- A read that KiCad turns away as busy is asked again for five seconds. Changes are never sent twice.

### 2026-12-17: schematic wiring
- A second name on a net that has one is a `net_merge`, also for hierarchical labels and for two new names on one net. `replace` keeps global and hierarchical labels of other nets, so such pins are refused; `pin_on_two_nets` is never emitted.
- Bus entries that meet on a bus stay apart, as in KiCad. If a wire ends at such a place, KiCad 9 joins it to one of them and KiCad 10 does not; we follow 10 and list the place in `unclear_points`.
- `batch_add_no_connects` reports an empty point as `not_found` (SC-X-010), and `add_no_connect` as `not_a_pin` (SC-SCH-065). Connecting a pin that has a no-connect flag warns `no_connect_on_pin`.
- "/" in names is stored as `{slash}`. `power_scope: local` needs a `lib_id`, because KiCad's libraries have no local power symbols. Turning a label into a directive moves its text into Net Class, and back.
- `delete_schematic_wire` also deletes buses. In `batch_add_and_connect`, `connected[].index` is the item index, and units with the same reference share their pins.
- Not checked: directive labels on a rule area.

### 2026-12-17: harness files are merged by whole scenario
- Git twice ran two scenarios together without a conflict. Merges into the integration branch now rebuild the harness files from whole `[[scenario]]` and `[[tool]]` blocks.

### 2026-12-17: schematic layout
- Tidying tools refuse any change of what is connected, as `connectivity_changed`, also for bus contacts and no-connect flags.
- Off-grid: the default `max_auto_offset` shrinks to 0.4 of the grid on fine grids. Offenders are listed as they were before the fix. Sheet boxes report both corners, and their texts move along.
- Autoplace: hidden or empty fields stay put unless `keep_visibility` is false. Field lines are whole grid steps apart (2.54 mm for normal text); the spec said one line height. Wires, labels and texts are avoided too. On crowded sheets a text can still end up over a wire.
- Rendering: kicad-cli ignores an unknown theme silently, so the result warns `theme_not_checked`. A white background keeps the theme's sheet colour. Designs with sheets outside the allowed roots are refused. Without `inline` or `output` the file goes to a new temporary folder.
- Label boxes follow the stored justification, so a local label without `bottom` counts as lying over its wire. The value `~` counts as empty.
- Writers use the stored references; readers use those of the sheet's first use. Dry runs return `changed: false` and the current revision.
- Not checked: the library mismatch that KiCad may report after `hide_pin_names`, and the `rendered_standalone` fallback.

### 2026-12-17: design guidelines
- `remove_design_guideline` takes an id or the whole text. A missing guideline is `not_found`, not a silent success, so a typing mistake shows.

### 2026-12-17: embedded files tool
- `embed_referenced` is refused on a board that is open in KiCad, because there is no tested way to rewrite the references there. Adding and removing in an open board needs KiCad 10.0.7, has only run against a fake server, and gives `undo.steps: 0`.
- Fonts are embedded without changing the text, because KiCad finds them by name; `embedded_fonts` is set, or KiCad drops the font on save. Fonts whose licence bits forbid embedding are reported as unresolved, as are models outside the allowed roots and KiCad's stock folder.
- Models go into the board's own section, not into each footprint. Extract never overwrites. Damaged entries are listed with a null size, so that they can be removed.
- `upgrade_kicad_files` refuses a file with a wrong embedded checksum, because `pcb upgrade` of 10.0.6 hangs on it for good.
- `KICAD_STOCK_DATA_HOME` is ignored on macOS, as kicad-cli 9.0.6 and 10.0.6 do. Linux and Windows follow KiCad's documentation only.

### 2026-12-17: export and jobset tools
- A jobset command runs only if the user's own config allows its program. It is passed on as that program with literal arguments and a reduced environment; shell syntax and variables are refused. Commands run only on macOS and Linux, because the quoting means nothing to cmd.exe.
- No export or jobset writes into a `.git` folder, since git runs programs that its configuration and hooks name.
- `run_jobset` runs a private copy of the jobset into a staging folder. A destination is written only if all its jobs succeed: some good gives `outcome: partial`, none good or `stop_on_error` gives an error and writes nothing.
- Refused in jobsets: unknown job types (KiCad 9 hangs on them), GenCAD jobs on KiCad 9, paths that leave the destination, unresolved variables, DRC jobs that save the board, and replacing a design file that differs.
- `tool_timeout_s` is the limit for any call while the user has not set it; a tool with a timeout argument of its own, such as `run_jobset`, may then run for longer.
- Drill files follow the Gerber origin when `use_drill_file_origin` is set. Jobset drill jobs are written in mm and absolute, not KiCad's inch default.
- KiCad 9 and 10 `jobset run` has no `--define-var` and no run log, so `define_vars` changes paths only, and job statuses are read from kicad-cli's output.
- Unfilled zones export without copper, with a warning. KiCad 10.0.6 ignores a variant's DNP for the fab-layer DNP options (SC-INV-EXP-016 differs).
- Not checked: Windows, a live unsaved move (SC-EXP-038 uses a lock file), and STEP beyond its header and end.

### 2026-12-17: slow live tests
- Live KiCad 10 tests sometimes found KiCad silent for more than 30 s while the Mac ran at a load of 70 to 80. It is not start-up (4 s even then) and not App Nap's timers (an idle KiCad answered at once after 6 minutes). macOS gives an inactive KiCad window priority 4, also the user's own, and a likely cause is that this starves it under such load; that is not proven. Tests now wait up to 180 s for the first answer. The server's own limits stay: a silent KiCad gives `kicad_unavailable`, never a fall back to the file.

### 2026-12-17: apply_template with connections
- `connect=true` wires a template's nets the way wiring's automatic kind does: labels on the pins, no stubs. A net conflict refuses the whole apply, and `allow_net_merge` is not offered here. The warnings of `connect_all` pass through, and no PWR_FLAG is added on the user's behalf. `next_steps` changes when the template was connected.

### 2026-12-17: verification tools
- run_drc reports `incomplete` when it cannot be sure: a rules file that KiCad skipped, an unreadable project, unfilled zones, possibly unsaved editor work, exclusions it could not confirm, or switched-off checks. It always passes `--all-track-errors`.
- cli.run_drc refuses, by default, a board with a creepage rule but no closed outline, because that hangs kicad-cli 10. Only drc's own private boards turn the guard off.
- A board that KiCad has open but never saved never matches its file, so `unsaved_editor_changes_not_checked` is a cautious false alarm there, and says so.
- Clearance precedence as KiCad applies it, probed on 9 and 10 (differs from A-INV-VER-01): pad or footprint overrides beat custom rules; otherwise the last matching custom rule wins, even below the board minimum; otherwise the largest of net classes, zone clearance and board minimum. check_clearance answers `meets_requirement: null` when custom rules exist that it did not weigh.
- check_pcb_readiness cannot answer READY or NOT READY until update_pcb_from_schematic has a planner: `schematic_board_sync` blocks with `sync_planner_unavailable`.
- validate_pcb_file probes loading with `pcb export svg`, never `pcb upgrade`. set_custom_rules is a dry run by default and keeps comments. manage_exclusions confirms positions on a private copy.
- Git reads for via audits go through `Git.read`, with the same safe environment as `Git.run`.

### 2026-12-17: routing tools
- On a live KiCad 10, a new or moved via inside another net's zone fill silently takes that net (9 does not). The live commit unfills only the affected zones and refills afterwards; a failed refill is the warning `refill_failed`. On files, copper over a stale foreign fill warns `zone_fill_outdated`.
- Live edits that would lose a property the API drops (via free flag and teardrops, track mask opening, zone lock and smoothing, hatch smoothing, and more on 9) are refused with `unsupported_capability`. Subset refill is `unsupported_capability`: `RefillZones` with a list is unimplemented on both versions.
- Near the round ends of arcs KiCad's DRC reports up to about 0.14 mm more clearance than there is; our own geometry check refuses those shorts, so it can be stricter than DRC.
- Teardrop `curve_points` is stored as `curved_edges`. Hatch `min_hole_area` is KiCad's ratio. NPTH and netless pads count as other-net copper (`pad_without_net`). Copper graphics are obstacles, copper text is not.
- Refilling a closed board needs kicad-cli 10 on a 10 board, on a private copy, copying back only the fills; otherwise `cli_zone_fill_save`.
- Stitching: foreign holes need `min_hole_clearance` beyond the via copper; more than 100k candidates is `pitch_too_small`; DRC verdicts are cached for 16 plans. Plan and apply need `expected_plan_revision`, and copies get deterministic UUIDs.
- Not done: a live add_rule_area readback mismatch reports `readback_mismatch` but does not delete the new zone, as A-RTE-08 asks.

### 2026-12-17: library authoring extras
- Symbol graphic ids are computed from content (KiCad refuses uuids there), so an id changes when its graphic does. With one body style, 0 and 1 mean the same; new pins default to unit 1, style 1. An ambiguous pin number gives `ambiguous_pin`; pin output caps at 500 with `pins_truncated`.
- Unit names and two body-style names are refused on KiCad 9 files, as the spec and SC-INV-LIB-009 say, even though 9.0.6 reads unit names. We keep the spec's rule: KiCad 9's own editor does not write them, so a 9 file with them is not one KiCad 9 would make.
- Derived symbols take only keywords, description and footprint filters, and derive one level deep, copying every parent property except ki_locked.
- initialize_library_tables never overwrites an existing table, refuses while any KiCad of that (or an unknown) version runs, always backs up to the per-user backup folder, rewrites only KiCad's own `${KICAD<n>_*}` variables and refuses versions below 9. Tests use private config folders only.
- manage_library_footprint: Value follows a rename when it equalled the old name; case-only renames and pre-6 `module` files are refused; moving the anchor shifts 3D models too.
- export_footprints_to_library drops position, rotation, nets and dnp; footprints that cannot be mirrored exactly are listed in `skipped`.
- compare_with_library: a missing library is a success with one `library_missing` difference; angles compare modulo 360; field text and positions of Reference/Value/Datasheet/Description are not compared.

### 2026-12-17: lxml for XSLT netlist generators
- lxml (BSD-3-Clause) is an optional extra, `xslt`, not a core dependency: the spec names it for in-process XSLT, but DECISIONS.md does not list it among the approved dependencies. Without it the xslt kind gives `unsupported_capability`.
- lxml 6.2.1's wheels bundle libxml2 and libxslt (MIT) and iconv (LGPL-2.1). That fits the binding LGPL rule (DECISIONS.md, "LGPL dependencies: allowed, unmodified only"): the wheel is installed separately and unmodified, and we vendor nothing from it.
- XSLT runs with no network, no entity resolution or DTD loading, no file writes, and `document()` limited to the project folder.
- The netlist generator allowlist (`netlist_generators`) comes only from the user's own or an explicit config, never the working-directory file, like `jobset_commands`.

### 2026-12-17: the sandbox setting guards the live connection by itself
- A board agent's scratch script, run outside pytest with `Settings(test_sandbox=True)` but without `OKM_TEST_SANDBOX=1`, adopted the user's own KiCad socket. The write tools only asked which boards were open; the answer named another board, so they fell back to the file route and wrote only to the scratch copy. Nothing of the user's was changed.
- Cause: the IPC guard looked only at the environment variable. Now `test_sandbox` in the settings turns the same guard on when the server resolves its endpoint: KiCad's default socket is never adopted, and any socket not created by the sandbox is refused. Test: tests/test_sandbox_setting.py.

### 2026-12-17: online parts providers
- Every provider stays off by default. The endpoint settings (`OKM_JLCPCB_API_URL`, `OKM_LCSC_API_URL`, `OKM_PARTS_REGISTRY_URL`, `OKM_PARTS_REGISTRY_ASSET_HOSTS`, `OKM_DIGIKEY_API_URL`, `OKM_DIGIKEY_LOCALE_*`) come only from the environment or the user's own config, never from a project folder. They must be https, except on loopback for test stubs.
- A request carrying any header beyond User-Agent, Range, If-Range, Accept, Connection and Host does not follow a redirect to another scheme, host or port (`redirect_refused`). A redirect from https to plain http is always refused.
- Provider tests run only against loopback stubs; nothing reaches a real service. The JLCPCB, LCSC and Digi-Key paths, auth formats and reply fields were built from public documentation and are not yet confirmed against the live services.
- Follow-ups done: the LCSC client reads with a 15 s limit; enrich_datasheets looks parts up before taking the design lock and refuses with `revision_mismatch` if a sheet changed meanwhile; download_registry_part is always marked destructive, because `overwrite` can replace a file.

### 2026-12-17: launch_kicad and the editor tools
- Every kicad-cli run first checks the embedded files of the documents it is given (boards, schematics, footprints, symbol libraries, `.pretty` folders and a jobset's project files). A wrong checksum is `checksum_mismatch`, damaged data `corrupt_data`, because KiCad 10.0.6 can hang on them. Files without embedded files cost one byte search.
- KiCad 9.0.6 stays busy after a pad, zone, footprint shape or grouped shape is selected through the API, so set_editor_selection refuses those on 9 (`unsupported_capability`, required version 10).
- KiCad reports a selected field by its number in the footprint, not its KIID, so field selection is refused, and a read leaves fields out with `fields_not_reported`.
- Neither 9.0.6 nor 10.0.6 lists schematic documents over IPC: that is `unsupported_capability` with required version 11. A schematic document is matched by its sheet instance.
- launch_kicad refuses with `not_permitted` in sandbox mode, gives `not_found` (`what: kicad_executable`) without KiCad, adopts only its own process's socket or a default socket that did not exist before the launch, and takes `app` and `documents` inputs (F-PRJ-CORE-006).
- Not verified live: every schematic-editor path and cross-probing (fakes only); launch_kicad has never started a real KiCad in tests.
- A second agent (placement) reported the same kind of contact before the rule went out: a scratch script with `private_env` but without `OKM_TEST_SANDBOX` let the server ask the user's KiCad which boards were open. Every call was a read or a dry run on a temporary copy; nothing in KiCad changed. Same cause, same fix (ca4142f).

### 2026-12-17: placement tools
- Courtyards are compared per side as KiCad does, and, like KiCad, overlaps under 0.01 mm are not reported (KiCad shrinks courtyards by 5 µm). Keep-outs follow the same rule. Our overlaps, keep-out gaps and ratsnest agree with kicad-cli DRC on 9 and 10 in every case tested.
- The ratsnest matches KiCad's unconnected items: same-net copper joins wherever it touches, a lone via or track needs its own line, and lines may start at track or via ends (new `item` field; `reference`/`pad` null there). Zones are not considered.
- Pads off the board are a hard failure even though DRC says nothing about parts wholly off the board.
- Planners treat keep-outs and opposite-side through pads as obstacles, score with DRC off, snap to the grid, count locked groups as locked, and fall back to a spiral search. `introduces_hard_fail` covers only new failures.
- Extra output fields: `kicad_reports`, `copper_gap`, `boundary_note`, `min_clearance`; fanout adds `hits_other_net_copper` and `in_keepout`.

### 2026-12-17: version control, the schematic viewer and resources
- Git never runs a program that a project's repository names. Hooks are off. The repository's filters, fsmonitor, sshCommand, askPass, gitProxy, gpg programs, signing switches, external diff and textconv, merge drivers and credential helpers are replaced through `GIT_CONFIG_*` by the user's own value or a harmless one. Push and pull pass `--receive-pack`/`--upload-pack` explicitly, because git takes the first value it finds for those. A hostile-repository test runs every action and writes no marker; it caught a real case (push ran the repository's receive-pack) before the fix.
- Remote actions stay behind `OKM_ENABLE_GIT_REMOTE`. Clone takes https or ssh only, never with a password in the URL.
- Open item: push and pull also take local paths, and the repository's own config names the remote, so a project could aim them at any repository on disk. Being fixed so that a local remote must lie inside the allowed roots.
- Commit stages the project folder except `.okm/`, `.history/`, lock and temporary files, and commits only those paths. `author` sets both author and committer. Restore needs `confirm` and `expected_plan_revision`, and is one undo step. A pull with conflicts is aborted and reported as `merge_conflict`.
- Local history is read from `<project>/.history` without writing to it. Its layout was simulated, not confirmed against a KiCad 10 that wrote one.
- diff_design_files reports a moved object with an unchanged UUID as one `changed`, folds fields present on only one side across format versions into `format_upgrade`, ignores zone fills and compares nets by name.
- open_schematic_viewer runs the configured viewer (`OKM_SCHEMATIC_VIEWER`, user config or env only) as an argument vector. In the sandbox, system mode is `not_permitted`.
- Resources: only templates are listed; a read runs the matching tool's handler with the same checks as a call, whichever toolsets are loaded.

### 2026-12-17: review tools
- run_design_review takes schematic-board sync from DRC's schematic parity, as its spec says, so it does not wait for the update_pcb_from_schematic planner and can answer READY. KiCad 9 and 10 both give READY on a clean divider design with a board. A check that did not run (ERC or DRC off, a DRC category KiCad did not report, a check that raised) gives INCOMPLETE, and switching off clearance, shorting_items, tracks_crossing, pin_not_connected or pin_to_pin gives `checks_disabled`, the same list as readiness.
- Audits: a capacitor counts only if it is fitted and on the board. A power pin alone on its net, and an IC with no `power_in` pin, go to `not_checked`. A pull-up may go to a net with a `power_out` pin. Resistor packs pair pins by name. Output-type reset pins are skipped; an unmarked RESET/RST with only a pull-down is taken as active-high. "0.1" or "4M7" alone is not read as a capacitance. Findings carry `location {x, y}` in mm.
- A part is DNP only when every unit is; DNP, in_bom and on_board on a sheet box apply to the parts inside it. `coverage.sheet_instances` counts the root (4 on F-sch-hier, against the spec's 3, whose own page numbers imply 4).
- Design requirements: no record gives `validation.valid: false`; a malformed record blocks the gate with `record_invalid`; a current waiver keeps the verdict `waived` with a warning; rail voltages compare without sign, with mA/A and V/mV converted; a failed netlist export is `external_tool_failed`.
- kicad/fab_houses.py holds the A-EXP-09 fab table and fab choice for review and manufacturing alike.

### 2026-12-17: M11 board tools
- delete_board_items, batch_edit_board_items, set_board_layers and swap_board_layers plan first and apply only with `expected_plan_revision`. Locked items are refused, and one refused item leaves the board unchanged.
- Copper area is summed item by item, so overlaps count twice, because KiCad 10's own statistics do that (tracks, pads and vias sum to its figure). The spec says union; we follow KiCad. Round pads come out about 2% above KiCad, and `subtract_holes_from_copper` is an approximation.
- Without kicad-cli statistics (KiCad 9), auto falls back to our own count with `kicad_cli_stats_unavailable`, naming what is missing. A copper zone without a saved fill gives `zone_fills_may_be_stale`.
- A missing plot layer selection is read as KiCad 10's own default. KiCad 10 drops castellated_pads and zone_defaults on save, so writing them warns. Live, on 9, dimensions, barcodes and groups are `unsupported_capability`, and the title block is `not_permitted`.
- KiCad 9 and 10 report a shape's "default" stroke as "solid" after any API update. Only the live readback check treats that pair as equal; readers still report what the file says.

### 2026-12-17: git remotes stay inside the allowed roots
- Push and pull read both fetch and push URLs (after insteadOf rewriting). A local remote must lie inside the allowed roots (`remote_outside_allowed_roots`), and only https, ssh and local paths are accepted (`transport_not_allowed` for ext::, fd::, git:// and http://). This closes the open item above.

### 2026-12-17: full run under load
- Full suite at dae14d7 (316 tools): 2890 passed, 38 skipped, 3 failed, 1 error, all live KiCad 10 tests where the sandbox KiCad did not answer in time (readback timeouts, and a version check against a silent KiCad) while about twelve agents were testing at once. The run before, at cfad8fb, passed in full. To be rerun when the machine is quiet.

### 2026-12-17: M12 schematic tools (drawing sheets, tables, copying, footprints, design blocks)
- Design-block metadata `<name>.json` uses description, keywords and fields; KiCad's own key names are unconfirmed, so the reader also accepts a keyword list and {name, value} fields.
- A placed block keeps its source symbol UUIDs under a fresh root UUID. Its origin is the top-left of its items, repeats snap to the 1.27 mm grid, and with annotation `keep` only the first placement keeps its designators.
- Sheet mode: all repeats share one child file, each with its own box; hierarchical labels become pins on the right. Saving skips sheet boxes (`sheet_skipped`).
- update_design_block finds the placement offset by voting, then matches symbols by lib_id, unit and position; matched symbols keep designators and instance data.
- place and update are dry runs by default; a plan revision is checked when given but not required.
- Open: the board half is written after the schematic as a separate edit, not in the same transaction. It moves into one transaction once DesignEdit.file() can carry a board (approved for the board agent). apply_layout waits for update_pcb_from_schematic and warns `board_not_synced` until then.
- Path spelling (accepted): core will resolve paths to their spelling on disk, so a case-insensitive file system cannot make one file look like two to the walker, locks and revision checks, nor copy a wrong-case Sheetfile that breaks on Linux.

### 2026-12-17: M11 schematic tools
- Schematic groups cannot be locked: KiCad 10.0.6 refuses a `locked` token, so lock and unlock are `unsupported_capability` (`fmt_group_lock_sch`). Ungrouping hands members to the enclosing group.
- Rule-area flags default to KiCad's neutral values; flags on a KiCad 9 file are `fmt_rule_area_flags`.
- Swap checks that the nets afterwards are the old ones with only the swapped pins exchanged (`unintended_contact` or `net_merge` otherwise). Constrained pin swaps need the same type and name; unconstrained swaps need `allow_unconstrained` and the eeschema preference.
- Replace refuses a label merge even in a dry run; renaming a global label onto an existing global name is `net_merge`; renaming a hierarchical label warns `sheet_pin_not_renamed`.
- Images keep the source DPI, assuming 300 with `dpi_assumed`. Repeat snaps symbols and wires to 1.27 mm and gives power-symbol copies new #PWR numbers.
- Top-level sheets: each entry is {uuid, name, filename}; deleting a file another top-level sheet uses is `file_in_use`. kicad-cli 10.0.6 netlists only the project's own root, so SC-INV-SCH-019's "netlist includes both" cannot be met.
- edit_variant rewrites the board's footprint variant clauses on rename, copy and delete. KiCad 10.0.6 has no project-file key for the current variant (`fmt_current_variant`), and both 9.0.6 and 10.0.6 answer "unhandled" to the IPC variant commands (`ipc_current_variant`), so live set_current is tested only against a fake.
- DesignEdit now writes .kicad_pcb as well as .kicad_pro and can remove a sheet, so one schematic transaction can carry a board change.

### 2026-12-17: autorouting and inject_drc_marker
- Freerouting is driven only through its command line (`interface: mcp` is `unsupported_capability`, `freerouting_mcp`). Java runs headless with a private home, a reduced environment, its network pointed at 127.0.0.1:9, and a process-tree kill at the time limit. `OKM_FREEROUTING_JAR`/`freerouting.jar_path` and `OKM_JAVA`/`java` come only from the environment or the user's own config, as absolute paths. No working-folder search for the JAR.
- DSN export: each footprint is its own pre-rotated image placed `front 0`; repeated pad numbers get `@k`; names containing `-` are refused (`unsupported_name`). The edge clearance is kept by moving the boundary in; a non-convex outline is refused.
- Session import: coordinates must be whole resolution units, a qarc is the shorter arc, a half circle is refused. The DRC gate runs on a candidate copy before anything is committed and fails when DRC leaves something unchecked. Imported items get new UUIDs; a wrong readback count deletes them again and reports `outcome_uncertain`.
- inject_drc_marker reports `persisted: false`; `listed` is null on 10.0.6 because KiCad does not list markers over IPC.
- Not verified: a real Freerouting run (not installed), its flag names, rules-file format and log patterns.
- NetClasses: clearance falls back to 0.2 mm, and a class clearance of 0 counts as set (checked against DRC on 9 and 10).

### 2026-12-17: manufacturing, netlist generators and Gerber import
- export_manufacturing_package is all or nothing and applies the CPL correction policy and a designator cross-check. Package, cost and readiness use review's fab-house choice and manufacturing() checks; there is one copy.
- import_gerbers_to_board follows A-GBR-07 in our own code. Judgement calls: a component-pad flash over a plated hole with a flash on each outer layer becomes a plated pad, not a via; flashes with no pad form and non-round draws become filled polygons, counted as approximations; clear-polarity regions are subtracted on their layer; with no profile layer the extent of all files is the outline, with a warning. The board is checked with drc.check_board before writing; without a usable kicad-cli it is written with `not_validated`. Routed slots are counted, not imported.
- Neither kicad-cli 9 nor 10 imports Gerbers, which is why this is our own code.

### 2026-12-17: sandboxes stopped starting
- From about 16:30, new KiCad sandboxes fail with "KiCad did not create its private API socket in time" at a load near 10. About 25 KiCad processes from today's work are stuck in macOS's unkillable state: kicad-cli `pcb upgrade` on KiCad 10 (which hangs for good), KiCad 9 `jobset run`, a DRC, several sandbox pcbnew windows, and runs of KiCad's bundled Python from before that was forbidden. Live tests skip or fail until the machine is restarted. Every agent has been told never to run `pcb upgrade` on KiCad 10.

### 2026-12-17: later review checks (review.md §R7)
- audit_connections: `floating_input` (an input on a non-rail net with no fitted pin that can drive it), `conflicting_outputs` (two output or power_out pins of different fitted parts on one net), and LED series resistors (a resistor anywhere on the LED's string is fine; with an IC beside it instead, `led_current_unverified` as info, allowing for constant-current drivers; otherwise `missing_led_resistor`).
- audit_power_rails: `regulator_without_output_capacitor`, and `rail_over_budget` from the requirements record's `max_ma` against `capacity_ma`.
- audit_manufacturing: `via_in_pad`, `acid_trap` (straight segments of one net meeting between 1° and 90°), `silkscreen_over_pad`. Acid traps on arcs and pads, and silk text over pads, stay in `not_checked`.
- audit_decoupling takes an optional `board` and `max_capacitor_distance_mm` (default 5), giving `decoupling_capacitor_far`. `pcb_distance_checked` is true only when every passing pin was judged. The spec said it was always false; review.md, 03-algorithms and SC-REV-001 now say so only without a board.
- check_bom_health reads a local JLCPCB catalogue only if one is present and never fetches; without one, stock goes to `not_checked`, naming download_jlcpcb_database. Lifecycle and preferred distributor stay in `not_checked`: the catalogue has no lifecycle data.
- Footprint comparison: a square-cornered rectangle still equals KiCad's polygon rewrite of it after the board reader started reporting `corner_radius`; a rounded rectangle never does.

### 2026-12-17: KiCad 10 first (owner ruling)
- The owner ruled that work now targets KiCad 10 only, with KiCad 9 support backported later. New work is built and checked on KiCad 10.0.6. KiCad 9 behaviour already merged stays as it is, but no new KiCad 9 tests, refusals or compatibility work are added for now, and KiCad 9 failures do not block a merge.
- The test fixture `kicad_install` now uses only KiCad 10 by default. `OKM_TEST_KICADS=all` (or a list of majors such as `9,10`) brings KiCad 9 back for the backport.
- The M11 rule that each KiCad 10-only file feature gets a KiCad 9 `unsupported_capability` scenario is deferred to the backport.

### 2026-12-17: editor actions, simulation and the plugin and content manager
- run_editor_action runs only a built-in list of 16 view-only actions; `OKM_RUN_ACTION_ALLOWLIST` (environment only) can narrow it, never widen it. Its outcome is always "uncertain", since no action's effect is verified yet.
- run_simulation refuses `.control` blocks and the commands shell, source, write, wrdata, wrs2p, save, setcs and `set sourcepath` anywhere in the netlist or its includes (`spice_control_blocked`), after joining continuation lines, because a schematic is untrusted and ngspice would run them. Includes must lie in the project, KiCad's model folder or the allowed roots. ngspice runs `-b -n` with an empty SPICE_SCRIPTS, a time limit and a process-tree kill; our own control file loads XSPICE code models only from the ngspice installation's lib/ngspice folder.
- Workbooks are unsupported; S-parameters need ngspice 39 or later; sweeps cover R, C and L; plots use Pillow. ngspice is not installed here, so every run used a fake.
- PCM is off unless `OKM_ENABLE_PCM`. The package list and archives are checked against the repository's sha256; an archive without a checksum is refused. Archives are unpacked to staging and refused on `..`, absolute or drive paths, backslashes, links, devices or stray top-level files, with sizes capped by bytes actually read. Nothing in a package is run. Writes are refused while a KiCad of that version runs. Library nicknames are added only to existing user global tables.
- The PCM tools stay listed when PCM is off, because every tool is listed (the MCP 2026 recommendation the owner chose); calling one gives `provider_disabled`.

### 2026-12-17: rule-area generation and layout replication
- generate_placement_rule_areas draws a box or convex hull, grown by the margin, around the footprints of a sheet (with its sub-sheets), component class or group, and writes the areas with the routing module's rule-area writer.
- replicate_layout finds channels from the board alone (other sheet instances at the same depth with the same sheetfile) and matches footprints by symbol path, then by connection topology. The channel region is its rule area, or its courtyards grown by 1 mm; copper, zones and drawings are copied only when wholly inside it. Both tools plan, then apply with `expected_plan_revision`, and a re-run changes nothing.
- Across sides, drawings and text are not copied (`mirrored_not_copied`); placement rule areas are never copied. `net_mismatch` blocks only for nets the copied copper uses, and replacing locked copper blocks with `locked_item`.
- Replicated channels pass kicad-cli DRC on KiCad 10, on the same side and mirrored onto the back.

### 2026-12-17: paths spelled as on disk
- settings.resolve_path, the hierarchy walker and the file locks now use each existing path component's spelling on disk (kicad/spelling.py). On a case-insensitive disk "Child.kicad_sch" and "child.kicad_sch" are one file to the walker, one lock and one revision; before, `normcase` did nothing on macOS and the two spellings took separate locks. A copied sheet box takes the disk spelling for its Sheetfile, so the project still works on Linux. The allowed-roots check stays on the resolved real path.
- Harness fixture F-BLOCKS (F-DEMO plus a design-block library and project table) lets SC-INV-SCH-023..027 place, save, update and link design blocks for real.

### 2026-12-17: sandboxed KiCad needs a file at the default socket
- Cause of the "private API socket in time" failures since about 16:30: KiCad 10.0.6 on macOS falls back to `api-<pid>.sock` only when a file is already at `/tmp/kicad/api.sock`. While the owner's KiCad held that socket, sandboxes worked. Once it closed, the sandboxed KiCad tried to create `api.sock`, which its profile forbids, and ended with no socket. The stuck kicad-cli processes were a separate problem. The reboot cleared them but not this.
- Fix: while a sandbox starts, OKM binds a dead placeholder at `api.sock`. Nothing listens there, so a client gets connection refused, the same as when no KiCad is running. The placeholder is removed once the instance has its own socket.
- The placeholder is made only when `api.sock` is absent, and removed only if it is still the same file (device and inode). Starts take turns under `/tmp/okm-sandbox-start-<uid>.lock`, so no start removes another's placeholder.
- A KiCad of the owner's that starts within those few seconds finds a dead socket file. That is the state KiCad already meets after any crash.

### 2026-12-17: readiness sync check
- check_pcb_readiness runs `schematic_board_sync` through the read-only sync planner. A no-op plan passes. A ready plan fails, with one blocker for each non-zero change counter; the counts are in the evidence, not a list of every change. A conflict blocks, with one blocker per conflict. The planner's informational notes become warnings.
- The IPC capability probe now tests `ipc_inject_drc_error` by sending InjectDrcError aimed at a board that is not open. A bad-request answer means the command exists. BoardCheck carries kicad-cli's `stderr_tail`.

### 2026-12-17: M12 board tools (measure, images, graphics import, view, tables, shapes, copy, reannotate)
- Reference images: KiCad has no per-image opacity, so opacity is stored in the PNG's alpha channel. Changing opacity without supplying the image again is refused with `opacity_needs_image`. PNG, JPEG and BMP up to 16 MiB decoded.
- set_board_view: layer presets, viewports and layer pairs live in the .kicad_pro board section, not .kicad_prl as the spec says. Every shipped example is empty, so they are reported as unsupported. Opacity, highlighting a named net and ratsnest "none" are unsupported too. Clearing the highlight and zoom run as tool actions, with a `run_action_unverified` warning.
- import_graphics: SVG and DXF; DXF needs the optional `dxf` extra (`ezdxf>=1.4,<1.5`). Curves are flattened into lines. External references are listed as skipped and never opened. Untrusted-file limits: 32 MiB, 200k entities, 50k items written, block depth 16, ±2 m.
- Board tables: KiCad 10.0.6's API has no table type, so a board open live is refused with `unsupported_capability` (needs 10.0.7). The format check uses `fmt_table_uuid`.
- transform_board_shapes: results with holes become separate polygons (`holes_as_polygons`). Booleans, offset and convert delete the originals unless `keep_originals`. Rewriting an existing zone's outline is refused live.
- reannotate_board writes board and schematic in one transaction. The schematic defaults to the board's stem.

### 2026-12-17: M12 library tools and imports
- generate_footprint uses `data/standards/ipc7351b_land.json` (`complete: false`). It holds only the values that two public reference pages agree on: gull wing above 0.625 mm pitch, and courtyard excess. Chip, small chip, molded, fine-pitch gull wing, QFN/DFN and BGA are refused with `fillet_table_missing` until checked values are supplied in `<data_dir>/standards/` (OQ-75). QR codes, DIP and pin headers need no table.
- import_eagle_project converts Eagle in OKM: one symbol per library, deviceset and device. Supply parts become power symbols. Named nets get a label on every segment. The Footprint field is left empty. `kicad_cli` as converter is refused, since kicad-cli has no schematic import. import_board refuses a format the installed kicad-cli doesn't list with `unsupported_capability`.
- External libraries store credentials as `${VAR}`, and a username counts as a credential. Search covers SQLite only.

### 2026-12-17: M11 routing tools
- edit_zone refuses cut-outs outside the outline (`cutout_outside_outline`) rather than dropping them. get_board_connected_items reports method `okm_graph` even live.
- edit_board_net and set_teardrops refuse a live apply when pads or teardrop settings must change; their dry runs still work.
- cleanup_tracks repeats until nothing changes, so a second run finds nothing. Zone fills, and the outlines of unfilled zones, count as connections; the spec's step 1 says to leave zones out.
- add_copper_thieving draws crosshatch as line pieces, keeps out of rule areas that forbid copper, and applies the edge clearance to the region boundary too.
- add_rule_area deletes the new zone on `readback_mismatch` and reports `compensated`. A failed delete gives `outcome_uncertain`.
- set_tuning_profile and set_tuning_pattern wait until a .kicad_pro written by KiCad confirms where tuning profiles are stored. Unconfirmed key names from KiCad 10.0.6: `tuning_profiles` and net-class `tuning_profile`.

### 2026-12-17: design blocks on the board, component classes, harness steps
- place_design_block plans the board inside the schematic's DesignEdit and writes both as one transaction. The netlist comes from kicad-cli run on a private copy of the planned sheets. A board open live is refused with `file_open_in_kicad`.
- apply_layout adds the placement's footprints through the sync planner: only this placement's parts, nothing deleted, no relinking by reference. Footprints come from the project's libraries, or else from the block's own board. Sync conflicts give `plan_blocked`.
- Rule areas with component classes are gated on the format capability `fmt_component_classes_pcb`. `ipc_rule_area_placement` has no probe: the placement fields belong to the Zone message, and the spec's mention should go.
- The harness has both ways to reuse an earlier reply: `name` with `{steps.<name>.<path>}`, and `from_reply`, which reads the step just before. Design-block library sheets are exempt from the KiCad 9 fixture-format test (KiCad 10 first).

### 2026-12-17: library tables and running KiCads
- initialize_library_tables and manage_pcm_package refuse with `file_open_in_kicad` only when a KiCad of that version, or of an unknown version, uses the same config folder. Each program's config folder comes from its own environment (`KICAD_CONFIG_HOME`, else the platform default under its `HOME`). When that environment cannot be read, the program is taken to use the current user's default folder. A KiCad open on the user's own config no longer blocks a private one.
- set_kicad_settings follows the same rule for its global files. A KiCad answering on the API socket for that version still blocks it, because IPC does not say which config folder that KiCad uses. `project_local` is unchanged: it is blocked only while KiCad has that project open.

### 2026-12-17: rebuild fixes (pcb)
- update_pcb_from_schematic: the spec makes a missing footprint a conflict, so that stays the default. The new option `skip_missing_footprints` (default false) is a spec addition. With it, a new part whose footprint no library has is left out, with the note `missing_footprint_skipped` and the counter `skipped_missing_footprint`, and the plan can still be ready. A footprint that fails while replacing an existing one still conflicts.
- set_stackup_layer: the spec gives not_found when the board has no stackup, so that stays the default. The new option `create_stackup` (default false) is a spec addition: it first writes the stackup KiCad 10.0.6 uses for a board without one, checked with kicad-cli's IPC-2581 export. Masks are 0.01 mm and copper 0.035 mm. The rest of the board thickness is split evenly over the dielectrics, which alternate core and prepreg, starting with core; FR4, εr 4.5, loss 0.02. Silk and paste rows have no thickness. Given alone, the option only creates the stackup.
- The board drawing tools accept an argument that does not apply to the shape when it is given at its default value, such as `fill: "none"` on a line. Any other value is still refused.
- Before KiCad's first start the library tools read KiCad's template tables (A-LIB-01), but kicad-cli reads no table, so DRC reported stock footprints as `lib_footprint_issues`. A kicad-cli run on a document now gets a private copy of the configuration folder (top-level files only) with the missing template tables added, through KICAD_CONFIG_HOME, for that run only. The user's folder is never written, and a configuration that has its tables is used as it is.

### 2026-12-17: readiness reads the board named by board_source
- check_pcb_readiness: `board_outline` and `zones_filled` read the board with `read_board(board_source)`. The spec's input table says board_source is "for the sync dry run", but these two checks look at the board itself, so with `auto`/`live` they check the editor's board, unsaved edits included (evidence `tool: kicad_ipc`, with a warning that ERC and DRC check the saved files). `saved` reads the file (`tool: board_file`). ERC and DRC stay on the saved files (verification convention 1). The sync dry run still takes its board where it is authoritative, as `update_pcb_from_schematic` does; `board_source: saved` does not move it to the file.
- The outline check reads each Edge.Cuts kind through its own facts: circle (centre and radius), rectangle, polygon (arcs drawn out), arc, line and Bézier curve. A loop with fewer than three distinct points bounds nothing and is not counted. Rounded rectangle corners are not drawn out.

### 2026-12-17: per-use designators on shared sheets (spec addition)
- No tool set the designator of one use of a sheet used more than once: `edit_schematic_component.new_reference` writes every path, and `annotate_schematic` only numbers. Added `sheet_instance_path` to `edit_schematic_component` (schematic.md input table), the name the analysis and hierarchy tools already use. With it, `reference` is the designator in that use, and only that path's `instances` entry changes, on every unit of the part. Other changes in the same call still apply to the part in every use.
- The Reference field shows one use's designator. It follows only when the edited use is the sheet's first in page order. The path may be the UUID path or the readable `/ch2/` form.
- The new designator must be free in the whole design. Another part, or the same part in another use, refuses it (`reference_in_use`); other units of the same package in the same use share it. A part with no entry for the use is `stale_target` (`stale_instance_metadata`), pointing at `annotate_schematic`.
- `new_reference` without `sheet_instance_path` on a sheet used more than once keeps the spec's behaviour and writes one designator to every use, which KiCad reports as duplicates. The call warns `reference_shared_across_uses`, naming the uses and pointing to `sheet_instance_path`.

### 2026-12-17: fixes from the schematic rebuild
- set_schematic_page already has `title_block.title`, as the spec's extension lists it: it is in the published input schema and it writes `(title …)`. Nothing to add. A test now checks the schema that tools/list publishes. The rebuild's client may have dropped the member, since a naive pass that strips JSON Schema `title` keywords also removes a property named `title`.
- add_power_symbol takes `designator` (such as `#PWR03`) to keep the symbol's own reference, and `mirror` (`none`, `x`, `y`, as in add_schematic_component), at the top level and per item in `symbols[]`. The spec's `reference` names the part whose pin the symbol goes on, so the new member has another name. A designator must start with `#` and carry a number (`bad_reference`). One the project already uses, or one given twice in a batch, is refused with `conflict` / `reference_in_use`. Symbols without one still get the next free number, and the output reports `mirror`.
- add_bus_entry was not slow in itself: it costs as much as add_schematic_wire. Every sheet edit parsed the saved sheet twice (once for connectivity, once for the hierarchy) and traced it three times. Now the hierarchy reuses the parse of the saved sheet, and the net-merge check reuses the trace that settle made when nothing has changed since. sexpr counts list changes globally, so this is exact. A call on an 80-entry sheet went from about 0.2 s to 0.1 s. The remaining parses (open, saved copy, read-back) are needed for safety. A test counts parses and traces per call.
- The generated divider board links each footprint as an update from the schematic would on KiCad 10: `(sheetname "<project>")` and `(sheetfile "<project>.kicad_sch")`. The pair starts in sync, and the readiness tests no longer run update_pcb_from_schematic first. KiCad 9 was not checked (KiCad 10 first).

### 2026-12-17: refill_zones and teardrops without a uuid
- KiCad 10.0.6 makes teardrop zones again on every fill. It saves them with no uuid and no name: `kicad-cli pcb drc --refill-zones --save-board` does this, and so does the board text the IPC API returns after a live refill. On the file route, refill_zones read this copy back keyed by uuid. All the new teardrops shared the key None, so only one survived, and the read-back reported `zone None is missing`. This failed on the rebuilt complex_hierarchy demo, which has 166 teardrop zones.
- On the file route, OKM now gives each teardrop zone it copies from KiCad's filled board a new uuid, written after `layer` as KiCad 9 did. Old teardrops that are deleted get one in memory first, so the read-back can confirm they are gone. KiCad reads these uuids and drops them again at its next fill. Teardrops have no stable identity across fills either way.
- On the live route OKM does not invent ids. list_zones and other reads show KiCad's teardrops with `uuid: null`, as KiCad reports them.

### 2026-12-17: repeated footprint names on boards (rebuild B12, B13)
- place_footprint: the spec refuses a reference that is already on the board (`conflict`, `reason: reference_exists`), and that stays the default. KiCad itself allows repeated designators: its microwave demo has four board-only footprints, all called POLY. The new option `allow_duplicate_reference` (default false) is a spec addition. With it, the footprint is placed and the warning `duplicate_reference` is given. place_footprint never links to a symbol, so such parts are board-only. Other tools then reach them by uuid; a shared reference is `ambiguous_target`, as pcb.md "Addressing" already says.
- export_footprints_to_library: the spec says "the first wins, the rest are reported", and that stays the default (`skipped` with `reason: duplicate_name`). Its message now says the contents may differ and points to the new option. `duplicate_names: "suffix"` (default `"first"`) is a spec addition. It saves every footprint, and the later ones are named `<name>_2`, `<name>_3` and so on, skipping names already taken, with the warning `duplicate_name_renamed` for each. On the microwave demo it writes POLY, POLY_2, POLY_3 and POLY_4. The file contents are not compared: two footprints with the same name are both kept even when they are identical.

### 2026-12-17: export_footprints_to_library names its sources
- Each `written[]` and `skipped[]` entry now gives the source footprint's `uuid` as well as its `reference`, and both lists follow board order instead of being sorted by reference. Without the uuid, a caller could not tell which saved POLY, POLY_2, … came from which board footprint. The microwave rebuild placed 3 of its 4 POLY footprints at the wrong anchor. Board order also decides which footprint counts as "first" for `duplicate_names`.

### 2026-12-18: KiCad 10 tuning profiles and net settings version
- Probed in a sandboxed KiCad 10.0.6 (project saved through IPC, DRC through kicad-cli). Tuning profiles live at the project root: `tuning_profiles.tuning_profiles_impedance_geometric[]`, each `{profile_name, type (0 single, 1 differential), target_impedance (ohm), enable_time_domain_tuning, via_prop_delay, layer_entries[], via_overrides[]}`. A layer entry is `{signal_layer, top_reference_layer, bottom_reference_layer ("UNDEFINED" for none), width, diff_pair_gap (nm), delay}`; a via override is `{signal_layer_from, signal_layer_to, via_layer_from, via_layer_to, delay}`. KiCad drops the whole list when one entry lacks a key or has a string `type`.
- Units, from DRC: a layer `delay` and `via_prop_delay` are attoseconds per mm (6 ps/mm is 6000000), and `via_prop_delay` is multiplied by the via's height in the stackup. A via override `delay` is attoseconds for the whole via.
- KiCad 10 reads net settings of version 4 as KiCad 9 ones, migrates them to 5 and clears every net class's `tuning_profile`. blank_project now writes version 5 for KiCad 10 and 4 for KiCad 9. When create_netclass, any other net-class edit, or import_project_settings leaves a tuning profile on a class in a version-4 KiCad 10 project, the version becomes 5, as KiCad would write it, with warning `net_settings_upgraded`. Upgrading rather than refusing: the 4-to-5 migration changed none of the other keys in the probe.
- set_tuning_profile: reference planes default to the neighbouring copper layers. A layer without its own target uses the profile's (the first one given). A width or delay that is neither given nor computed is stored as 0, with warning `width_missing`. Computing from a board with no stackup is `plan_blocked` (`no_stackup`).
- Tuning-pattern generators, probed with kicad-cli and a sandboxed KiCad 10.0.6: `(generated (uuid) (type tuning_pattern) (name "Tuning Pattern") (layer) (base_line (pts (xy) (xy))) [(base_line_coupled ...)] (corner_radius_percent) (end (xy)) (initial_side "default|left|right") (is_time_domain) (last_diff_pair_gap) (last_netname) (last_status "tuned|too_long|too short") (last_track_width) (last_tuning_length) (max_amplitude) (min_amplitude) (min_spacing) (origin (xy)) (override_custom_rules) (rounded) (single_sided) [target_delay*] (target_length*) (target_skew*) (tuning_mode "single|diff_pair|diff_pair_skew") (members ...))`. Points need `(xy ...)`: `(end 38 35)` fails to parse. KiCad keeps what OKM writes and adds `target_delay*` when absent. `pcbnew.Generator.regenerateAllTuning` and `regenerateAll` return RAS_OK over IPC but changed nothing in the probe, so OKM draws the meander itself and lists the tracks as members.
- set_tuning_pattern decisions: equal-amplitude loops solved exactly (bisection), so no partial loop is needed. Loops are as many as fit with a lead of at least one spacing at each end; when the smallest allowed loops overshoot, fewer are used, and a single loop may go below `min_amplitude`. Out of reach with no copper in the way: the longest meander is still made and reported `too_short`, as KiCad does. Out of reach because loops were cut back or dropped for clearance: `plan_blocked` (`no_room`). Copper already closer than the clearance to the tuned run (for example the other half of a pair) is held to its present distance, not the clearance, so only new violations count. Default spacing is 3 x the width, and for a pair 3 x (2w + gap). Skew patterns default to single-sided on the side with more room. `corner_radius_percent` stores the radius ratio x 100. `target_delay*` values are written in ps; KiCad keeps them, but their unit is unconfirmed. Update and rebuild_all write a new generator with a new UUID (KiCad must not see a deleted id come back), so the reply carries the new uuid. Delete restores one straight segment per net between the chain's free ends. Live: grouped tracks named "Tuning Pattern" in a second commit, with warning `generator_not_created`; rebuild_all runs the RunAction and warns `outcome_uncertain`. Rule targets come from `.kicad_dru` rules whose condition names the net (`A.NetName`) or its class (`A.NetClass`, `A.hasNetclass`); the last matching rule wins.
- Net lengths: `Measure` in net_lengths is public now, so set_tuning_pattern measures with the same code as get_net_lengths. A delay target uses the profile's delay per mm on the tuned layer, and the stackup elsewhere when the profile has no entry.

### 2026-12-17: catalog of real-world KiCad designs
- `harness/real_world/catalog.json` lists public KiCad 6+ designs found on GitHub, with tier, licence, KiCad version (read from the largest `.kicad_pcb` header) and a pinned commit; `harness/real_world/README.md` is generated from it. They are for testing OKM against real projects, not fixtures.
- They are third-party work. `scripts/fetch_real_world.py` sparse-clones only KiCad, licence and readme files into `~/.local/share/okm-real-world`, outside the repo. Nothing from them is committed or copied into `tests/fixtures`, which stays generated (DECISIONS.md "Fixtures"). Repos with no licence are listed for local reading only.
- Tooling repos (AI, agent or MCP projects for KiCad) are left out by name and by description/topic keywords; the catalog only holds designs.

### 2026-12-17: route_trace speed on large boards
- A file edit no longer parses the whole written file again for its read-back check. The writer copies every list that the edit left alone byte for byte from the text it read, so only the changed top-level lists and the board's header (everything that is not an item, group or generated list) are parsed again and compared as before. An edit that changes a setting still parses the whole file, because a setting may depend on anything. The answer's board is the edited one, and its revision is still the hash of the bytes written, so revisions and conflicts work as before.
- The contact check (A-RTE-02) builds exact copper shapes only for items that may come near the new copper. A conservative box is read from each item's numbers: track ends plus half the width, via size, and for a footprint the furthest pad, including drill offset and trapezoid skew, with 0.1% to spare for rounded corners. Arcs, copper graphics, padstacks, custom pads and copper drawn in footprints are always measured exactly. The answers and their order are unchanged. Picking candidates still reads every item, but only its numbers.
- On a 6,000-item board (four copper layers, 1,000 parts), route_trace went from about 1.0 s CPU per call (median; best 0.49 s) to about 0.45 s (best 0.24 s), measured on a busy machine. Most of what is left is the single parse of the file. Keeping the parsed board between calls, keyed by its revision, would remove that too; it is not done here.

### 2026-12-17: starter kit size
- manage_embedded_files moves from `import` to `project`, where the spec's inventory table puts it. The starter kit (8 meta-tools, `project` 18 and `config` 8) is now 34 tools, and `import` adds 3. SC-META-001 and SC-META-003 still gave the counts from before the inventory additions (9, 7 and 2); they are updated.

### 2026-12-17: key-change logs live with their tree
- The board index's log of key changes was a module global in kicad/sexpr.py. Its entries are nodes, and a node's parent links reach the root, so up to 4096 entries pinned whole parsed boards after each call (route_trace on a 650 KB board: RSS 204 MB to 889 MB in 31 calls). Now each tree that an index stamps keeps its log on its top node's child list (`_Children.keys`), so the log dies with the tree. No global holds a node.
- `key_stamp(root)` starts the tree's log; `key_changes(root, since)` reads it. A change is logged in the tree that the node is in at that moment. A change in a counted list of a tree with no log (a node cut loose and put back around `Node.insert`, or a tree no index has stamped) cannot be placed, so it only bumps a global integer, and every index that sees the count change is made again. That is the old global log's "no way up" case, kept exact.
- Regression tests: tests/kicad/test_key_log.py. Twenty route_trace calls in one process leave no board tree alive and add less than 1 MB of traced memory. Indexed trees with in-place UUID changes are gone after `gc`. Both tests fail on the old code. Same repro after the fix: RSS 182 MB to 221 MB over 31 calls, peak 247 MB.

### 2026-12-17: harness triage
- SC-PCB-029: a footprint placed on B.Cu at rotation 0 keeps angle 0. KiCad 10.0.6's own flip, driven live in a sandbox (HX-PCB-004), reads back 0, which matches the file path (A-PCB-09 negates the angle).
- SC-SCH-081: when a `nets` entry names a power symbol's own pin and its own net, nothing is added (`already_connected`), because the symbol already names that net. A power symbol connected to nothing else keeps KiCad's ERC `pin_not_connected`. That is reported, not hidden; the caller should wire it.
- HX-SCH-002: with `wire_mode: detach`, wires and labels that touch only moved items (wires between moved pins, stubs ending in a label) move rigidly with the group (A-SCH-14 step 8). Only connections to items left in place are detached and reported.
- SC-VER-024 expects `NOT READY`, as the spec says. It expected `INCOMPLETE` while the sync check needed a live KiCad.

### 2026-12-17: the real_world test marker
- `real_world` marks tests that read the fetched public designs in place (`~/.local/share/okm-real-world`, or `$OKM_REAL_WORLD_DIR`). They are skipped unless the marker expression names `real_world` (`uv run pytest -m real_world tests/real_world`) or `OKM_REAL_WORLD=1`, and they skip when the designs are not fetched. They never run in CI.
- Tests take a `design` argument and are parametrised per design from `harness/real_world/catalog.json`: tiers A and B, after a second screen in `harness/real_world/__init__.py` that drops any repo whose name, description or topics match the tooling keywords, any tooling repo mentioning AI, agents or MCP, and any repo with `ai` as a name part. That screen drops one more repo from the catalog. A test that writes uses the `throwaway` copy, never the fetched tree.

### 2026-12-17: S-expression reader and real-world files
- Text after the root list is no longer a parse error. kicad-cli 10.0.6 loads a board, schematic, symbol library or footprint that has a stray `)`, a second list or other text after the root. It reads the first list and ignores the rest, even when the root closed early and items follow. The reader does the same: whatever follows the root is kept in `Document.suffix` and written back byte for byte, and `Document.trailing_text` says it is there. This reverses the earlier "unexpected text after the last ')'" refusal.
- `#` comment lines before the root are kept in the prefix, because kicad-cli loads such files. A `#` line inside a list is still refused. Empty files, truncated files and files that are not S-expressions are still refused; kicad-cli rejects them too.
- `parse` turns off Python's cyclic garbage collector while it builds a tree and restores the previous setting afterwards. Parent links make every tree cyclic, so the collector ran over and over during a large parse and found nothing to free; that was about 40% of parse time on big boards.
- The real-world round trip (`scripts/real_world_roundtrip.py`) skips files over 50 MB (`too_big`), reads one file at a time and does a full collection between files. A file counts as `slow` above 0.5 s plus 1.5 s per MB, about three times the corpus median.

### 2026-12-17: board rule keys and 1 nm tracks (B18, B19)
- set_design_rules and get_design_rules gain six KiCad keys from `board.design_settings.rules` (spec addition, defaults unchanged): `min_text_height`, `min_text_thickness`, `min_connection`, `min_groove_width`, `solder_mask_to_copper_clearance` (all mm, ≥ 0), and `min_resolved_spokes` (an integer count, 0–4). The reference is the `rules.*` key list in KiCad 10.0.6's pcbnew and the projects shipped with it. Left out: `max_error` and `use_height_for_length_calcs`, which are settings, not minimums; and `solder_mask_clearance`, `solder_mask_min_width`, `solder_paste_*` and `allow_*`, which KiCad 10 no longer writes under rules.
- route_trace refuses a straight track only when its ends are the same after rounding to whole nanometres. A 1 nm track, which real boards have, is accepted. cleanup_tracks' `zero_length` check uses the same rule, so it no longer deletes 1 nm tracks. Arcs keep their 1 nm degeneracy check.

### 2026-12-17: flipping keeps 3D model transforms (rebuild B17)
- Measured in a sandboxed KiCad 10.0.6. FlipItems left every model's offset, scale and rotation exactly as stored: offsets and rotations on each axis, a mixed transform, and a rotated footprint, flipped there and back. KiCad mirrors the model when it draws a back-side footprint; the file is not changed. A-PCB-09 used to refuse a model with a Y offset or an X or Y rotation (`model_transform`), on the assumption that the file route would have to transform it. It does not, so the refusal is removed. The file-route flip, placing on B.Cu and export_footprints_to_library's un-flip now keep the model transform unchanged, as KiCad's own flip and "Export Footprints to Library" do. A-PCB-09, pcb.md flip_footprint and SC-PCB-034 are updated. A live test checks that KiCad's flip and the file route agree on all seven transforms.
- Fields without a position, such as the `ki_fp_filters` property, pass through turns and flips unchanged, as A-PCB-09 says. Before, turning or flipping a footprint with one raised an internal error. In the stickhub demo, 86 footprints have one. Its export now writes all 94 footprints and skips none.

### 2026-12-18: Claude Code plugin and skills
- `plugin/` holds a Claude Code plugin: `.claude-plugin/plugin.json`, `.mcp.json` (starts `uvx open-kicad-mcp serve --transport stdio`, as the README's client entry does) and five skills: kicad-schematic, kicad-pcb, kicad-review and kicad-manufacture as DECISIONS.md "Guidance content" asks, plus kicad-basics. The basics skill holds the rules every task needs: toolset loading, revisions, plan and apply, live versus saved boards, undo and refusals. That keeps the four task skills short, and each one points to it. Each SKILL.md has the essentials and stays under 80 lines; details are in `reference/` files beside it.
- Written from the spec, this log, the rebuild scorecard and the rebuild notes, with general electronics practice. The opt-ins from the rebuild (`skip_missing_footprints`, `create_stackup`, `allow_duplicate_reference`, `duplicate_names`, `sheet_instance_path`) are taught where they apply. So is "refill last, and save a live board before kicad-cli checks", which the rebuild's refill and parity findings showed.
- No MCP prompts. 00-architecture §8.4 has none in v1, and the skills cover the same ground for Claude Code. The skill text is plain Markdown, so it can become prompts later if another client needs them.
- `tests/test_plugin.py` checks the manifests, each skill's front matter, length and links, and the layout. It also checks that every snake_case word in a code span in `plugin/` is a registered tool, a member or enum value of some tool's input or output schema, an error kind, or one of a few listed reason and warning codes. A misspelt or invented tool name therefore fails the test. Tool names are written as bare code spans, which the test reads.
- `uvx open-kicad-mcp` needs the package on an index. Until it is published, a developer points the plugin's `.mcp.json` at a local checkout (`uv run --directory <repo> open-kicad-mcp serve --transport stdio`).

### 2026-12-18: GitHub Actions tests
- `.github/workflows/tests.yml` replaces the earlier `ci.yml`. That file had no timeouts, permissions or concurrency, and it also ran KiCad 9 and nightly; the owner ruled KiCad 10 first. The jobs are `lint`, `unit` (Ubuntu and macOS, Python 3.11 to 3.14 from `requires-python = ">=3.11"`) and `kicad` (KiCad 10 from `ppa:kicad/kicad-10.0-releases` under `xvfb-run`, then the harness). Permissions are `contents: read`, checkout keeps no credentials, and superseded runs are cancelled. `tests/real_world` is ignored by path, because naming `real_world` in `-m`, even as `not real_world`, turns the suite on.
- Linux installs: the sandbox finds `pcbnew` and `kicad-cli` on PATH, then in `/usr/bin` and `/usr/local/bin`, and reads the release from `kicad-cli version` with packaging suffixes left out (`10.0.6-1~ubuntu24.04.1` gives `10.0.6`).
- Linux socket: KiCad's developer docs say only that the socket is made "in the user's temporary directory". The sandbox therefore waits for `api.sock`, or `api-<pid>.sock`, inside its private `TMPDIR` and never anywhere else. A failure reason now carries the end of KiCad's own output.
- `OKM_REQUIRE_KICAD=1` (set in CI) turns a KiCad test's skip for a missing or unstartable KiCad into a failure. A hook in tests/conftest.py matches the sandbox's and fixtures' reasons, so the many sites that skip on `SandboxUnavailable` need no change. Skips for other reasons, such as a KiCad 9-only check, stay skips and are listed with `-rs`.
- Harness isolation on Linux uses bubblewrap. It mounts `/` read-only, makes the home folder, `/tmp`, `/var/tmp` and `/run` empty, then mounts back the readable paths and the case folder. The home folder is made read-only, and there are new network, PID, IPC and UTS namespaces. With no X socket and no network, a server cannot open a KiCad window. The probe now reports errno numbers. On Linux, isolation can show as absence rather than `EPERM` (`ENOENT`, `ESRCH`, `ENETUNREACH`, `EROFS`), and those count as denied there; macOS still accepts only `EPERM` and `EACCES`. An empty but listable home counts as hidden. Ubuntu 24.04 limits unprivileged user namespaces, so CI sets `kernel.apparmor_restrict_unprivileged_userns=0` on the disposable runner.

### 2026-12-18: lint standard
- ruff selects E, W, F, I, N, UP, B, SIM, C4, PIE, RUF, PLE, PLW, DTZ, BLE, T20, ISC, PTH, ERA, RSE, FLY, PERF, LOG, G, S and PT. The old set was E, F, I, B, UP and SIM. On src, scripts and tests, 1,555 findings were fixed in code. Of those, 1,296 were PT018 compound asserts in tests.
- Left out on purpose:
  - D (docstrings): about 3,500 public items in src lack one. Most are Pydantic models, and their field descriptions are the docs.
  - TC: the import moves it asks for are noise.
  - FBT: boolean arguments mirror the spec's tool arguments.
  - ANN401: Any is the honest type for JSON and S-expression values.
  - PLR: complexity counts.
  - TRY003: long exception messages are the error contract.
- Per-file ignores, each with a comment in pyproject.toml:
  - S101, all of src: asserts state invariants, mostly so pyright can narrow types; no assert is the only check of an input.
  - Tests: S101, S105, S106, S108, S311, S314, S603, S607, S608.
  - T201: `__main__.py` and scripts.
  - S603: the modules that run kicad-cli, KiCad, git, ngspice or Freerouting with argument lists.
  - S607: process.py, which finds taskkill on PATH.
  - S108: ipc.py, for KiCad's own fixed socket locations.
  - S105: the S-expression and Gerber readers, which name their lexemes "token", and the DigiKey OAuth token path.
  - S608: SQL built only from constants, placeholders or quoted identifiers.
  - S314: XML that kicad-cli or this server wrote, or Eagle and SVG files whose readers refuse entities (expat 2.8 also refuses entity expansion).
  - RUF001 and RUF002: where × or other unicode is deliberate.
- RUF012 is ignored in the 23 tool modules whose Pydantic models have list or dict defaults. Pydantic copies each field default. A `default_factory` would drop the default from the published tool schemas.
- harness/ and tests/harness/ ignore the new rule families until their rewrite lands; then they move to the full set.
- Where a pathlib call is not equivalent, os.path stays, with a noqa comment that says why:
  - abspath, which normalises `..` without resolving links;
  - isabs, whose Windows meaning changed in Python 3.13;
  - string socket paths and glob patterns;
  - the basename of a URL path;
  - commonprefix, used as a character prefix.
- Behaviour changes:
  - The provider HTTP opener refuses any URL that is not https, or http to a loopback address. This covers S310.
  - `__main__` logs through the `open_kicad_mcp` logger instead of the root logger.
  - library_check catches only OkmError.
  - Dates that KiCad shows are local dates, taken from an aware datetime.
- ruff 0.17.7's RUF007 fix turned `zip(p[1:], p[2:])` into `pairwise(p)`, which is wrong. That site was corrected by hand to `pairwise(p[1:])`.

### 2026-12-18: check settings from older projects and whole pin maps (rebuild B8, spec addition)
- set_check_settings no longer refuses check names that older KiCad versions wrote and the project's version dropped: ERC `bus_label_syntax`, `conflicting_netclasses` and (on KiCad 10) `global_label_dangling`; DRC `hole_near_hole`, `overlapping_pads` and `zone_has_empty_net`. They are left out of the file with warning `retired_rule`, and the rest of the call goes ahead. KiCad 10 loads projects that name them and ignores them. They are not mapped to new names: the templates shipped with KiCad 10.0.6 list `hole_near_hole` beside `hole_to_hole`, so they are not renames. Any other unknown name is still `invalid_argument` / `unknown_rule`, so typos are caught. manage_exclusions keeps the strict check.
- KiCad 10's rule names, checked with kicad-cli 10.0.6: a template project with every name in the tables set to `ignore` gives `ignored_checks` equal to the tables' KiCad 10 names (46 ERC, 62 DRC), and the retired names do not appear. So every KiCad 10 name is accepted.
- New `pin_matrix`: the whole ERC pin map as `.kicad_pro` stores it (12 rows of 12 levels, `0`/`1`/`2` or the level names), so a project's map can be copied as it is. It is written as given. KiCad's dialog always sets both orders of a pair, so an uneven map gives warning `pin_map_not_symmetric` and is still written. `pin_map` pairs apply on top; `pin_matrix` with `reset_pin_map` is refused. A change to one order only of a pair is reported under both targets.

### 2026-12-18: board text glyph width (rebuild B15, spec addition)
- add_board_text and update_board_graphic take `glyph_width` (mm, > 0) beside `size`, which stays the glyph height. KiCad stores `(size height width)`; complex_hierarchy's copper text is `(size 2.032 1.524)`. A separate width was chosen over a `[w, h]` form of `size`, so `size` keeps one type, and over `width`, which update_board_graphic already uses for the stroke.
- Defaults keep the old behaviour: add_board_text without `glyph_width` makes square glyphs; update_board_graphic with `size` alone sets both, as before. `glyph_width` alone keeps the height. The text facts read the width (missing: the height), so list_board_graphics reports `glyph_width` for texts and text boxes, and read-back checks it on both routes. Live, KiCad's text size takes x as the width and y as the height.
- A kicad-cli DRC test shows the width counts: a six-letter copper text on a 20 mm board is clear of the edge with 1 mm glyphs and crosses it with 4 mm ones.

### 2026-12-18: a footprint's own texts and field mirroring (rebuild B16, U5, spec additions)
- set_footprint_field_position reaches a footprint's own text items (`fp_text user`) on one placed footprint: `user_text` names one by its text, `user_text_uuid` by UUID (as list_placed_footprint_graphics lists it). Exactly one of `field`, `user_text`, `user_text_uuid` is required, so `field` is no longer required on its own. Two texts with the same text are `ambiguous_target` with their UUIDs. An existing tool was extended rather than adding one: it already moves and restyles one text of one placed footprint, and the tool count stays 415. Exporting per-instance library variants was not chosen, because the text belongs to the instance.
- New `mirror` (bool) sets the mirror flag of a field or user text, so a back-side text can stay unmirrored as some boards have it (multichannel R3: KiCad's DRC reports `nonmirrored_text_on_back_layer`, which the live test reproduces). Output adds `user_text_uuid` and `mirrored`.
- Footprint facts gain `texts`: the user texts by UUID (`#<n>` in file order when a text has none), read like fields, so read-back checks them on every footprint edit. A footprint that KiCad creates live (placing, mounting holes) is checked without them: KiCad gives the texts inside a new footprint new UUIDs, which are their keys. Live, the BoardText items inside the footprint are changed in KiCad's own message.
- Probed with a sandboxed KiCad 10.0.6: KiCad's API ignores `visible: false` on a footprint's BoardText (the text stays shown), and KiCad opens a board's hidden `fp_text user` as a footprint field (named `Field4` in the probe). Hiding a user text while KiCad has the board open is therefore refused (`unsupported_capability`, `ipc_footprint_text_visibility`); on a closed board it works. Moving, resizing, changing layer and mirroring work on both routes and give the same DRC.

### 2026-12-18: boards from before KiCad 6 are refused
- The spec reads files from KiCad 6 onwards. A board stamped as KiCad 5 (version 20171130 or older) used to be parsed anyway, and reads failed with internal errors: KiCad 5 names footprints `module` and gives items `tstamp` instead of `uuid`. The real-world reads run hit this on one public design.
- Opening such a board now fails with `unsupported_capability` (`capability: read`, `required_version: 6.0`) and a hint to open and save it in KiCad 9 or later. OKM does not convert it itself.

### 2026-12-18: real-world read-only runner
- `scripts/real_world_reads.py` calls the read-only project, schematic, board, review and verification tools on each fetched public design through the stdio server, one project at a time, restarting the server every 20 projects and skipping boards over 30 MB (`too_big`). Its report and call log go to `.scratch/`, never into the repo, and give counts only.
- Plausibility oracle: components and sheets are counted from `kicad-cli sch export netlist --format kicadxml`, the same netlist OKM reads, because KiCad's own netlist format leaves out parts marked not on board.

### 2026-12-18: the unlocked flag in text positions
- KiCad 6 to 8 write `(at x y [angle] unlocked)` for footprint text whose orientation is not kept upright. Number reads of an `(at ...)` now take a trailing `unlocked` as no angle, so these boards no longer fail with `invalid_argument`. Four public designs hit this in list_footprints.

### 2026-12-18: splitting large stored fills before the union
- A stored zone fill is one ring whose holes are joined to the edge by cuts. Turning it into regions with holes used one Clipper union, which slows down sharply with size: 40 s for one fill of 30000 corners on a public board, so get_net_lengths there timed out. Fills with more than 5000 corners are now first split into simple rings (`SimplifyPolygon`) and then joined; the same board takes 4 s and gives identical output.
- The regions cover the same area. Two holes that meet at a single corner may come back as two holes instead of one, and the rings may start at another corner or come in another order. Fills of 5000 corners or fewer go through the old path unchanged.

### 2026-12-18: CI on Linux
- CI runs on Linux only (owner's decision): the unit job covers Python 3.11 to 3.14 on ubuntu-latest, and the KiCad tests and the harness run as two parallel jobs on ubuntu-24.04. macOS is covered by local runs.
- Push and pull-request runs do only `lint` and `unit` (owner's decision). The KiCad tests and the harness take over an hour each, so they run only through `workflow_dispatch`.
- `OKM_REQUIRE_KICAD=1` fails a skip for a missing KiCad only when the reason names a major in `OKM_TEST_KICADS` (or names none). Tests parametrised over KiCad 9 and 10 skip their KiCad 9 cases in the KiCad 10 CI job, as they do locally.
- KiCad tests find an install's stock libraries with `share_of` (`SharedSupport` on macOS, `share/kicad` on Linux) instead of the macOS bundle layout. The CI job installs `kicad-symbols`, `kicad-footprints` and `kicad-templates`; the 3D models are left out for their size.
- The harness's isolation probe counts ECONNREFUSED as denied for its loopback TCP check on Linux only: bubblewrap's private network namespace has its own loopback, so the harness's live listener is refused there. Other checks still treat ECONNREFUSED as reached.
- Temporary folders that a given-up kicad-cli or router may hold are made with `scratch_dir` and removed with `shutil.rmtree(ignore_errors=True)`. On Linux, `TemporaryDirectory(ignore_cleanup_errors=True)` still raised IsADirectoryError or RecursionError when a folder inside could not be removed.
- PLY export is skipped in the KiCad tests when kicad-cli was built with Open CASCADE before 7.7 (`version --format about`), as on Ubuntu 24.04; kicad-cli refuses it there.

### 2026-12-18: text expressions follow the KiCad release (owner's decision)
- KiCad 10.0.6 reads a number with an SI prefix inside it as more digits (`4k7` = 47000, `47n5` = 475n) and does not know `R` (`2R2` is shown as it is). KiCad 10.0.9 reads the digits after the prefix as the fraction (`4k7` = 4700, `2R2` = 2.2, `47n5` = 47.5n), which is what the manual describes. The owner ruled 10.0.9 correct and 10.0.6 a KiCad bug.
- expand_text asks the detected kicad-cli for its release and uses 10.0.6's reading only for releases before 10.0.9. With 10.0.9 or later, a development build, or no KiCad known, it uses the fixed rule. The rule is in `kicad/expressions.py` (`SI_FRACTION_SINCE`), so a later bisection can move the boundary to 10.0.7 or 10.0.8 if one of them is found to have the fix.
- A NaN result (`pow(-1,0.5)`) is shown as `-nan` on Linux on x86 and `nan` elsewhere, as KiCad's C library prints it on that machine (10.0.9 on Ubuntu x86-64 showed `-nan`, 10.0.6 on macOS arm64 `nan`).
- The live comparison test (tests/tools/project/test_expand_kicad.py) compares with whatever KiCad is installed, so it checks the rule of that release.
- Other KiCad 10 patch differences found by CI on 10.0.9 are handled where they already were: ERC positions are verbatim from 10.0.7 (A-VER-02), the API carries the pad-to-unit map from 10.0.8, and the live variant commands answer `not_found` for an unknown variant where 10.0.6 has no such command (`unsupported_capability`); the harness scenario accepts either.

### 2026-12-18: prompt evaluation
- `harness/prompt_eval` runs Claude Code headless (`claude -p`) against the server to build whole designs from briefs (owner's request). The building session gets `--tools ""`, `--strict-mcp-config` with only this server under the harness sandbox, `--setting-sources project`, `--disable-slash-commands` and a scrubbed environment. Its `init` event is checked, and the session is stopped if it lists any other tool, MCP server, skill, slash command or non-built-in plugin. Claude Code's built-in plugins add no tools here and are allowed. Its agents cannot be reached without the Agent tool.
- The plugin's skills are given whole in the system prompt instead of through Claude Code's skill loading, which would also offer whatever skills the user has installed.
- The default is the server's own: every tool listed (`--starter-kit` runs with only the starter kit). The first run used the starter kit and failed: `load_toolset` reported the toolsets as loaded, but Claude Code (2.1.310) never got their tools ("No such tool available"). Under the stateless MCP revision the loaded set travels in the `io.github.open-kicad-mcp/toolset_profile` request metadata, which Claude Code does not send, so on Claude Code dynamic loading does not work and the server's default is the one that does. The kicad-basics skill still tells Claude to load toolsets first; that is to be fixed in the skills.
- The reviewer and the brief writer get only `Read`, limited to their own folder, plus the `StructuredOutput` tool that `--json-schema` adds.
- Reference briefs are written from designs in the reference library (outside the repository, with their own licences) and are stored beside the design, not in the repository. Designs from the real-world catalog are not used: their content must not enter the repository or its reports.
- Pictures are kicad-cli PDFs turned into PNG with poppler's `pdftoppm` (and trimmed with ImageMagick when present), so the reviewer can look at them. 3D views come from `kicad-cli pcb render`.
- Claude Code passes thinking blocks to `--print` output without their text, with or without `showThinkingSummaries`. The building session is therefore asked to narrate its steps (`--no-narrate` turns this off), and `trace.md` gives the narration, calls and results as a timeline.
- Found by a smoke run: `list_symbol_libraries` on a fresh project returns about 80,000 characters, more than Claude Code takes from one tool result. Claude Code moves such a result to a file, which a session without file tools cannot read. To be handled in the server (paging or a smaller default).

### 2026-12-19: route_path, and routing guidance in the skills (owner's request)
- The first prompt-evaluation run routed a small board with one `route_trace` call per segment. Each call took under 0.2 s in the server and about 2 s of model time, so routing cost minutes of round trips. `route_path` is a new routing tool (416 tools): many routes in one call, each a polyline for one net, with a through via wherever a point names a new layer.
- All or nothing: every route is planned on one edit and `refuse_contact` runs over all new copper, so one route touching another net's copper refuses the whole call (`plan_blocked`, `other_net_contact`, naming the item). A live board gets one commit, so one undo step.
- Limits: 200 routes, 500 points per route, 2000 segments per call (`too_many_segments`). These keep one call to a size a client and KiCad's IPC handle comfortably.
- Vias at layer changes are through vias, not free (as KiCad's router places them), sized by the net class unless `via` gives sizes. Blind and buried vias stay with `add_via`.
- Refusals carry `field` naming the route and point (`routes[i].points[j]`), so an assistant can fix one point of a large batch.
- `dry_run` runs the whole plan against a copy in memory, like the other `carry_out` tools, without a plan revision: nothing is applied from it.
- Skills: kicad-pcb steers routing to `route_path` (and to `autoroute` for the bulk of simple boards), and away from one `route_trace` per segment. kicad-basics no longer says only the starter kit is visible, says what to do when a loaded toolset never appears, and asks for searches over whole-library listings.

### 2026-12-19: parallel unit tests and a test log (owner's request)
- pytest-xdist runs the unit tests on every core: 2877 tests in about 1 min 50 s instead of 10.5 min on the development Mac, with the same tests collected and no failures, so the tests share no state that matters. `make test` and the CI unit job use `-n auto`. The KiCad tests stay in one process: each worker would start its own KiCad.
- `OKM_TEST_LOG=<file>` makes `tests/conftest.py` append a line per test start and per result (time, worker, outcome, duration, `SLOW` from 5 s) from each worker; the xdist controller logs only the run's start and end. A start without a result is a running or hung test, which `make test-running` lists.

### 2026-12-19: layers live, net classes not (owner's request to route both through IPC)
- `add_layer` and `set_board_layers` are now `live_preferred`. While KiCad holds the board they send the new layer set with `SetEnabledLayers` (KiCad 9.0.5+, capability `ipc_board_layers`) and check the enabled layer names read back.
- What goes live is additions only. The API gives new layers KiCad's names and the signal type, writes no stackup rows, deletes the items of removed layers and cannot be undone. So a live call that removes layers, sets `user_name`, `rename` or `types`, gives user layers a side, or adds copper to a board with a stackup section is refused with `unsupported_capability` (`reason: board_open_in_kicad`), before anything is sent. A dry run of `set_board_layers` gives the same refusal. A live addition warns `layer_change_not_undoable`.
- Net classes stay file-only. On KiCad 10.0.6 every `SetNetClasses` call, even one that only creates a class, made the next save time out and KiCad stop answering (4 runs of 4, sandboxed). Saves after other live edits work. Shipping it would put the user's unsaved work at risk, so it waits for a release where the save works; re-probe 10.0.8 and KiCad 11. Other findings are recorded in docs/live-editing-evaluation.md: merge mode ignores a class sent back as implicit, replace mode zeroed a track width, schematic sizes come back in 100 nm units and `line_style` is never reported.

### 2026-12-19: IPC plan, Wave 1 results (probes on sandboxed KiCad 10.0.6)
- **`ParseAndCreateItemsFromString` is not used.** On 10.0.6 and 9.0.6 (`scripts/probe_parse_create.py`) the PCB editor checks the named document, then answers every string with an empty `CreateItemsResponse` (`IRS_UNKNOWN`, no items) and creates nothing: valid items, its own `SaveSelectionToString` output, a whole board and garbage alike, in a commit or not. Points, tables, hatched fills and footprints holding what the item API drops stay refused on open boards. A future route must be gated on a probe that sees a test item created, never on the command being handled. kipy 0.9.3 has no wrapper for it.
- **`RunAction`** (`scripts/probe_run_action.py`) answers `RAS_OK` or `RAS_INVALID` once the action has finished.
  - Tuning patterns: only `pcbnew.Generator.regenerateSelected` rebuilds them, with the generator selected through `AddToSelection`. It makes one undo step, keeps the generator's UUID and applies the stored parameters. `regenerateAllTuning` (which `set_tuning_pattern` `rebuild_all` sends today), `regenerateAll` and the `lengthTuner` amplitude and spacing actions do nothing over the API. Generator parameters cannot be changed live: `GetItems` refuses `KOT_PCB_GENERATOR` and parse-and-create makes nothing, so a live parameter update stays refused. Redo after a rebuild loses the generator (KiCad issue).
  - `pcbnew.ZoneFiller.zoneFill` refills only the selected zones: a candidate route for `refill_zones` with `zone_uuids`.
  - `common.Interactive.undo` undoes one whole commit without a dialog, but the server cannot tell whether the user edited since, so `undo_last_edit` stays refused on open boards.
  - Actions that edit the board are never exposed through `run_editor_action` (view-only, OQ-78); they run only inside the tools that need them.
- **Schematic editor messages** (Phase 5, KiCad 10 part). A schematic write refused because KiCad holds it keeps `not_permitted` / `file_open_in_kicad`, but the message names the schematic editor and the hint says the PCB editor can stay open. Schematic read tools (those with a `schematic` input, and `list_variants`) warn `unsaved_editor_changes_not_included` when the schematic editor holds the project (IPC) or the sheet's lock file exists. On 10.0.6 the schematic editor's `GetOpenDocuments` gives only the file name, without project path or name, so the IPC refusal never matched before this change and only the lock file refused. A bare name now matches when it is the target's name or the root sheet name of a `.kicad_pro` up to three folders above, erring towards "open": an unrelated open project with the same root sheet name also refuses.
- **Live copies** (Phase 4, `scripts/probe_live_copy.py`). `SaveCopyOfDocument` with `include_project=True` writes the board byte-identical to a later save, plus `.kicad_pro` and `.kicad_dru` renamed to the copy's stem. The editor's file name, modified state and the board on disk don't change. DRC on the copy applies the project's net classes and custom rules. Library tables, project libraries and sheets are not written, so L1 links them into the copy's folder and puts outputs in a separate folder (kicad-cli writes `.kicad_prl` beside the board and through links). KiCad does not create missing folders, refuses other extensions, writes relative paths into the project folder, and can report success without writing when the parent is not a directory, so the server sends absolute paths into a folder it made and checks the file exists. A copy takes 5 to 40 ms (603 footprints, 5005 tracks: 38 ms); stalls seen only came from machine load and hit any IPC call. DRC is compared by counts, since KiCad's violation pairing varies between runs. Side effect, also of `save_board_as`: a copy may make KiCad rewrite the project's `.kicad_prl`, and its `.kicad_pro` when that file is not yet in KiCad's own form. `GetDocumentModifiedState` has no handler on 10.0.6.

### 2026-12-21: board nets renamed live (IPC plan, N1)
- `edit_board_net` works on a board open in KiCad 10 for rename, merge and delete, as one commit (one undo step). Measured on 10.0.6: KiCad refuses a pad sent alone through `UpdateItems` (`ISC_INVALID_TYPE`), so each footprint with a pad on the net is sent whole with its pads' new nets (the usual `api_unrepresentable_item` refusal and `api_rewrite_lossy` warning apply). Tracks, vias, zones and copper graphics take the new name, and KiCad creates a net when an item names it. The read back checks every changed item and that no item still carries the old name.
- `GetNets` keeps stale names after a rename; net names are read from the items, as before.
- A live board with a net table (KiCad 9) stays refused (`file_open_in_kicad`). Net-class patterns and assignments are never edited (project file).
- Zones whose net changes lose their fill (`zone_unfilled`): KiCad keeps the old fill otherwise, and the file route already dropped it.
- Copper graphics now follow the net on both routes (before, they kept the old net, which left it alive on KiCad 10 boards). On delete they stay, with no net.
- `add_net` on a board open in KiCad 10 answers `unsupported_capability` (`board_net_table`) instead of asking to close a board that has no net table either.

### 2026-12-21: tuning patterns rebuilt and chosen zones refilled live (IPC plan, T1)
- On KiCad 10, `set_tuning_pattern` `rebuild_all` on an open board selects every tuning generator (found in `SaveDocumentToString`), runs `pcbnew.Generator.regenerateSelected`, and gives back the user's selection (warning `selection_not_restored` if it cannot). The helper is `kicad/board/actions.py` (`run_on_items`).
- Results are read back. `changed` means a pattern's copper or KiCad's recorded `last_status` / `last_tuning_length` changed. A stale pattern (`tuned`, but `last_tuning_length` outside `target_length_min..max`; delay and skew patterns are never judged stale) unchanged afterwards is never reported as rebuilt: `unsupported_capability` (`rebuild_not_applied`) when nothing changed, `outcome_uncertain` otherwise. Warnings: `kicad_drew_pattern`, `redo_loses_pattern`.
- `refill_zones` with `zone_uuids` on an open KiCad 10 board selects the zones and runs `pcbnew.ZoneFiller.zoneFill`, then checks they hold fill. Keepouts are refused (`rule_area`).
- KiCad 9 keeps the refusals (`ipc_run_action` with required version 10, and `zone_subset_refill`): the actions were measured only on 10.0.6, and selecting zones leaves KiCad 9's API busy.
- These actions stay inside the tools, out of `run_editor_action`. A live `update` still makes plain grouped tracks unless `require_generator` refuses it, since generator parameters cannot be set through the API.

### 2026-12-21: live copies for board checks (IPC plan, Phase 4, L1)
- When KiCad's PCB editor holds the board, `run_drc`, `get_drc_violations`, `audit_via_nets`, `check_pcb_readiness` (its DRC checks) and `validate_for_manufacturing` check a copy from `SaveCopyOfDocument` (`kicad/live_copy.py`, `board_for_check`) and report `checked_source: live_copy` (DRC's existing field name), without `unsaved_editor_changes_not_checked`.
- The copy goes into a fresh resolved `mkdtemp` folder (0700): `board/` holds the copy and links to the project's other inputs, never its project, rules, `.kicad_prl`, lock, backup, autosave or dot files; `out/` holds outputs. The folder is removed when the check ends. Messages and paths name the user's board, never the copy.
- The saved file is used, warning only when KiCad's board differs from the file, when there is no IPC, the board is not held, the command is unhandled or refused, no non-empty file appears within 2 s, or a library table names `${KIPRJMOD}/..`. After a 5 s timeout the warning is given without asking KiCad again; KiCad is never restarted. A copy is made whenever the board is open, without first checking for unsaved changes (5 to 40 ms).
- `sync_live_board` and `board_source: saved` check the saved file. A `run_drc` report of a live copy is compared, in `get_drc_violations`, with a new live copy. SC-VER-010 now expects an unsaved deletion to be absent.
- Accepted side effect (owner): KiCad may rewrite the project's `.kicad_prl`, and its `.kicad_pro` when that file is not yet in KiCad's own form.

### 2026-12-21: live copies for exports (IPC plan, Phase 4, L2)
- When KiCad's PCB editor holds the board, the board exports (Gerbers, drill, PCB PDF/SVG/DXF/PS, position, IPC-D-356 including `export_netlist` with a board, GenCAD, IPC-2581, ODB++, 3D), `export_bom` with source board, `export_board_report`, `export_manufacturing_package` outside JLCPCB assembly, and the board jobs of `run_jobset` read a copy from `board_for_check` and report `checked_source` (E6; the package keeps `board_source`, which gains `live_copy`). `source.path` stays the user's file; `source.revision` is the copy's.
- kicad-cli outputs are held back, and every file or in-memory output that names the copy's folder gets the user's folder instead (measured on 10.0.6: only GenCAD writes the board's path). `argv`, logs, warnings and errors are rewritten the same way; jobset archives member by member.
- `open_in_kicad` is given for a board only when the saved file was read and KiCad's board differs or a lock file exists. Schematics, projects and jobsets keep the lock-file rule.
- The saved board is used for a package with `expected_revision` (it names the saved board's revision), a jobset with an `execute_command` job (a command may rely on the project folder), and a 3D export whose models lie above the project folder. Jobset schematic jobs read the saved schematic (the schematic editor has no copy command). `estimate_cost` still reads the saved file.
- Spec fix found on the way: `run_jobset` does stage its outputs (it has since A-INV-EXP-05 was implemented); the side-effects text now says so.

### 2026-12-21: KiCad 10.0.9 measured (IPC plan, Phase 0)
- The notarized 10.0.9 macOS build (KiCad Services Corporation, same team as 10.0.6) is kept outside `/Applications`, so the server's own discovery does not pick it; the sandbox reaches it through `OKM_SANDBOX_EXTRA_KICAD`. Every probe script was rerun on it, one KiCad at a time.
- PCB editor, changes from 10.0.6: the variant commands (`Get/SetCurrentVariant`, `GetVariants`, `Add/Copy/Rename/DeleteVariant`, `SetVariantDescription`) and the embedded-file commands are handled. Unchanged: `UpdateBoardStackup`, `Get/SetTextVariables`, `UpdateBoardFromSchematic`, `RefreshEditor` and library commands are unhandled; `ParseAndCreateItemsFromString` still creates nothing; `GetDocumentModifiedState` has no handler.
- `SetNetClasses` followed by a save: the save takes no time and KiCad stays responsive (on 10.0.6 it hung 4 of 4 times). 10.0.7 and 10.0.8 were not measured, so a live net-class route is gated on 10.0.9.
- RunAction and live copies behave as on 10.0.6 (`regenerateSelected` rebuilds, the "all" actions do nothing; copies hold unsaved edits).
- Schematic editor: item, commit and hit-test commands that timed out on 10.0.6 now answer on 10.0.9 (to empty requests). Whether they actually edit a schematic is not yet known.
- Wave 3 follows: net classes (K2) and board variants (K4) can go live on 10.0.9; stackup (K1) and text variables (K3) stay refused.

### 2026-12-21: net classes live on 10.0.9 (IPC plan, Wave 3, K2)
- `create_netclass` changes a class in the project KiCad's PCB editor holds, on KiCad 10.0.9 and later (`ipc_netclasses`, gated on the version). It reads the classes with `GetNetClasses`, applies the file route's rules, sends only that class with `SetNetClasses` in merge mode, marked explicit, and reads it back. It returns `source: live` and a live revision (`expected_revision` is checked against it), and warns `project_unsaved_in_kicad` and `netclass_change_not_undoable`. 10.0.7 and 10.0.8 were not measured and keep the `not_permitted` refusal (`required_version: 10.0.9`).
- Measured on 10.0.9 (`scripts/probe_netclasses.py`): merge mode works whether the class comes back as reported or explicit. Replace mode drops what the message cannot carry, so it is not used. Microvia sizes and the schematic line style are neither reported nor applied. A field cannot be cleared. Schematic widths are in units of 100 nm. A save writes the class and keeps patterns, assignments, net colours and tuning profiles. Undo does not revert a class change.
- `nets`, `microvia_*` and `schematic.line_style` are refused live. `assign_net_to_class`, `set_net_color` and `set_tuning_profile` stay refused on every release: the API has no field for patterns, assignments, net colours or tuning profiles.
- A live copy with the project (L1/L2) makes KiCad write the project's `.kicad_pro` from its memory, so unsaved live class changes reach disk when such a check runs.

### 2026-12-21: live copies no longer write the user's project (owner's request)
- Measured on 10.0.9 (`scripts/probe_copy_project.py`): whenever KiCad holds unsaved project settings (here a net class set through `SetNetClasses`), `SaveCopyOfDocument` also writes them into the user's own `.kicad_pro`, with `include_project` false as well as true. With no unsaved project settings nothing in the user's folder changes. So a check or export of an open board could save the user's unsaved Board Setup changes as a side effect.
- Live copies (`kicad/live_copy.py`) and `save_board_as` now take KiCad's board as text (`SaveDocumentToString`, `ipc_board_snapshot`) and write it themselves; live copies put the project's saved `.kicad_pro` and `.kicad_dru` beside the copy. Nothing in the project folder is written. The text differs from KiCad's saved file only in layout (short lists on one line, a version line in each footprint); kicad-cli reads it and DRC gives the same result.
- Trade-off: checks of an open board use the project's saved rules, not unsaved Board Setup changes. This replaces the side effect accepted on 2026-12-21 for L1 and L2, which is no longer there.
- The live net-class test now runs DRC and a Gerber export after an unsaved class change and checks that no project file changed.

### 2026-12-21: variants on a live board (IPC plan, Wave 3, K4)
- KiCad 10's PCB editor keeps its own variant list in the `.kicad_pcb` (`(variants …)` after `(setup)`, left out when empty; 10.0.6 and 10.0.9) and ignores the project file's list. It locks the `.kicad_pro` and rewrites it from its loaded copy on every save, so the project's variants change only with KiCad closed: `target: project` keeps refusing with `file_open_in_kicad`, and the hint names `target: live_board`.
- Bug fix on the file route: `create_variant` and `edit_variant` now also keep the board's list in step (before, only footprint clauses changed and KiCad's list went stale).
- `target: live_board` (`create_variant`; `edit_variant` rename, copy, delete, describe) changes only the board in KiCad through the 10.0.9 variant commands (`ipc_board_variants`). It is planned against the live revision, read back with `GetVariants` and the board content, writes no file, and warns `variant_changed_on_board_only`. The commands make no undo step. Writing the schematic on disk while sending the board live was rejected: the project list would lag or be lost.
- `set_current` was verified on 10.0.9 and matches names without regard to case.
- `UpdateItems` carries per-footprint variant data on 10.0.9 but checks neither names nor fields (a candidate live route for `set_footprint_attributes(variant)`, not done).
- A quoted `(dnp "yes")` in a footprint clause stops 10.0.9 in a load dialog. The server's writers emit bare tokens; `test_variant_flags_are_written_as_bare_tokens` pins it.

### 2026-12-21: schematic editor over IPC on 10.0.9 (IPC plan, Wave 4, P5)
- Measured with `scripts/probe_schematic_ipc.py` on standalone sandboxed eeschema 10.0.9 and 10.0.6, with real payloads. On 10.0.9 the item commands answer but cannot edit: `CreateItems`/`UpdateItems` return `ISC_INVALID_TYPE` ("Could not decode a valid type") for every schematic message (wire, bus, notes line, local, global, hierarchical and directive label, junction), because KiCad 10's type table holds only board types. `DeleteItems` and `HitTest` find no item by UUID, with or without a sheet path. `GetItems`, `GetItemsById`, save, save copy, save to string, revert, title block, `RunAction`, `Ping` and `GetVersion` have no handler. Commits open and close but hold nothing. No file in the project folder changes. The project manager answers only `Ping`/`GetVersion`; `UpdateBoardFromSchematic` is unhandled everywhere.
- On 10.0.6 the first item or commit command (`CreateItems`, `UpdateItems`, `HitTest`, `BeginCommit`) hangs about 8 s and then crashes the schematic editor (SIGSEGV); the Phase 0 "timeouts" were these crashes. The server never sends them to a schematic editor: it asks a schematic editor only `GetOpenDocuments`, and its commit and item probes run only after KiCad reports an open board and are addressed to a board document. Any future schematic route must keep it so on 10.0.x (10.0.7 and 10.0.8 not measured: assume they crash).
- kicad-python 0.9.3's `kipy.schematic` and `kipy.schematic_types` do not import (they need protos it does not ship).
- Schematic writes stay refused while the schematic editor holds the file, on every 10.x release. Phase 5 waits for a KiCad 11 nightly and a kicad-python whose schematic module imports; the probe is rerun then, and a live route is gated on it seeing an item created and read back.

### 2026-12-22: a restarted KiCad is reached again without restarting the server
- Found in use: after KiCad was closed and opened again (here to upgrade 10.0.6 to 10.0.9), every request failed with `AS_TOKEN_MISMATCH` ("the provided kicad_token did not match this KiCad instance's token") until the MCP server itself was restarted. The client learns KiCad's token from its first reply and kept it for the life of the process; a new KiCad on the same socket path has a new token. `get_kicad_status` then reported the API as not answering and the open board as `file_open_in_kicad`.
- `_Client.send` now forgets a learned token on `AS_TOKEN_MISMATCH` and sends the request once more without one, which KiCad accepts and answers with its new token. KiCad checks the token before it dispatches a request, so the refused request did nothing and the one resend cannot apply an edit twice; this is the only resend the client makes. A token from `KICAD_API_TOKEN` is the user's and is never replaced: the mismatch is reported as before.
- The capability probe is tied to the KiCad instance it ran against and runs again after a token change, since the new KiCad may be another release. The KiCad version is already asked for on each edit.
- Tests: `test_a_restarted_kicad_is_answered_with_its_new_token`, `test_a_token_the_user_set_is_never_replaced`, `test_a_change_refused_for_its_token_runs_once`; the fake KiCad in `tests/kicad/test_ipc.py` now checks tokens as KiCad does.

### 2026-12-23: `update_board_graphic` sets text mirroring and alignment
- Found in use: a text on B.SilkS added without mirroring could not be fixed through the tools, so DRC kept reporting `nonmirrored_text_on_back_layer`. `update_board_graphic` now takes `mirrored` (bool) and `justify` (`left`, `center`, `right`) for text and text boxes. Other graphics refuse them with `property_not_applicable`, as for any property they cannot take.
- Both values were already facts of the text kinds, read by `list_board_graphics` and written by `add_board_text`. The file route writes KiCad's `(effects (justify [left|right] [mirror]))`, dropping the `justify` node when the text is centred and not mirrored. The live route sets `TextAttributes.mirrored` and `horizontal_alignment` on the item's message, and the result is read back from KiCad like any other update.
- Judgement call: moving a text to another side with `layer` does not change `mirrored` by itself. `add_board_text`'s `mirror: auto` covers new text. Turning a change of layer into a change of mirroring would make an update edit a field the caller did not name. Callers moving text to a back layer pass `mirrored: true` with it.
- Tests: `test_update_text_mirror_and_justify` (file), `test_mirroring_back_text_clears_kicads_drc` (kicad-cli DRC as the oracle) and `test_live_text_mirror_and_justify` (sandboxed KiCad, on B.Cu, because the shared sandbox board has no silkscreen).

### 2026-12-28: footprint filters are not a field; `references` in the placement checks
- Found in use: `update_footprints_from_library` with `dry_run: false` failed with `internal_error` on every footprint of a real board open in KiCad 10.0.9 (`ValueError: Enum BoardLayer has no value defined for name 'BL_'`). Footprints updated from the schematic carry `(property ki_fp_filters "…")`, the symbol's footprint filters, with no layer and no position. `fields_of` read it as a user field, so the live rebuild sent it as a `Field` with an empty layer. The fixture boards had no such property, so the live tests never met it.
- KiCad reads that property into the footprint's filters, not into a field, and its API carries it as `FootprintInstance.symbol_footprint_filters` (since 9.0.7). `fields_of` now leaves it out (so it is no longer listed, searched, or measured as a size-1 text at the footprint's origin), `build_message` sends it in that slot, and `lost_by_api` refuses a rebuild on KiCad before 9.0.7, which would drop it. File writes keep it: `_write_fields` only touches the fields it is given.
- Tests: the live footprint fixture (`prepare` in `test_footprint_kicad.py`) gives every linked footprint filters on KiCad 10, so every live footprint edit, the library update included, now runs with one; `test_footprint_filters_are_not_a_field`.
- Also found in use: `check_courtyard_overlaps(references: [C22], positions: {C22: …})` reported no overlaps where moving C22 there gave two, because `references` limited both parts of every pair, so a single reference was checked against nothing. Virtual placement itself was right (rotated parts included). Judgement call on the spec's "limit the check set": `references` now chooses the parts to check, each against every part on the board; overlaps among unlisted parts are not reported and `summary.checked` counts the listed parts. `check_placement_clearance` takes `references` the same way. Test: `test_scn_sc_plc_020_courtyards`.

### 2026-12-28: via diameter per layer on KiCad 10.0.9; DRC after a sync; shared live test board
- `set_layer_constraints(min_via_diameter)` wrote `(layer "B.Cu") (constraint via_diameter …)`. Measured with kicad-cli 10.0.9 on a through via: a `via_diameter` rule applies with no layer clause, with `(layer outer)` or `(layer "F.Cu")`, and with `(condition "A.existsOnLayer('B.Cu')")`; it never applies with `(layer "B.Cu")`, `(layer inner)`, `(layer "In1.Cu")` or `(condition "A.isOnLayer('B.Cu')")`. 10.0.9 evaluates the via's diameter on its first layer only (10.0.6 matched the layer clause). The tool now writes via-diameter limits as `(condition "A.existsOnLayer('<layer>')")`, which holds on 10.0.6 and 10.0.9 and means the same: vias that reach the layer. The other limits keep the layer clause; `hole_size` with `(layer "B.Cu")` still applies on 10.0.9. A rule written the old way is replaced on the next call.
- `run_drc(sync_live_board: true)` proved that the saved file holds what KiCad shows, then compared them again before checking and once warned `unsaved_editor_changes_not_checked` in a full test run (not reproduced alone or under CPU load). After a sync the saved file is now checked as it is, without the second comparison.
- The shared live board in `test_board_kicad.py` kept a mounting hole from `test_scn_pcb_066_unrepresentable_footprint` (10.0.8+), which broke `test_live_artwork_and_picture` when it ran next. The fixture's teardown now removes footprints as well as graphics.

### 2026-12-28: `solve_copper_current`, ported from the hacky-racer current-density CLI
- A new read tool in the routing toolset: the DC resistance of pad-to-pad paths through one net's zone fills and vias, the share of current per layer, the peak A/mm per layer away from the pads, and power and drop at a chosen current, with an optional heat-map PNG. It ports the owner's own command-line solver (`pcbcurrent.py` in the hacky-racer repository); the driver-board preset was not ported, and paths are a list of up to 32.
- Layout: the solver is `kicad/copper_current.py` and takes geometry only; `kicad/board/current_geometry.py` reads that geometry from a `BoardDoc` (file or IPC snapshot) with the existing pad, via, track and stackup readers; `kicad/copper_heatmap.py` draws the PNG with Pillow.
- Dependencies (owner's choice): numpy and scipy are an optional `solver` extra. With them the sheet is assembled with arrays and solved with `scipy.sparse.linalg.spsolve` on the connected part that holds the source (islands would make the matrix singular); every driver-board path solves in 0.02–0.3 s at its grid. Without them the CLI's Jacobi-preconditioned conjugate gradient runs in pure Python (`solver_slow` warning), stops at the call's deadline, and refuses grids over 1.5 million cells. No `multiprocessing`: paths run one after another in a worker thread, because Pool runs of the CLI hung on the owner's machine.
- Timeouts: a path that passes `timeout_seconds` is `timed_out` and the later ones `skipped`, with `outcome.status: partial` (the shared partial-success convention) rather than an error, so the solved paths are not lost.
- Generalised from the CLI: the copper layers come from the board; copper thickness from `copper_um`, else the stackup, else 35 µm outer / 17.5 µm inner with `copper_thickness_default`; via barrel length from `dielectric_mm`, else the stackup's dielectrics, else the board thickness split evenly with `dielectric_default`; each via's own drill and span instead of a fixed 0.3 mm through via.
- Pads are their true shapes (the owner asked for discs and stadiums; rounded and chamfered rectangles, trapezoids and custom primitives follow from the same shape reader), polygonised at 128 sides per circle. The CLI took every other pad as its bounding rectangle. Pads with the same number in one footprint are one terminal (the CLI kept the last).
- A via joins the cell that holds its centre on each layer of its span. Cell index is `floor((x - x0) / h)` with the division rounded first, as the CLI's `int((x - x0) / h)`: Python's exact float floor division put vias that sit on a cell edge in the next cell and moved two driver-board results by 0.9 %.
- Regression on a refilled copy of the driver board (2026-12-28, the CLI run without its Pool): fed the CLI's pad geometry, all 16 preset paths match the CLI within 0.012 %. With true pad shapes they differ by 0.0–0.4 %, except R23.4 → J7.1 on PGND_RTN at +3.0 %, where the rounded corners of R23's pads take copper out of the pad node next to the pour's neck. The board is not committed as a fixture (owner's choice); `tests/tools/routing/test_copper_current_reference.py` runs the comparison when `OKM_CURRENT_REFERENCE` names a reference file.
- Errors: no fill on the net is `invalid_argument` with `reason: no_zone_fill` (the spec has no precondition kind; the hint names `refill_zones`), next to `pad_not_on_net`, `pad_outside_copper`, `not_connected` and `too_many_cells`, each with `field: paths[i]`. `refill_zones` uses `filled_copy` (kicad-cli 10 on a private temporary copy), never the user's board, open or saved.
- `resolve_net` now compares candidate names without a leading `/`, and its `not_found` carries a "Did you mean" hint: `/VBUS` on a board that has only `VBUS` now suggests it. (`VBUS` for `/VBUS` was already resolved with `net_resolved`.)
- The heat map is a read tool's optional export, as `render_board`'s `output`: checked with `output_path`, `.png` only, written atomically.

### 2026-12-29: `set_board_stackup`, the whole stackup in one call
- The owner asked for the server to set the stackup. `set_stackup_layer` changes one row of one ply at a time and cannot change a dielectric's type, its number of plies or the board-level settings, so the owner chose a new tool. It is a planned edit (`dry_run` true by default, then `expected_plan_revision`) because it changes many rows at once. It is `file_only`, as `set_stackup_layer`: 10.0.9 does not handle `UpdateBoardStackup` (Wave 2 probe), so a board open in KiCad is refused with `file_open_in_kicad`.
- Copper is given in oz (1 oz = 0.035 mm, KiCad's own default for a copper row) or mm, keyed by layer or by `outer`, `inner`, `all`. Precedence, most specific wins: a named layer, then `outer`/`inner`, then `all`. The same key in both maps is refused rather than ranked.
- `dielectrics` takes exactly one entry per dielectric, top to bottom, with `{}` to keep one. Judgement call: matching by position is how a fabricator's stack-up sheet reads, and a wrong count is caught instead of silently changing the wrong row.
- `board_thickness` checks the sum of every row that has a thickness (masks included, as `add_default_stackup` and kicad-cli's IPC-2581 `overallThickness` count them) within 0.001 mm and gives `plan_blocked` (`thickness_mismatch`) otherwise. `thickness: "remainder"` on one dielectric fills the gap, so "1.6 mm, 7628 prepreg, core in the middle" needs no arithmetic.
- `plies` replaces a dielectric's sub-layers. With the same count each ply is set in place (so `locked` stays); with a new count only the ply tokens are rewritten. A value a new ply leaves out comes from the row's first old ply. A scalar thickness on a row with several plies is refused (`several_plies`); material, epsilon_r and loss tangent go to every ply.
- `finish` is stored as given: the allowed list lives in KiCad's source, which is not an allowed source here, and kicad-cli's IPC-2581 export maps ENIG to ENIG-N, so the common names are understood.
- Edge connector `no` and edge plating false remove their tokens, as KiCad writes them; new section tokens go in KiCad's order (`copper_finish`, `dielectric_constraints`, `edge_connector`, `edge_plating`).
- A board with no stackup gets KiCad's default one first (as `create_stackup`), with warning `stackup_created`, instead of `not_found`: a whole-stackup call states the stackup, so refusing would only add a step.
- `get_board_stackup` (and every stackup row) now reports `dielectric_type` (`core`/`prepreg`, null when the file does not say), so the change is visible; it is additive.
- Checked with kicad-cli 10's IPC-2581 export: thicknesses, DIELPREG/DIELCORE and the finish come back as set (`test_set_board_stackup_is_read_by_kicad`).
