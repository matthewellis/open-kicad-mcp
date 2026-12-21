# 03 — Algorithms

SPDX-License-Identifier: Apache-2.0

Merged prose algorithms: approach, constraints and expected results. No code. Each algorithm has a stable ID; tool entries in `01-tools/` cite them. Where the reference products solved the same problem differently, the algorithm states the rule OKM uses; the reason is recorded in the tool entry's **Resolution** line.

| Prefix | Domain | Source file in 01-tools |
|---|---|---|
| A-X | cross-cutting (revisions, writes, journal, dispatch, capabilities, verdicts) | 00-architecture, 02-behaviours |
| A-META, A-PRJ, A-CFG | meta-tools, project, config | meta.md, project.md, config.md |
| A-SCH-01..29 | schematic editing and wiring | schematic.md (part A) |
| A-SCH-51..71 | schematic analysis, layout, hierarchy, variants | schematic.md (part B) |
| A-PCB, A-PLC | board, footprints, sync; placement | pcb.md, placement.md |
| A-RTE, A-VER | routing and autorouting; verification | routing.md, verification.md |
| A-LIB, A-PRT | libraries and authoring; parts sourcing | libraries.md, parts-sourcing.md |
| A-EXP, A-REV | export and manufacturing; review | export-manufacturing.md, review.md |
| A-INV-PRJ, A-INV-CFG, A-INV-SCH, A-INV-PCB, A-INV-PLC, A-INV-RTE, A-INV-VER, A-INV-LIB, A-INV-EXP | inventory-derived additions (Part 10) | the "Inventory-derived additions" section of each domain file |
| A-GBR | Gerber and drill parsing, comparison, rendering, conversion (Part 10.9) | export-manufacturing.md (`gerber` toolset) |
| A-CALC | engineering calculators (Part 10.10) | calculators.md |

---

# Part X. Cross-cutting

## A-X-01 Revision computation

- **File revision:** read the file's bytes once; revision = `r1:` + the first 32 hex digits of SHA-256 over the bytes. The same bytes always give the same revision, on any platform. Tools compute the revision from the bytes they parsed, never by re-reading after parsing.
- **Revision map:** for multi-file reads (hierarchies, project sets), a map from canonical path to file revision. A combined token, when one is needed, is `m1:` + SHA-256 over the sorted `path\nrevision\n` lines.
- **Live revision:** ask KiCad to serialise the exact document (A-PCB-01 identity first), hash the returned text as above with prefix `l1:`. Two live revisions are equal only if KiCad's serialisation is identical.
- **Plan revision:** canonical JSON (sorted keys, no whitespace, floats in shortest round-trip form) of `{tool, inputs_without_dry_run_fields, input_revisions, plan}`; `p1:` + SHA-256 prefix. The apply step recomputes the plan from current state and compares; any difference is `stale_target` and nothing is written.

## A-X-02 Atomic single-file write

1. Acquire the cooperative lock for the canonical path (exclusive).
2. Check KiCad's lock file beside the target (refusal rules in 00-architecture §11.2).
3. If `expected_revision` is given, compare with the revision of the bytes read; mismatch → `conflict` (`revision_mismatch`).
4. Serialise the edited tree; write it to a new temporary sibling with no-replace creation; flush, fsync; copy the original's permission bits.
5. Re-read the target's bytes; if their revision differs from step 3's read → delete the temporary file, `conflict`.
6. Rename the temporary file over the target; fsync the directory (where the platform allows).
7. Parse the written bytes and verify the intended change; on mismatch `readback_mismatch`; if step 6 raised after the data may have landed, `outcome_uncertain`.
8. Release the lock; return the new revision.

On Windows, rename-over-existing uses the replace-existing primitive; a sharing violation (file open in another program) is `conflict` (`reason: file_in_use`).

## A-X-03 Multi-file write-ahead journal

Journal record: `{id, created, tool, project_dir, targets: [{path, before: revision | "absent", after_bytes_b64, after_revision}]}`, stored at `<project>/.okm/journal/<id>.json` with owner-only permissions.
1. Lock all targets in sorted order; check each against its expected before-state; refuse on any mismatch before writing anything.
2. Write and fsync the journal.
3. For each target in order, perform A-X-02 steps 4–6 (target creation uses no-replace).
4. Verify each target's after-revision.
5. Delete the journal; release locks.
Failure handling: before step 3 completes for any target → delete the journal, nothing changed. Mid-way → for each already-replaced target whose current revision equals its `after_revision`, restore the before-bytes (kept in the journal for that purpose) or delete it if it was absent; if any restore fails, leave the journal and report `outcome_uncertain` naming the journal id.
Recovery (`okm transaction recover`): for each target, current revision equal to `before` → apply `after`; equal to `after_revision` → nothing; anything else → `divergent`, journal kept, exit non-zero. `status` reports `pending | applied | divergent` per target without printing contents.

## A-X-04 Tool visibility and dispatch

For each `tools/list` and `tools/call`:
1. Determine the loaded set: profile handle from the call argument or request `_meta` → decode and verify; else stdio process set; else HTTP default set (starter kit, or all when eager) (A-META-01).
2. Visible tools = meta-tools ∪ {tool | mode allows its mode class ∧ its toolset ∈ loaded set}.
3. For `tools/call`: unknown name → `unknown_tool`; mode forbids → `not_permitted`; not in loaded set → `toolset_not_loaded` unless auto-load (A-META-01); then validate arguments against the input schema (first failure → `invalid_argument` with a JSON-pointer `field`), run the handler with a cancellation token and timeout, validate the output against the output schema (failure is `internal_error`, logged), record the call (A-META-03).

## A-X-05 Capability probing

1. kicad-cli: resolve the executable (02-behaviours §9.4); run `version`; for each subcommand path OKM needs, run `<path> --help` once and record subcommand presence and flag names. Cache by (path, mtime, size).
2. IPC: resolve the endpoint without connecting (00-architecture §4.5); on first use ping; read KiCad's version; detect optional capabilities by issuing harmless requests and treating an "unhandled"/"unimplemented" status as absent. Cache per endpoint until a ping fails.
3. File formats: from the version table, given the file's `version` stamp.
4. Tools query capabilities by name; a missing capability produces `unsupported_capability` naming it and, when known, the minimum KiCad version.

## A-X-06 Evidence-gated verdict combination

Each check yields `pass`, `fail` or `blocked` with evidence (source file revision, tool run, counts). The combined status is the maximum under blocked > fail > pass. Mapping to readiness: blocked → `INCOMPLETE`, fail → `NOT_READY`, pass → `READY` (advisory-only failures may give `NEEDS_REVIEW` where a tool defines them). A check is blocked when its tool did not run, timed out, produced output OKM could not parse, covered only part of the design, or reported a category as not run. Caller-disabled checks are reported as `skipped` and count as blocked for a readiness verdict.

---

# Part 1. Meta, project, config


The approach, constraints and expected results for each algorithm, written as prose. No code.

---

## A-META-01 Toolset resolution and tool visibility

**Inputs.**
- The registry: toolset → ordered list of tools, each tool with a mode class.
- The operating mode.
- The transport of the request.
- An optional profile handle, from a meta-tool argument or from the request `_meta`.
- The stdio process state.
- The eager and auto-load flags.

**Loaded set for a request.**
1. If a handle is present, decode it (A-META-01a) and use its set.
2. Otherwise, on stdio, use the process state.
3. Otherwise (HTTP) use the default set: every toolset when eager, else the starter kit `project` and `config`.

The stdio process state is initialised to the default set at startup.

**`tools/list`.**
- Meta-tools come first, in a fixed order. Then, for each loaded toolset in load order, its tools in registry order.
- Every tool whose mode class the mode does not permit is filtered out.
- The list is not paginated unless the SDK requires it. If it is, cursors must be stable for a given loaded set.

**`tools/call` lookup:**
1. Meta-tool → run it.
2. Not registered → `unknown_tool`.
3. Mode does not permit the tool → `not_permitted`. This check comes before the loaded check, so hidden tools cannot be reached through auto-load.
4. In the loaded set → run it.
5. Auto-load on:
   - stdio without a handle: add the owning toolset to the process state, run the call, then send one list-changed notification.
   - with a handle: run the call and add the warning `toolset_auto_loaded`.
6. Auto-load off → `toolset_not_loaded` with `toolset`.

**Load and unload.**
- Normalise each name: trim, and turn `-` into `_`. Remove duplicates while keeping the first occurrence.
- Split the names into known and unknown. If none is known, return `invalid_argument`.
- Compute the new set:
  - load appends newly loaded toolsets at the end of the load order;
  - unload removes the named toolsets;
  - `all` on unload empties the set.
- Write the result:
  - stdio without a handle: replace the process state. Notify once if the set changed, never once per toolset.
  - otherwise: only encode a new handle.

**A-META-01a Profile handle encoding.**
- Payload: the loaded toolset names in load order, joined by a separator that cannot occur in names.
- Handle: a format prefix, then base64url without padding of the payload followed by a 4-byte checksum of the payload, e.g. a truncated SHA-256.
- Decoding:
  - verify the prefix and checksum, else `invalid_argument` (`malformed_profile`);
  - drop unknown names with a warning;
  - an empty set is valid and means no toolsets.
- There is no secret and no server memory. Handles are not authorisation tokens.

**Expected results.**
- Loading `["sch_wiring","nope","sch_wiring"]` loads one toolset, reports `unknown: ["nope"]` and emits one notification on stdio.
- Over HTTP, two clients with different handles see different `tools/list` results from the same process.
- In `readonly`, `tools/list` never contains a `write` tool, whatever the handle says.

## A-META-02 Tool search ranking

**Corpus.** For every registered tool permitted by the mode:
- its name, split on `_` into name tokens;
- its full description;
- its toolset name and the toolset description.

The corpus is built once at startup.

**Query normalisation.**
- Lower-case and Unicode case-fold.
- Split on anything other than letters and digits.
- Drop tokens shorter than 2 characters, except digits.
- Map a small built-in synonym table onto canonical tokens. Examples: `footprint`/`component` on boards, `symbol`/`part` on schematics, `drc`/`design rule check`, `erc`, `gerber`/`fabrication`, `bom`/`bill of materials`. The table is our own and documented with the implementation.

**Scoring per tool.** Sum the best applicable weights for each query token, then normalise to [0, 1] by dividing by the maximum possible score for the query:

| Match | Weight |
|---|---|
| Whole query equals the tool name | 10 (single bonus) |
| Query token equals a name token | 4 |
| Query token is a prefix of a name token (at least 3 characters) | 3 |
| Query token is a substring of the name | 2 |
| Query token appears as a word in the description | 1.5 for the first occurrence, plus 0.25 per further occurrence, capped at 2.5 |
| Query token matches the toolset name or toolset description | 0.75 |

Additional rules:
- A tool must match **every** query token somewhere (AND semantics). If that yields nothing, fall back to OR semantics and add the warning `relaxed_match`.
- Ties are broken by whether the tool is loaded (loaded first), then by registry order.
- Each tool appears at most once.
- After `limit`, report `total_matches` and `truncated`.

**Expected results.**
- "gerber" ranks the Gerber export tool first.
- "save board" ranks `save_board` above `save_board_as`, by the exact-name bonus.
- "zone" returns the zone tools and no unrelated tool in the top 3.
- A query for a tool in an unloaded toolset returns it with `loaded: false` and lists its toolset in `toolsets_to_load`.

## A-META-03 Call recording

**Per call.**
- Assign an opaque `call_id`: a monotonic counter combined with a process start nonce, hex encoded.
- Record the start time, the tool name and the transport.
- After the handler returns:
  - compute the duration;
  - derive the status:
    - `not_found` for `unknown_tool` or `toolset_not_loaded`;
    - `error` for any other `isError`;
    - `partial` or `uncertain` from `outcome.status`;
    - otherwise `ok`;
  - take `error_kind` from the structured error;
  - `args_bytes` is the length of the serialised arguments; `result_bytes` is the total length of the serialised content.

**Storage.**
- A 100-entry ring buffer; the oldest entry is evicted.
- Per-tool counters: total, errors, not-found, partial, uncertain, total and maximum duration, last status, last timestamp.
- Optionally one JSON line appended to `<data dir>/logs/calls.jsonl`:
  - the file is opened lazily and created with owner-only permissions;
  - write failures increment a counter and log a warning, but never fail the call;
  - the log is disabled with `OKM_CALL_LOG=off`.

**Privacy.** Arguments and results are never stored.

**Ordering.** The meta call that reads the buffer is recorded after it returns.

**Expected results.**
- After 150 calls the buffer holds the latest 100.
- `get_server_stats.total_calls` counts every call, including meta-tools.

## A-META-04 Server info probes and redaction

**kicad-cli.**
- Locate it: config → environment → `PATH` → platform default locations. The candidate list lives in the version adapter.
- Run its version command with the probe timeout and parse `major.minor.patch`.
- Map the outcome to `probe_status`: `ok`, `not_found`, `timeout` or `failed`.

**IPC.**
- Use the endpoint resolved at startup: config → `KICAD_API_SOCKET` → platform discovery. Discovery never connects to a socket it has not identified as owned by the current user.
- Send `Ping`, then `GetVersion`. Classify failures as in A-PRJ-05.

**Capability probe.**
- Combine:
  - the IPC API version and the presence of commands, learned by sending harmless queries and treating "unhandled" as absent;
  - kicad-cli sub-command availability, from parsing the help output of `pcb import`, `sch erc --format json` and similar;
  - the static file-format version table.
- Each feature records its evidence source.
- Results are cached per process for 60 s. `probe: false` returns the cache and its age.

**Redaction of endpoints.**
- Parse as a URI. Drop user-info, query and fragment, and replace a leading home path with `~`.
- Never print the token, only whether one is set.
- Report environment variables by name only.

**Expected results.**
- An endpoint `ipc://user:pw@/home/u/x.sock?t=1` is shown as `ipc://~/x.sock`.
- A missing kicad-cli gives `probe_status: not_found` and a successful tool result.

---

## A-PRJ-01 Project resolution and descriptor

**Resolve.**
- Canonicalise the path and check it against the allowed roots.
- Cases:
  - `.kicad_pro`: use it.
  - Directory: list `*.kicad_pro`. None → `not_found`; several → `ambiguous_target`.
  - `.kicad_sch` or `.kicad_pcb`: the sibling `<stem>.kicad_pro` if it exists. Otherwise, if the directory has exactly one `.kicad_pro`, use that and add the warning `stem_mismatch`. Otherwise `not_found`.
  - Any other extension → `invalid_argument`.

**Describe.**
- For each role file (project.md P2): existence, size, mtime and revision (00-architecture §6).
- Read only the file header: the first `version`, `generator` and `generator_version` tokens. For JSON files read `meta.version`. Do not parse whole files except when walking the hierarchy.
- Map the format version to a KiCad major through the adapter's table:
  - known 9.x / 10.x ranges map to 9 / 10;
  - newer-than-10 ranges listed as best effort map to 11;
  - anything newer → null, plus `newer_than_supported`.
- Lock presence: `~<file>.lck` beside each file.

**Hierarchy walk.**
- Breadth-first from the root schematic over sheet file references. Resolve paths relative to the referring file.
- Use a visited set keyed by canonical path. Count instances per file as the number of sheet references reaching it.

**Live.**
- Ping. If that fails, record `ipc_failure` and set the open flags to null.
- `GetOpenDocuments` for PCB and schematic types. Canonicalise the returned paths and compare them with the board and root schematic.
- An unhandled schematic query → `schematic_open` from lock evidence.

**Expected results.**
- A fresh `create_project` output describes three files with `kicad_major: 10`, identical generator versions and no locks.

## A-PRJ-02 Project creation and template copy

1. Validate the name and paper, and resolve the template. Compute the three target paths, plus `.kicad_dru` when it will be copied from the template. If any target exists → `conflict` listing all of them.
2. Build the schematic in memory:
   - KiCad 10 header with the current format version for schematics, our generator name and a generator version;
   - a fresh v4 root UUID;
   - paper token, with `portrait` when requested;
   - a title block with title and date;
   - an empty `lib_symbols`;
   - a root sheet instance with page `"1"`.
3. Build the board in memory:
   - KiCad 10 board header;
   - general thickness 1.6 mm;
   - standard 2-layer layer list, or the template's;
   - title block;
   - default setup, or the template's setup block, which includes the stack-up.
4. Build the `.kicad_pro` JSON:
   - `meta.filename` = `<name>.kicad_pro`, `meta.version` per the KiCad 10 table;
   - `sheets` = `[[root uuid, "Root"]]`;
   - board design settings and net classes: defaults, or from the template project with DRC exclusions removed.
5. **Template copy, file-level only.** From the template board take:
   - the copper layer count, the enabled layer list with user names and types;
   - the setup block: stack-up, pad-to-mask settings, aux origin reset to 0,0;
   - never items: no footprints, tracks, zones or drawings.
   From the template's sibling `.kicad_pro` take `board.design_settings` without `drc_exclusions`, and `net_settings.classes` with their patterns, but not the net-to-class assignments of specific nets. When `include_template_rules` is set, copy the template's `.kicad_dru` verbatim.
   A KiCad 9 template is read through the adapter and re-emitted in 10 syntax.
6. Write all files in one multi-file transaction (journal, before-image "must not exist", atomic replace, verify, remove journal).
7. Read back: parse each file and confirm the root UUID, paper and layer count.

**Constraints.** No pcbnew. KiCad must be able to open the result; `kicad-cli sch export pdf` and `pcb export pdf` succeed on it.

**Expected results.**
- Two creations give different root UUIDs.
- A 4-layer template with a renamed inner layer yields a 4-layer board with that name, and the template's net class appears in the new `.kicad_pro`.

## A-PRJ-03 Project rename

1. Resolve the project. Validate `new_name`. If it equals the old name → no-op success.
2. **Refusal checks:**
   - a lock file for any file in the set or any reachable sheet;
   - IPC reporting any of the documents open, when KiCad is reachable;
   - any target name existing.
3. **Plan the file renames** over `.kicad_pro`, `.kicad_sch`, `.kicad_pcb`, `.kicad_prl` and `.kicad_dru`, for those that exist.
4. **Plan the content rewrites:**
   - `.kicad_pro` and `.kicad_prl`: `meta.filename`.
   - In the root schematic and every reachable child sheet:
     - every symbol `instances` → `project` entry whose name equals the old name;
     - every sheet `instances` → `project` entry whose name equals the old name.
   - Entries for other project names are left alone: shared sheets used by several projects keep their foreign entries.
   - Count the rewrites per file.
   - Rewrites are token-level S-expression edits. Formatting elsewhere in the file is preserved byte for byte.
5. **Plan revision:** hash of the canonical plan plus the revision of every file read.
6. **Apply:**
   - Write a journal recording, per target, the before-image identity (path and revision) and the after action: rename, rewrite, or rename and rewrite.
   - Perform the content rewrites into temporary siblings, then do the renames and replacements.
   - On any failure, roll back in reverse order from the journal.
   - When everything is verified, remove the journal.
   - Then, outside the transaction (best effort, reported), rename `<old>-backups` if the target is free, and finally the directory if requested and its name equals the old name.
7. **Expected results.**
   - A kicad-cli netlist export of the renamed project lists the same references as before: no `?`.
   - The child sheet files keep their names, but their instance entries now name the new project.

## A-PRJ-04 Snapshot

1. Resolve the project. Compute the folder name `<project>_<UTC compact timestamp>[_<sanitised label>]`, adding a numeric suffix on collision. Create it with no-replace semantics.
2. `pdf`:
   - `kicad-cli sch export pdf` on the root schematic (all sheets) → `<stem>.pdf`.
   - If a board exists, `kicad-cli pcb export pdf` with the requested layers → `<stem>_pcb.pdf`.
   - Timeout 300 s each.
3. `design_files`: copy byte for byte, preserving relative layout:
   - the role files and all reachable sheets;
   - project library files whose library-table URI starts with `${KIPRJMOD}`.
   Files outside the project directory are not copied; they are listed in `warnings`.
4. Write `snapshot.json`: schema version, label, timestamp, project, and per source its path relative to the project and its revision at read time.
5. If a step fails, delete the snapshot folder and report the failure.

**Expected results.** The PDFs open, and the manifest revisions equal those that `open_project` reported just before.

## A-PRJ-05 KiCad status probe

**Process detection.**
- Enumerate processes with a cross-platform process library.
- Match by executable base name: `kicad`, `pcbnew`, `eeschema`, `kicad-cli` excluded, with `.exe` on Windows, or by a macOS app bundle path ending in `KiCad.app/Contents/MacOS/<name>`.
- Exclude the server's own process tree.
- Report pid, name and executable. Do not report command lines, which may contain paths the user did not ask about.

**IPC check.**
- Send `Ping` with the caller's deadline, then classify:
  - `not_configured`: no endpoint resolved;
  - `no_listener`: the socket or pipe is absent or the connection was refused;
  - `access_denied`: the OS refused;
  - `handshake_failed`: the transport connected but the protocol handshake did not complete (only seen when the deadline exceeds the transport's handshake timeout);
  - `transport_error`: any other transport fault;
  - `request_failed`: KiCad answered with a non-OK status, for example "not ready". This proves the request was received.
- If the caller's own deadline expires first: `timed_out: true` and `ipc_failure: null`.

**When responsive.** Send GetVersion and GetOpenDocuments for each document type. An unhandled reply marks that editor unaddressable.

**Board check (write route).**
- Live if the board is in the open list.
- File if:
  - the list is complete and the board is absent; or
  - KiCad is unreachable and no lock exists and the board was not seen live earlier in this process.
- Otherwise refused, with a reason.

## A-PRJ-06 KiCad launch

**Locate the GUI binary:**
1. configured `OKM_KICAD_BINARY`;
2. the `kicad` executable in the same install as the resolved kicad-cli: same `bin` directory, or the macOS bundle's `MacOS` directory;
3. `kicad` on `PATH`;
4. platform defaults from the version adapter.

**Launch.**
- If `if_running` is `report` and A-PRJ-05 detects a KiCad process, return without launching.
- Otherwise spawn detached: a new session or process group, stdin/stdout set to null, stderr captured to a bounded buffer for the first seconds only.
- Pass the project file as the single argument.

**Wait.**
- Poll `Ping` every 0.5 s until OK or the timeout expires.
- If the process exits during the wait → `external_tool_failed`.
- If the timeout passes with the process alive → success with `ipc_ready: false` and a warning.
- If no endpoint was resolved at startup, rerun discovery on each poll and report the endpoint found. Never adopt a socket owned by another user.

**Sandbox guard.** With `OKM_TEST_SANDBOX=1` the tool refuses before locating anything.

## A-PRJ-07 Live save with identity check

1. Canonicalise `board`. Resolve symlinks and case on case-insensitive file systems.
2. Ping, then get the open PCB documents.
   - Unreachable → `kicad_unavailable`.
   - Board not in a complete list → `wrong_document`.
   - Duplicate canonical matches, or an incomplete answer → `ambiguous_target`.
3. If `expected_revision` is given, read the live board revision (commit identifier, or a hash of the serialised document where the API offers it) and compare.
4. **Format-upgrade check.**
   - Read the on-disk header version.
   - Compare it with the format version the running KiCad writes, from the capability probe's file-format table for that KiCad version.
   - If the disk version is older and `allow_format_upgrade` is false → `plan_blocked`.
   - If the file does not exist yet, no check is needed.
5. Send the save command addressed to that specific document. Use the document specifier returned by the open-documents query, never "the current document".
6. **Read back.**
   - Read the file revision and header.
   - If the reply was lost → `outcome_uncertain`.
   - If the file is unchanged and the editor can be shown to have had modifications → `readback_mismatch`. An unchanged file is legitimate when KiCad had no unsaved changes; report `changed: false`.

**Save-as.** Same steps, but the IPC command is save-a-copy to `output`. In file mode it is an atomic byte copy after the lock and seen-live checks.

## A-PRJ-08 Editor identity and selection verification

**Identity.**
- Read the open documents for the editor kind.
- Match the project name and path exactly, as strings after canonicalising the path.
- Then match the document path (PCB) or the sheet-instance path (schematic) exactly.
- Report each failure level with the list of what is open.

**Saved evidence.**
- Parse the saved document and index every addressable object by UUID/KIID and kind.
- For schematics, index objects per sheet-instance path. References come from the instance entry matching both the project name and the path.

**Selection read.**
- Read the documents, then the selection, then the documents again.
- If the two document reads differ → `stale_target`.
- Decode every item. If any type is unknown → `unsupported_capability`, and the read fails as a whole.

**Selection mutation.**
- Validate the inputs. Resolve every KIID in the saved index (a miss → `stale_target`).
- Read the "before" selection. Apply the command. Read the "after" selection.
- The expected "after" is:
  - `clear`: empty;
  - `add`: before ∪ set;
  - `remove`: before ∖ set;
  - `replace`: the set.
- Any difference → `readback_mismatch` with all three sets.

**Reference resolution.** A reference is accepted only if exactly one object in that document and sheet instance has it. Multiple → `ambiguous_target`. None → `not_found`.

## A-PRJ-09 Cross-probe linkage

**Link.** A footprint on the board stores the path of the schematic symbol that produced it: the sheet-instance UUID path followed by the symbol UUID.

**Schematic → PCB.**
- Build the expected path from `schematic_sheet_instance_path` plus the symbol UUID.
- Find the footprints whose stored path equals it:
  - exactly 1 → resolved;
  - 0 → `not_found` (`missing_link`);
  - more than 1 → `ambiguous_target`.

**PCB → schematic.**
- Split the footprint's path into the sheet path and the symbol UUID. A malformed path → `not_found` (`malformed_link`).
- Require the sheet path to equal the caller's instance path (`instance_mismatch` otherwise).
- Find the symbol UUID in `schematic_document_path`.

**Extra guard.** The source reference and the destination reference must agree. Otherwise `not_found` (`reference_mismatch`) with both shown.

**Live check.** Both documents must be in the open-document lists. The result never activates or selects anything.

## A-PRJ-10 Eagle import

**Board half.**
- Run `kicad-cli pcb import --format eagle` into a temporary sibling of the target with a 600 s budget, then rename it into place.

**Schematic half: converter selection.**
- Use kicad-cli schematic import when the capability probe reports it and the converter is `auto` or `kicad_cli`.
- Otherwise use OKM's own converter. Our approach, independently designed:
  1. **Parse** the Eagle XML. Collect libraries → symbols: graphics, pins with direction, length and visibility. Collect device sets → gates and per-device pin-to-pad maps. Collect parts, sheets → instances, nets → segments of wires, labels and junctions.
  2. **Symbols.** Emit one KiCad library symbol per (Eagle symbol, pin-to-pad map) combination. Name it `eagle_import:<library>_<symbol>[_<n>]`, using our own sanitising rule.
     - Pin types map from Eagle directions: input, output, bidirectional, open collector, passive, power input, power output, unconnected, tri-state.
     - Pin lengths map Eagle's point/short/middle/long to 0 / 2.54 / 5.08 / 7.62 mm.
     - A multi-gate device set becomes one multi-unit symbol.
     - Supply-library parts become power symbols with hidden `#PWR` references.
     - Frame device sets are skipped.
  3. **Sheets.** Each Eagle sheet becomes a KiCad child sheet file `<name>_<n>.kicad_sch`, referenced from a generated root sheet that holds one sheet symbol per page. A single-sheet design is written flat into the root.
  4. **Coordinates.** Eagle is Y-up and KiCad sheets are Y-down. Map sheet Y as (page height − Eagle Y) and snap to the 1.27 mm grid. Library-symbol graphics keep Y-up, as KiCad symbols are Y-up. Instance rotation is copied, and Eagle's mirror maps to KiCad's mirror about the Y axis.
  5. **Nets.**
     - Wires are copied segment by segment, with their endpoints snapped onto pin connection points within half a grid step.
     - Junctions are kept.
     - Eagle labels are placed on their net's nearest wire point.
     - A net present on more than one Eagle sheet gets a **global** label of its name on each sheet; other named nets get local labels.
     - Unnamed Eagle nets (`N$…`) get no label.
  6. **Clean-up.** Remove zero-length wires. Report wire ends that do not touch a pin, wire or label as `dangling_wires`. Do not delete them, since silent deletion hides conversion bugs.
  7. **Sizing.** Choose the smallest landscape ISO size from A4 to A0 that fits the content with a 15 mm margin, and centre the content.
- Write the library and the sheets. Add the library-table entry by merging. Write the `.kicad_pro` with the root UUID.

**Verification.**
- If `run_erc` is set, run `kicad-cli sch erc` in JSON format into a temporary directory and report totals by type.

**Expected results.**
- The netlist of the converted schematic connects the same (reference, pad) sets per net as the Eagle board's signals.
- No "label not connected" ERC errors.
- Mirrored and rotated parts keep their orientation.

## A-PRJ-11 Vendor board import

- Probe `kicad-cli pcb import --help` once per process to learn the accepted formats and whether report output is supported.
- Validate `format` against that list.
- Run the import into a temporary sibling with a 600 s budget. When `report` is not `none`, ask for a report file in a private temporary directory.
- On success:
  - read the detected format from the tool's output when present;
  - parse the board header and count footprints;
  - rename into place;
  - read the report: parse JSON, or keep text.
- On failure: report the exit code and stderr tail. Remove the temporary files.

---

## A-CFG-01 Load and validate a preference file

1. Path absent → `{source: defaults|absent}`.
2. Read the bytes. An I/O error → `invalid_configuration` (`unreadable:`).
3. Decode UTF-8 (a byte-order mark is tolerated) and parse JSON. Failure → `malformed_json:` with line and column.
4. The root is not an object → `not_an_object:`.
5. `schema_version` is greater than supported → `unsupported_schema_version:`. A missing `schema_version` is treated as 1.
6. Validate known keys against the C3 table: type, range, and `min_via_diameter_mm` > `min_via_drill_mm` when both are present in the merged view. A violation → `schema_violation:` with `field`.
7. Unknown keys → warnings.
8. Normalise `design_guidelines` string entries into objects, in memory only.

## A-CFG-02 Merge

- Start from the defaults. Deep-merge the user file, then the project file. Objects merge recursively; any other type replaces.
- `design_guidelines` is the exception: user list, then project list, each entry tagged with its scope.
- Record the origin of every leaf path for `origins`.
- Validate cross-field constraints on the merged result. A violation is a warning (`effective_constraint_violation`), not an error, because each file is valid on its own.

## A-CFG-03 Set by key path

1. Validate the path syntax.
2. Load the file (A-CFG-01). For JSON-level problems → refuse. Schema violations are tolerated at this stage.
3. If `expected_revision` is given, compare.
4. Walk the path, creating missing objects. Stop with `invalid_argument` at a non-object intermediate.
5. Set the leaf, or delete it when `unset` is true. Remove objects left empty only if this operation created them.
6. Validate the whole document. If it fails → `invalid_argument` with `field`. This is how a schema violation can be repaired by setting a valid value.
7. If the serialised result equals the current bytes → `changed: false` and no write.
8. Otherwise write atomically, re-read and return the read-back value.

## A-CFG-04 Guidelines

**Add.**
- Load the target file.
- Normalise the text: trim, and collapse internal runs of whitespace to one space.
- If an entry has equal normalised text → no-op.
- Otherwise assign an id:
  - the first 8 hex digits of a hash of the normalised text;
  - on collision with a different text, rehash with a counter.
- Set `added_at`, append, and write as in A-CFG-03.

**List.** Load both files. Filter by tag. Keep file order.

---

# Part 2. Schematic editing and wiring


Each algorithm states the goal, the approach, constraints, and what a caller observes. "(KiCad fact)" marks facts about KiCad's file format or behaviour that implementers should confirm against the `kicad-cli` oracles. IDs A-SCH-01 to A-SCH-29 are reserved for part A; part B continues from A-SCH-30.

## A-SCH-01 Safe schematic file mutation

Goal: never corrupt a schematic, never overwrite changes made by KiCad or another writer, and always report what is actually on disk.

1. Canonicalise the path and check it against the allowed roots.
2. Check for KiCad's editor lock file `~<file name>.lck` in the same directory (KiCad fact: Eeschema creates it while the document is open; KiCad 10 writes only user and host into it, so staleness cannot be proven). Any entry at that path, even an unreadable one, refuses the write with `not_permitted` (`file_open_in_kicad`). If KiCad is reachable over IPC and reports the schematic open, refuse the same way (owner ruling 2026-12-16; no override).
3. Take the cooperative exclusive lock for the canonical path (lock files under the user data directory, never in the project).
4. Read and parse the file; compute its revision (00-architecture §6). If `expected_revision` is given and differs, refuse with `conflict` / `revision_mismatch`.
5. Plan the change on the in-memory tree. All validation and safety checks (A-SCH-09) run on the plan. Any refusal ends here with nothing written.
6. Serialise: unchanged subtrees keep their original text where practical; changed subtrees use KiCad's layout; unknown tokens stay in place; the format version is not changed; the original line-ending style is kept.
7. Re-check the lock file. Write to a temporary sibling, flush, fsync, copy permissions, rename over the target, fsync the directory. On failure before the rename, remove the temporary file and fail with the underlying cause (nothing changed). On an error during or after the rename where the target state cannot be proven, fail with `outcome_uncertain` (`retry.safe: false`).
8. Re-read and parse. Compare the semantic content with the plan (items present by UUID, values as intended). A difference is `readback_mismatch`. Build the response from the readback; the response carries the new revision.

Dry runs stop after step 5 and return the plan with `outcome.source: dry_run_plan`.

## A-SCH-02 Multi-file write-ahead journal

Goal: changes spanning several files either all land or can be completed or diagnosed after a crash.

1. Plan every target file's new content (steps 1–5 of A-SCH-01 for each, holding all locks in canonical path order to avoid deadlock).
2. Write the journal `<project dir>/.okm/journal/<id>.json` (private permissions, atomic write): per target, the canonical path, the before-image (full content, or "must not exist") and the after-image.
3. For each target: verify it still equals its before-image (else abort: restore nothing, delete the journal, report `conflict`), then replace it atomically.
4. Verify every after-image, then delete the journal.
5. Recovery (startup or explicit, 02-behaviours): for each journal, if every target equals its before-image or its after-image, roll forward the remaining ones and delete the journal; if any target matches neither, leave everything and report the journal as divergent. A journal can be abandoned explicitly (renamed aside), never silently deleted.

## A-SCH-03 Library symbol resolution and embedding

Goal: every placed `lib_id` has one self-contained definition in `lib_symbols`, written the way Eeschema writes it.

1. Project directory: the owning project's directory (A-SCH-06); else the sheet's directory.
2. Resolve the library nickname: project `sym-lib-table`, then the global `sym-lib-table` (the user's KiCad config for the running major version), then the installed symbol directory. Expand `${KIPRJMOD}` and KiCad path variables (`KICAD10_SYMBOL_DIR`, `KICAD9_SYMBOL_DIR`, user-defined variables from KiCad's common settings), following `Table` rows that point at other tables (with a cycle guard). Accept `<lib>.kicad_sym` files and `<lib>.kicad_symdir` directories (one `<symbol>.kicad_sym` per symbol). This resolver is the same one the `libraries` domain uses.
3. Extract the top-level symbol whose name equals the symbol part exactly (sub-unit blocks `Name_<u>_<s>` never match).
4. Flatten `extends` recursively (parent possibly in a sibling file of a `.kicad_symdir`): start from the parent's items, replace parent properties by same-named child properties, add child-only properties, rename the parent's sub-units to the child's name, drop `extends`. A missing parent or a cycle is an error.
5. Rename the top-level block to `Library:Name`; sub-units keep short names.
6. If the sheet already has an entry with that name, reuse it; otherwise insert it at the end of `lib_symbols` (create the section if absent, after the header items).
7. Caches of resolved paths and parsed libraries are keyed by path plus modification time and size, and by the relevant environment variables; failed lookups are not cached.

Expected: placing two `Device:R` leaves exactly one `Device:R` definition; a derived symbol's embedded copy has no `extends` and contains the parent's pins.

## A-SCH-04 Pin transform and outward direction

Goal: exact sheet coordinates for pins, matching `kicad-cli` netlist positions.

(KiCad fact) Library symbols use +Y up; sheets +Y down. A pin's `(at x y a)` is the connection point; `a` points from that point toward the body.

1. Definition: the embedded entry whose name equals the instance `lib_id` exactly.
2. Pins considered: pins in sub-units whose unit number equals the placed unit, plus unit 0 (common) pins; body style as stored on the instance (default 1). Where one pin number occurs twice in the considered set, the longer pin wins.
3. Position: `(px, −py)`; rotate by the instance angle R counter-clockwise on screen, which in Y-down coordinates maps 90° as (x, y) → (y, −x) (equivalently, a standard mathematical rotation by −R); then mirror (`mirror x`: negate Y; `mirror y`: negate X); then add the instance origin. Order matters for 90°/270° symbols.
4. Outward direction: transform a unit vector along `a + 180°` (rotation and mirror, no translation) and express it as a screen angle (Y negated before atan2), snapped to 0, 90, 180 or 270. Adding the instance rotation to the library angle arithmetically is wrong because it ignores mirroring.
5. For a multi-unit part, each unit's pins use that unit's placement; common pins appear on every placed unit.

Expected: unrotated `Device:R` at (100.33, 49.53): pin 1 (100.33, 45.72) outward 90; pin 2 (100.33, 53.34) outward 270; length 1.27. `Device:C` rotated 90 at (139.7, 49.53): pins at (135.89, 49.53) outward 180 and (143.51, 49.53) outward 0.

## A-SCH-05 Grid and pin snapping

1. Grid snap: per axis, `round(v / 1.27) × 1.27`, then round to 4 decimals. Example: (100.1, 50) → (100.33, 49.53); (100.3, 50.9) → (100.33, 50.8).
2. Pin snap (wire and bus polyline end points, `connect_pins` point ends): collect every pin connection point on the sheet (A-SCH-04). If the nearest is within the tolerance (default 0.635 mm, Euclidean), use its exact coordinates; otherwise grid-snap. Ties: the lower reference then lower pin number, and warning `ambiguous_pin_snap`.
3. Inner polyline vertices only grid-snap.
4. Offsets (`dx`, `dy` of group moves) are rounded to multiples of 1.27 mm so on-grid items stay on grid.
5. Items not snapped (labels, junctions, no-connects, bus entries, text, rectangles, fields) are written exactly; labels more than 0.001 mm off grid and not on a pin or wire get warning `off_grid`.

## A-SCH-06 Hierarchy, project ownership and instance entries

1. Owning project: from the sheet's directory upward, at most three parents, the first directory containing `*.kicad_pro`. Candidate roots: the `.kicad_sch` named like each `.kicad_pro` there. The owner is the candidate whose sheet tree reaches the target sheet (by canonical path). None reaches it while a project exists → `no_unique_project_owner`. No project at all → the sheet is its own root, project name = stem.
2. Sheet tree walk: parse the root; for each `(sheet …)` block take the `Sheetfile` property (legacy `Sheet file` accepted), resolve relative to the parent file's directory, and recurse. A file reached through a chain that repeats a file is a cycle and is skipped with a warning. Each distinct chain of sheet-block UUIDs is one use; the instance path is `/<root uuid>/<block uuid>/…`; the root's own path is `/<root uuid>`.
3. Preflight for symbol-adding tools: the expected set of `(project, path)` for the target sheet is computed; for each existing placed symbol, its `instances` entries for the owning project must be exactly that set, each with a unit equal to the symbol's unit and a reference whose prefix equals the Reference field's prefix. Missing, extra, duplicate or foreign entries make the call `stale_target`, listing symbols and observed vs expected paths. Entries for other projects are ignored (a sheet may be shared between projects).
4. Writing entries for a new symbol: first path gets the requested reference. For each further path: if the reference ends in `?`, use it as is; else use the reference of another placed unit of the same part (same Reference field and `lib_id`) in that path if any; else the lowest free number for the prefix across every reference in every sheet of the project (Reference fields and all instance references), keeping a leading-zero style if the given reference used one.
5. Repair (used by annotation): a symbol lacking an entry for some use gets one copied from its first entry with path/reference/unit substituted; if it had no entry for any real use (placed while the sheet was unlinked), the first missing use keeps the stored reference and others get new numbers as in step 4. Existing entries are never changed by repair.

## A-SCH-07 Writing a placed instance

1. Origin grid-snapped (A-SCH-05). Rotation validated (0/90/180/270).
2. Fields from the embedded definition: Reference, Value, Footprint, Datasheet, Description and any other library fields marked to copy (KiCad copies all definition fields). Value overridden by `value`, Footprint by `footprint`. Datasheet `~` becomes empty. Extra caller `fields` are added hidden at the origin.
3. Field placement: A-SCH-15.
4. Attribute tokens: `exclude_from_sim no`, `in_bom yes`, `on_board yes`, `dnp no`; tokens introduced by the KiCad 10 format (for example `body_style`, `in_pos_files`) only when the file's format version admits them per the adapter table.
5. Pins: one `(pin "<number>" (uuid <new>))` per distinct pin number of the placed unit and unit 0, sorted as strings.
6. `instances` per A-SCH-06.
7. Insert the symbol after the last existing placed symbol (or, with none, before the first wire/label/junction item, or at the end of the root list). Order does not matter to KiCad; keeping symbols together keeps diffs readable.
8. Post-placement: pins landing strictly inside wires split them and get junctions (A-SCH-10); net merge check (A-SCH-09).

## A-SCH-08 Writer connectivity model (one sheet)

Goal: decide which items are electrically together on one sheet, for net safety and junction maintenance.

1. Nodes: wire and bus segment endpoints, pin connection points of placed units, power-symbol pins, label anchors (local, global, hierarchical), junctions, sheet pins, bus-entry ends, no-connect points.
2. Coordinates are compared in KiCad internal units (10 000 per mm), exact integers after rounding.
3. Unions: both ends of a wire segment; coincident points; a junction or a wire endpoint lying strictly inside a wire segment joins that segment; a label anchor lying on a wire segment (end or span) joins it. A pin point inside a wire span joins only if a junction is there (the server never leaves this state, A-SCH-10).
4. Names: each group's names are the texts of its labels and the values of global power symbols on it. Local labels of equal text on the same sheet join their groups; hierarchical labels likewise within the sheet; global labels and global power symbols by text across the project. Power symbols defined as local power (`power local`) join only within the sheet. `PWR_FLAG` symbols never contribute names.
5. Wires and buses are separate layers: a wire and a bus meet only through a bus entry; a bus's members come from its bus labels.
6. A group with no name is unnamed. A group with two different names is already a short (reported by part B analysis, not refused by writers unless the write creates it).

## A-SCH-09 Net safety check

Goal: no writer creates an electrical connection the caller did not ask for.

1. Compute groups (A-SCH-08) for the current sheet (`before`). For global names, include the set of names known project-wide only as names (other sheets are not re-analysed).
2. Apply the planned geometry to a copy and compute `after`.
3. For each `after` group, collect the `before` groups it absorbed and their names.
4. Net merge: if the absorbed names contain two different names, refuse `plan_blocked` `net_merge` with the names and a point where the merge happens. Exception: tools with `allow_net_merge: true`.
5. Unintended contact (connection helpers): the planned new geometry (stubs, routes, labels, entries) may touch only its declared targets: the anchor pin or point, the intended destination pin or label, the bus line for a bus entry. Every other node it touches is reported as `unintended_contact` with the item kind, UUID or reference/pin, point and net name. Crossing a wire without sharing a node is not contact.
6. Moves: the targets are the moved pins themselves; dragged geometry may touch only what it touched before.
7. Batch tools run the check over the whole plan, including interactions between planned items, and report all offenders.

## A-SCH-10 Junction maintenance and wire splitting

(KiCad fact) Eeschema breaks a wire segment where another wire ends on it or where a pin is placed on it, and draws a junction where three or more connections meet. A junction placed mid-span on a wire connects it.

1. Split: for each new connection point P (new wire endpoint, new pin point, new junction, new bus-entry end) lying strictly inside an existing axis-aligned or diagonal segment (distance ≤ 1 internal unit, not at its ends), replace the segment by two segments meeting at P, keeping stroke and creating one new UUID (the original UUID stays on the first half).
2. Arms at a point: wire endpoints there + pin points there + bus-entry ends there + 2 × segments passing strictly through it (only in legacy files).
3. Required junction: arms ≥ 3 and at least one wire involved.
4. Affected points: endpoints of added, removed, moved or split segments, old and new pin points of placed, moved, replaced or deleted units, and points of added or removed junctions.
5. At each affected point: add a junction if required and absent (diameter 0, colour default, new UUID); remove a junction if not required and it was not explicitly requested by this call.
6. Report added and removed junction points and the split count.

Expected: a vertical wire ending on the middle of a horizontal wire leaves three segments meeting at one point with one junction; deleting the vertical wire removes the junction (the two horizontal halves remain, which KiCad treats as one connected run).

## A-SCH-11 Stub direction and label orientation

1. `auto` with a pin anchor: the pin's outward direction (A-SCH-04). With a point anchor: the outward directions of pins at that point; exactly one distinct → use it; none or disagreeing → `right`.
2. Explicit directions are used as given; up is −Y.
3. Stub end = anchor + direction × `stub_length` (4-decimal rounding). With length 0 the item sits on the anchor.
4. `connect_to_net` `auto`: if the outward stub fails the contact check (A-SCH-09), try the two perpendicular directions (counter-clockwise first); never the inward one. If none is clean, `plan_blocked`. Explicit directions are not retried.
5. Single label (`connect_to_net`): rotation keeps text horizontal: 180 when the stub points west, else 0 (vertical stubs keep horizontal text, as in KiCad's own example designs).
6. Batch labels on pins (`batch_connect_to_net`, `stub_length` 0 or a stub): rotation equals the outward direction so text reads away from the body; justification left for 0/90 and right for 180/270.
7. Power symbols are placed with their pin on the stub end and rotated so the symbol body points away from the stub: GND-style symbols (pin at top of body) rotate to the stub direction; supply-style symbols (pin at bottom) likewise; the rule is "body continues in the stub direction".

## A-SCH-12 Choosing the net item kind (`label_type: auto`)

1. If any sheet of the project has a global label with this exact text (parsed, escape-aware): global label.
2. Else, if any sheet has a placed global power symbol (definition has the power flag and is not local power) whose Value equals the net: a power symbol of the same `lib_id` (definition copied from that sheet's cache if this sheet lacks it).
3. Else if the net matches a symbol name in the `power` library exactly and the name looks like a supply (A-SCH-21 heuristic): power symbol `power:<net>`.
4. Else: local net label.
5. The resolved kind is returned. Explicit kinds bypass this.

## A-SCH-13 Pin-to-pin routing

1. Ends: pin connection points (A-SCH-04) or grid-snapped points (pin-snapped when within tolerance).
2. Candidates in order (`auto`): straight segment if the ends share X or Y; L with the horizontal leg first (from the first end along its Y to the second end's X, then vertical); L with the vertical leg first.
3. A candidate is clean when the net-safety check (A-SCH-09) finds no unintended contact and no net merge; intermediate corner points must not land on any existing node.
4. Use the first clean candidate; with `route` fixed, only that shape. None clean → `plan_blocked` listing, per candidate, the items touched.
5. A route ending strictly inside an existing wire belonging to the target's group is allowed (it splits and junctions per A-SCH-10).

## A-SCH-14 Dragging wiring on move and rotate; group moves

1. For each affected unit, compute old and new points of its pins (A-SCH-04). Deduplicate coincident old points.
2. Snapshot all wire segments.
3. `drag`: at each old pin point (exact internal-unit match), move to the new point: wire endpoints, labels, no-connect flags and junctions. `detach`: move only no-connect flags; record every wire end and label left behind in `detached`.
4. Remove segments that become zero-length.
5. Straighten (drag only, up to 8 passes until stable): a segment that was horizontal or vertical, is now diagonal, and had exactly one end dragged: move its free end so the segment regains its orientation (horizontal keeps the free end's X and takes the dragged end's Y; vertical the reverse). Everything at the free end moves with it. The free end is not moved (segment reported "left diagonal" with the reason) when it holds a junction, a pin of a stationary symbol, a moved pin's new point, or three or more wire ends.
6. Bridges (move, drag): where a moved pin touched a stationary pin directly, add a wire from the old point to the new one unless the new point also touches a stationary pin.
7. Update the symbol: move sets `at` and shifts every field position by the same delta; rotate sets the angle and mirror and transforms fields (A-SCH-15).
8. Group moves (`batch_move_schematic_components`, `move_schematic_region`): the moved set is the selected units (plus, for region `include: all`, items wholly inside the box). An item is internal when all of its connections lie on moved pins or other internal items; internal items translate rigidly. Then steps 3–6 apply to connections between the moved set and stationary items.
9. Run A-SCH-10 on affected points and A-SCH-09 (targets: moved pins; dragged geometry may touch only what it touched before).

## A-SCH-15 Field text placement

1. Placement: each definition field offset (library frame, Y up) is flipped to Y down, rotated and mirrored like pins, then added to the origin. Text angle: the library text angle plus the instance rotation, reduced so text stays readable (0 or 90). Reference and Value keep the definition's visibility (power symbols hide Reference); Footprint, Datasheet and Description are hidden. Fallback when the definition has no position: Reference (2.032, 0), Value (0, 2.54) relative to the origin.
2. Move: fields translate with the body.
3. Rotate: fields' offsets from the origin are transformed by the change of rotation/mirror, i.e. they keep their position in the body frame; text angles stay readable.
4. Created custom fields: hidden, at the unit origin, 1.27 mm.

## A-SCH-16 Annotation

Goal: KiCad's Annotate with default options ("keep existing", sort by X position, first free number).

1. Determine scope sheets (one sheet, or every sheet reachable from the root) and the project. Repair missing per-use entries (A-SCH-06 step 5).
2. Reserved numbers per prefix: every number used by any reference in any sheet of the project (Reference fields and instance references), except those being renumbered (`reannotate`, duplicates when resolving).
3. Prefix: the reference without trailing `?` and digits. A bare `?` gets the definition's reference prefix.
4. Candidates: per sheet instance (path order: depth-first, file order), symbols whose reference for that path ends in `?`, plus `reannotate` targets (treated as `<prefix>?`). Order: ascending X, then ascending Y, then unit.
5. Packages: units with the same `lib_id`, same Value and distinct unit numbers in the same path, unannotated in this pass, are grouped greedily in order (the first unit opens a package; later units with a free unit slot join the earliest open package). A group shares one number. Where grouping is ambiguous (e.g. same unit number twice with no free package), those symbols are reported `unresolved` with reason, not guessed.
6. Number: lowest positive integer not reserved for the prefix; reserve it. Power and flag symbols (`#` prefixes) are written as prefix + `0` + number.
7. Duplicates: distinct parts (not units of one package: different `lib_id` or value, or the same unit number) sharing an annotated designator in the same project. Reported in `duplicates_before`; left unresolved unless `resolve_duplicates`, in which case the occurrence with the smallest X keeps it and the others get first free numbers. A shared designator that could be one package is never renumbered.
8. Write each path's instance reference; set the Reference field to the reference of the first path. Read back and derive every count from the readback.

## A-SCH-17 Power-reference allocation

1. Collect every reference in the project (A-SCH-06 walk): Reference fields and all instance references.
2. For prefix `#PWR` (or `#FLG` for `PWR_FLAG`), take the smallest positive integer n whose `prefix + n` is unused, comparing numbers as integers (leading zeros ignored).
3. Write as prefix + `0` + n (`#PWR01`, `#PWR09`, `#PWR010`).
4. Within one call, allocated numbers are reserved before the next allocation, so a batch gets distinct consecutive numbers.

## A-SCH-18 Pin stability for symbol replacement and remapping

1. For each unit, compute old pin points from the old definition and new pin points from the new definition (same unit number; `unit` override if given), using the instance transform.
2. A pin is connected when its old point belongs to a group containing anything besides that pin (A-SCH-08), or carries a no-connect.
3. Refuse (`plan_blocked`) when: a placed unit number does not exist in the new definition (`unit_missing`); a connected pin's number is missing in the new definition or its point changes (`connected_pin_moved`, unless `allow_pin_moves`); a no-connect pin is missing, renumbered or duplicated (`no_connect_unmappable`; never overridable); the new pin points touch other nets (`net_merge`).
4. Unconnected pins may move or vanish; they are listed in `pin_changes`.
5. With `allow_pin_moves`, connections at moved points stay where they were and are reported in `broken_connections`.

## A-SCH-19 Refreshing embedded definitions

1. Targets per sheet: names of `lib_symbols` entries ∪ `lib_id`s of placed instances, filtered by `library`, `lib_ids`, `references`.
2. For each target: resolve and flatten (A-SCH-03). Unresolvable → `unresolved` (not an error). Normalise to the cache layout (top-level name `Library:Name`, power marker form of the file's version).
3. Compare structurally with the cached entry (token trees, ignoring whitespace and float formatting beyond 4 decimals): equal → unchanged; absent → inject; different → candidate update.
4. For a candidate update, compute the pin points of every placed unit using it under the old and new definition; a used pin that moves or disappears puts the definition into `pins_moved` and it is skipped unless `allow_pin_moves`.
5. The plan revision hashes the targets' current revisions plus the planned replacements. Apply re-plans and compares; any difference is `stale_target`.
6. Write changed sheets only; multi-sheet writes use the journal (A-SCH-02).

## A-SCH-20 Remapping instance lib_ids

1. Candidates: placed symbols (outside `lib_symbols`) whose `lib_id` is a key of `mapping` and, if `source_library` is set, whose library part equals it.
2. New `lib_id` = mapped value. With `mirror_suffix_rotation`, an old symbol name ending `__m<angle>` (angle in 0/90/180/270, optionally followed by `_<digits>`) adds that angle to the instance rotation mod 360.
3. With `embed_definitions`, resolve each new `lib_id` (A-SCH-03) and run pin stability (A-SCH-18) using the old cached definition, if present, as the old geometry; without a cached old definition the pin check is skipped with warning `old_definition_missing`.
4. Report replaced instances and the count of instances still in `source_library`.

## A-SCH-21 Batch net labelling plan

1. Resolve every pin against the unchanged file (A-SCH-04), with the single-pin fallback. Collect errors; any error fails the call (atomic).
2. `replace`: for each requested pin, the cleared points are the pin point and (with a stub) the stub end. Existing two-point wires running from a requested pin directly to a label are scheduled for removal unless their far end is on another pin or the label is global/hierarchical (kept; warning `pin_on_two_nets` if its name differs from the requested net). Local labels at cleared points, and global/hierarchical labels there with the same net, are scheduled for removal.
3. For each item in order: compute outward direction o; stub end = pin + o × length. Deduplicate identical (net, point) items. With `reuse_facing_labels` and a local label type: look for an existing or already planned local label with the same text whose rotation is o + 180, lying ahead of the pin on its axis (≤ 0.01 mm off axis) within 14 mm and not at a cleared point; if found, plan a wire from the pin to it instead of a label.
4. Otherwise plan the item (label, global label with shape, hierarchical label, or power symbol by A-SCH-12) at the pin or stub end, plus the stub wire. Rotation per A-SCH-11 step 6.
5. Run A-SCH-09 on the whole plan (removals applied first), then write once. Identical wires already present are not duplicated.
6. Supply-flag warning: a net name is supply-like when (after dropping any hierarchical path prefix and upper-casing) it begins with a ground or supply stem (GND, AGND, DGND, PGND, VCC, VDD, AVCC), equals a supply word (VIN, VBUS, VBAT, PWR, POWER, optionally followed by digits), or has a voltage form (optional sign, digits, `V`, optional digits, e.g. `+5V`, `3V3`, `-12V`, `+12V_IN`), and none of its later underscore-separated parts is a signal word (for example SENSE, EN, PG, FB, ADC, CTRL, FAULT, ALERT). A supply-like net touched by the call with no `PWR_FLAG` on this sheet connected to it (through wires, labels of that name, or a power symbol of that name) gets one warning listing such nets, explaining that a flag belongs only where the supply enters the design.

## A-SCH-22 Bus fan-out geometry and bus entries

1. Bus entry: wire-side point W; bus-side point = W + (±2.54, ±2.54) with signs from the direction (`down` = +Y, `right` = +X). Written as an entry with size (2.54, 2.54) signed accordingly.
2. Horizontal bus at `bus_y`: for a pin above the bus (pin y < bus_y), the stub runs vertically from the pin down to `bus_y − 2.54`, then an entry from there to the bus line, offset +2.54 in X (`down_right`); below the bus, mirror vertically. Vertical bus at `bus_x`: analogous with axes swapped. The pin's outward direction must point toward the bus; otherwise the item fails (`pin_not_facing_bus`).
3. A local label naming the bus member is placed on each pin's connection point, rotation per A-SCH-11 step 6.
4. Net safety: stubs, entries and labels may touch only their pin and the bus line.

## A-SCH-23 Template application

1. Load the template; validate `net_mappings` keys against the template's nets (unknown key → `invalid_argument`).
2. Preflight the sheet (A-SCH-06) and resolve every `lib_id` (A-SCH-03) before planning any write.
3. Numbering: for each reference prefix, the starting number is `ref_start` if given, else one above the highest number used by that prefix anywhere in the project; numbers already used are skipped.
4. Expand each component by `quantity`; assign references; positions (x, y + i × spacing), snapped; rotation 0; unit 1; value from the template; footprint from the template, else the library.
5. Map each connection's `from` component id to the assigned reference; map its net through `net_mappings` (recording `mapped_from`).
6. With `connect`, add a `batch_connect_to_net` plan (stub 0, `label_type` auto) for every connection, against the planned placement; run A-SCH-09 on the whole plan.
7. One atomic write; readback must contain every placed UUID and reference.

## A-SCH-24 Reference/Value auto-positioning (batch placement)

Approach: use pin geometry as a cheap body proxy.
- Two pins: if they are farther apart vertically than horizontally (vertical part), Reference 2.54 mm left of the origin and Value 2.54 mm right, same Y, left/right justified away from the body; otherwise Reference 2.54 mm above and Value 2.54 mm below the origin, centred.
- More than two pins: Reference 2.54 mm above the topmost pin and Value 2.54 mm below the bottommost, at the origin X.
- No pins: 2.54 mm above and below the origin.
- Text angle 0; visibility unchanged; power symbols skipped.
- Body box for reporting: transformed graphics and pins; without graphics, pin extents ± 1.27 mm; without pins, origin ± 2.54 mm.

## A-SCH-25 Passthrough pin mapping

1. List source and target pins (all placed units).
2. Order source pins: numeric pin numbers ascending, then non-numeric ones sorted as text.
3. Net per pin: `<prefix>_<n + offset>` for numeric pins, `<prefix>_<pin>` otherwise.
4. For each source pin with a same-numbered target pin, plan `connect_to_net` items on both (stub, direction, label kind as given). Source pins without a target counterpart go to `unmatched_pins`. Pins already on the intended net are reported `already_connected`.
5. Net safety over the whole plan; one write.

## A-SCH-26 Label move attachment check

1. A label is attached when its anchor is on a pin point, a wire end or a wire span, a sheet pin, or a bus (for bus labels).
2. For each label to move: compute the new anchor. If the label was attached and the new anchor touches none of those, refuse `label_detached` unless `allow_detach`.
3. Run A-SCH-09 for the new anchors (a label landing on a differently named group is a net merge).
4. Rotation changes recompute justification (A-SCH-11 step 6).

---

# Part 3. Schematic analysis, layout, hierarchy, variants


IDs A-SCH-51..71 are reserved for this part so they do not collide with part A. Statements marked "(KiCad fact)" describe KiCad behaviour and must be confirmed against KiCad 10 with the `kicad-cli` oracles before implementation; scenarios that check them are named.

## A-SCH-51. Sheet connectivity graph (one file)

Goal: answer "what is electrically joined on this sheet, and what is it called" from the saved file, without kicad-cli. Used by every per-sheet analysis tool and by the connectivity guard of the `sch_layout` writers.

- **Coordinates.** All points are converted to KiCad schematic internal units (1 IU = 0.0001 mm) by rounding. Two points coincide when their IU values are equal. No other tolerance enters the electrical rules; tool-level tolerances only affect what is reported as "near".
- **Connection points.** Wire ends; junctions; label anchors (local, global, hierarchical); pin connection points of placed symbols (only pins of the placed unit plus the shared unit-0 pins; see part A pin transform); sheet-pin positions; bus-entry ends (both ends: `at` and `at + size`); no-connect positions.
- **Joining rules.**
  1. The two ends of a wire are joined.
  2. Coinciding connection points are joined.
  3. A connection point lying strictly inside a wire's span (collinear, between the ends) joins that wire only when a junction sits at that exact point (KiCad fact; checked by SC-SCH-506). This applies to wire ends forming a T and to pins on a wire interior. A T without a junction is reported (`t_without_junction`, `has_junction:false`) but not joined.
  4. Labels: local labels with identical text join within the sheet; global labels and power symbols with identical name join (within the sheet for this graph; across sheets in A-SCH-52); hierarchical labels join same-text hierarchical labels within the sheet.
  5. Buses and bus entries carry no direct electrical join for wires; bus membership is by label name and is outside these tools.
  6. No-connect points join nothing; they only mark a point as intentionally open.
- **Power symbols (KiCad fact).** A placed symbol names a net when its embedded definition carries the power flag and its pin is a power-input pin; the net name is the symbol's Value field. A power-flag symbol with a power-output pin (PWR_FLAG) names no net and its pin is not counted as a pin anywhere. Check with the netlist oracle (SC-SCH-503).
- **Implementation.** A disjoint-set over connection points built in one pass: index points by IU key; join wire ends; for each point, look up wires whose span contains it (spatial index by axis for horizontal/vertical wires, general collinearity test for diagonal ones) and join only if a junction is present; then join by label name.
- **Group name.** The text of the naming items in the group, with priority power symbol > global label > hierarchical label > local label; ties broken by alphabetical order. A group with no naming item has name `null` (sheet level). Two or more different texts in one group is a short (A-SCH-56).
- **Expected:** a resistor pin wired to a label `VCC` and a power symbol `+3V3` on the same wire gives one group named `+3V3` (power priority) and a short `["+3V3","VCC"]`.

## A-SCH-52. Hierarchical connectivity trace (fallback and `scope: hierarchy`)

Goal: a design-wide connectivity answer when kicad-cli is unavailable or not requested, consistent with KiCad's rules.

- Build A-SCH-51 graphs per sheet file once; instantiate each graph per sheet instance path (A-SCH-54), since references differ per instance.
- Join across instances: a sheet pin on a box in the parent instance joins the child instance's hierarchical labels with the same text; global labels and power nets join design-wide by name; local labels never leave their instance.
- Net names (KiCad fact; mirror the netlist): a net named by a global label or power symbol takes that name without a path; a net named by a local or hierarchical label takes `<instance path of sheet names>/<label>` (root sheet: `/<label>`); when several candidate names exist, the highest-priority driver wins (power > global > hierarchical/local, with a parent-side name preferred over a child hierarchical label). Unnamed nets get a generated name built from one member pin (`Net-(<ref>-Pad<pin>)` style) and `named:false`; single-pin unconnected nets get `null`.
- Cycles in the sheet tree are cut (the repeated edge is skipped and a warning emitted).
- Results produced this way carry `connectivity_source: "file_trace"`.

## A-SCH-53. Netlist-backed net queries and net-name resolution

Goal: one source of truth for design-wide net membership.

- **Source selection.** `connectivity_source: auto` uses `netlist` when kicad-cli is available and the sheet belongs to a project root; otherwise `file_trace` (A-SCH-52) with warning `netlist_unavailable` or `no_project_root`. `netlist` forces kicad-cli (failure is an error); `file_trace` forces our tracer.
- **Export.** Run `kicad-cli sch export netlist --format kicadsexpr` on the root schematic into a private temp directory. Parse components (reference, value, footprint, lib id, sheet path, properties) and nets (name, nodes: reference, pin number, pin function/name, pin type).
- **Cache.** Key: the set of (path, revision) of every file in the hierarchy plus kicad-cli version. Reuse while unchanged; the cache is process-local and never affects correctness (stateless).
- **Pin coordinates.** Not in the netlist; computed from the file geometry of the pin's own sheet (part A pin transform). Omitted when the embedded definition is missing.
- **Name resolution for a `net` argument.** Exact match on a full net name wins. Otherwise collect the nets whose naming items (labels, power symbols) carry that text, or whose full name ends in `/<text>`. One → resolved; several → `ambiguous_target` with full names; none → `not_found` with up to 5 candidates ranked by edit distance.
- **Unconnected pins.** KiCad names nets of lone pins `unconnected-(…)`; such pins are reported with `net: null`. Hidden power pins are reported on the net KiCad assigns.
- **`scope: file`.** Filter the design-wide result to items whose sheet file is the given schematic; names stay design-wide.
- **Agreement rule.** Every tool reporting net membership uses this procedure, so `get_net_connections`, `get_net_components`, `get_pin_connections`, `get_component_nets`, `find_single_pin_nets`, `list_schematic_nets(include_pins)` and `get_netlist_summary` agree for one set of file revisions.
- **Expected:** on a two-sheet design where a child hierarchical label `EN` meets a parent wire labelled `ENABLE`, `get_net_connections(net="EN")` resolves to the parent-chosen full name and lists pins from both sheets.

## A-SCH-54. Root discovery and sheet instance paths

- The root of a sheet: look in the sheet's directory and up to three parent directories for a `.kicad_pro`; the root schematic is the `.kicad_sch` with the same stem. If it does not reach the sheet through its sheet tree, search other schematics in that directory that have `sheet_instances` and are not referenced as a child; the first whose tree reaches the sheet wins. No root: the sheet is its own root, instance path `/<own uuid>`, project name = its stem.
- Instance paths: `/<root uuid>` for the root; `/<root uuid>/<box uuid>/…` for each chain of sheet-box UUIDs from the root to the sheet. A sheet reachable twice has two paths. Enumeration follows file order of boxes; cycles are skipped.
- Shared with part A (instance entries on placement). If part A defines the same rule, part A's text governs and this section is a pointer.

## A-SCH-55. Orphans and connection validation

Rules over the A-SCH-51 graph of one sheet:

- **Dangling wire end:** a wire end whose point has no other connection point except the wire's own other end — no other wire end, pin, label, sheet pin, bus-entry end, junction-backed span contact, or no-connect. A wire end on another wire's span without a junction is dangling and is also reported as `t_without_junction` (matches KiCad's connectivity).
- **Floating label:** a label whose anchor coincides with no wire end, no wire span, no pin, no sheet pin and no bus-entry end.
- **Label without pins:** a local label whose group (after same-text local joins on the sheet) contains no component pin and no sheet pin. Global/hierarchical labels and power symbols are exempt because other sheets may supply the pins.
- **Unconnected pin:** a pin of a connectable type with nothing at its point (wire end, label, other pin, sheet pin, junction-backed span) and no no-connect flag; pins of type `no_connect` and invisible power-input pins are exempt. Power symbols whose pin touches nothing are reported with `power_symbol: true`.
- **Near target:** for a dangling end or unconnected pin, the nearest candidate (pin, label anchor, wire end, sheet pin) within `near_miss_radius` but farther than 0 IU.
- `validate_component_connections` uses the unconnected-pin rule but excludes power symbols and refuses when any requested symbol's geometry is unresolved.

## A-SCH-56. Shorts and single-pin nets

- **Shorts (file scope):** an A-SCH-51 group whose naming items carry two or more different texts among local labels, global labels and power symbols, or two different hierarchical label texts. `joined_by` is `wire` when the names meet through drawn connections, `name` when only label-name joins connect them, `both` otherwise.
- **Shorts (hierarchy scope):** run A-SCH-52 and report nets carrying two different global/power names, or two different local/hierarchical names inside one instance. A parent net name that differs from the child hierarchical label text is not a short.
- **Single-pin nets:** count component pins per net (A-SCH-53 source; power-symbol and PWR_FLAG pins excluded). Report named nets with 0 or 1 pins; with `include_unnamed`, also unnamed nets with exactly one pin and at least one wire. In `file_trace` with `schematic_scope: file`, a sheet pin counts as a pin (the child is not inspected) and `cross_sheet_unverified` is true when the group has a global/hierarchical label, power symbol or sheet pin.

## A-SCH-57. Near-miss repair (`fix_connectivity`)

- Candidate targets: pin connection points, label anchors, other wire ends, sheet pins.
- For each dangling wire end (A-SCH-55), collect distinct targets with 0 < distance ≤ `snap_tolerance`, excluding the wire's own other end. One target → planned move; more than one → the whole call fails with `ambiguous_target` listing all ambiguous ends.
- Safety: simulate all planned moves, rebuild A-SCH-51, and refuse with `plan_blocked` when a move would join two groups carrying different names.
- `plan_revision`: hash of (file revision, sorted planned moves, tolerance). Apply only with the matching revision; recompute and compare before writing.
- After moving, re-evaluate junctions at the moved points (part A junction rules).

## A-SCH-58. Symbol envelopes and overlap detection

- **Envelope:** for each placed unit, transform the embedded definition's drawing primitives (rectangles, polylines, circles as their bounding square, arcs by their sampled points, Bézier control points) of the unit plus unit 0, and pin lines (from connection point to body end), by rotation then mirror then translation. Text is excluded. Units without an embedded definition are "unresolved".
- **Component overlap:** two resolved envelopes collide when they overlap with positive depth on both axes (> 1 IU); touching edges and touching pin tips are normal. Unresolved units fall back to origin distance < `tolerance`, labelled `origin_fallback`. Both power symbols → `power: true`.
- **Label overlap:** any two labels (all kinds including hierarchical) whose anchors are within `tolerance`; `same_net` tells whether the texts are equal.
- **Wire overlap:** two non-zero-length wires that are parallel (|cross product| ≤ tolerance × longer length), whose second lies within `tolerance` of the first's line, and whose projections overlap for a positive length. Sharing only an end point does not count.
- **Region inclusion (layout reads):** components by envelope intersection (origin when unresolved); wires when an end is inside or the segment crosses the rectangle; labels, junctions, no-connects by anchor; sheets by box intersection. Bounds inclusive.

## A-SCH-59. Wires through bodies and pins on wire interiors

- **Through body:** for each non-power symbol with a resolved envelope, shrink the envelope by 0.5 mm per side. A wire is a candidate if its segment intersects the shrunk box. If exactly one end of the wire is on one of the symbol's pins, ignore it when the wire leaves along the pin's outward direction (direction cosine > 0.999), or when trimming 0.2 mm (or half its length if shorter) off that end makes it miss the box. Remaining candidates are crossings.
- **Pin on wire interior:** every pin (power symbols included) whose connection point lies strictly inside a wire span with no junction there. Other items at the point do not change the result.

## A-SCH-60. Text model and legibility

- **Text metrics (shared by legibility, autoplace and declutter):** character advance 0.95 × font size (empty string = one character); line height 1.2 × size; global and hierarchical labels add 1.5 × size for the flag outline. KiCad markup (`~{}`, `^{}`, `_{}`, nested) is reduced to its inner text and `{slash}`-style escapes decoded before measuring. Using one model everywhere removes the disagreements seen in the reference.
- **Page:** from the paper token (named sizes landscape, `User` explicit, `portrait` swaps); frame inset 10 mm; title block from (W−120, H−44) to (W−10, H−10). No paper token → A4.
- **Items:** symbol bodies from the drawn primitives (A-SCH-58) as segments, kept with and without pin lines (a line ending on a pin connection point counts as a pin line); visible non-empty fields laid out at the field anchor with stored angle and justification in the symbol frame, then transformed; fields stored at 180° flagged upside down; local labels drawn beside the wire (above when horizontal, left when vertical, 0.2 × size gap); global/hierarchical labels centred on the anchor with the flag; free text with longest-line width and (lines − 1) × 1.35 × size + size height, angle modulo 180; wires.
- **Checks:** on title block (box intersects it); outside frame (any part beyond the frame); text over text (boxes overlap with 0.15 mm pad, fields of one symbol included); text over body — shrink text by 0.3 mm; own symbol: only when a drawn line crosses the interior (`field_over_own_body`); other symbol: a line (pin lines included) crosses the interior, or the text centre is inside that symbol's core box; text over wire (a horizontal or vertical wire crosses the shrunk interior; a label's own wire only touches the edge); body over body (drawn lines cross, or one body box lies wholly inside the other).
- Problems are ordered by kind as listed, truncated to `max_problems`; counts complete.

## A-SCH-61. Off-grid lint and in-place snapping

- **Scan:** walk the parsed tree; never inside `lib_symbols` or inside field (`property`) nodes. Collect: wire and bus points; symbol origins; label anchors (all kinds); junctions; no-connects; bus-entry `at`; sheet box origin and size end; sheet pin positions.
- **Measure:** offset = max(|x − round(x/g)·g|, |y − round(y/g)·g|) with the snapped value rounded to 6 decimals; ≤ 0.0001 mm is on grid; > `max_auto_offset` is `needs_human`.
- **Why small offsets are safe:** points meant to coincide that are each less than half a grid step off round to the same node; a symbol off by δ has its pins off by the same δ, so pins and the wire ends on them round consistently.
- **Fix:** replace only the numeric tokens of fixed items, from the end of the file backwards, numbers written with up to 4 decimals and no trailing zeros; for a snapped symbol, translate its field positions by the same delta. Before writing, re-parse and compare A-SCH-51 connectivity with the original (pins of every symbol included); any difference → `plan_blocked`, nothing written. Atomic write.

## A-SCH-62. Field angle and justification conversion

A field's stored angle and justification are relative to the symbol's own frame; KiCad renders the text so it never appears upside down.

- Drawn → stored: if the symbol is mirrored (either axis), negate the drawn angle; subtract the symbol rotation; reduce modulo 180 (180 → 0).
- Stored → drawn: add the symbol rotation, reduce modulo 180, negate modulo 180 if mirrored.
- Effective justification: rotate the stored text axes by stored angle + symbol rotation, apply mirror (mirror about y flips x, about x flips y); if the along-text axis points opposite to the upright axis of the drawn angle, swap left/right; if the across-text axis is opposite, swap top/bottom; centre stays centre. To set a requested drawn justification, invert this mapping.
- Position: field positions are absolute sheet coordinates in the file; write them as given.

## A-SCH-63. Field placement (`autoplace_schematic_fields`)

- **`library` mode:** for each field, take its anchor (position, angle, justification) from the embedded definition and transform it through the instance rotation/mirror around the symbol origin; fields without an anchor are listed in `no_library_anchor`.
- **`auto` mode:**
  1. For every placed unit on the sheet (all are obstacles): pin points; body box = envelope (A-SCH-58) or pin extent ± 1.27 mm when unresolved, ± 2.54 mm around the origin when pinless; extended box = body box ∪ boxes of labels whose anchor coincides (≤ 0.6 mm) with one of its pins.
  2. For each target unit (skipping power symbols and flags), side order: two-pin parts whose pins are further apart vertically than horizontally try right, left, above, below; others try above, below, right, left.
  3. Candidates (text metrics from A-SCH-60): above — first field centred on the symbol's x, at half a line height plus `clearance` above the extended box, snapped to 1.27 mm; further fields one line height further out. Below mirrored. Right/left — fields start `clearance` beyond the box edge, first field on the symbol's y (snapped), further fields one line lower.
  4. Accept the first side whose field boxes miss every other extended box (0.3 mm margin) and every field already placed (0.2 mm margin). None free: use the first side and list under `failed`.
  5. Write with drawn angle 0; visibility unchanged unless `keep_visibility` is false.
- Then run the connectivity guard (fields cannot change connectivity; the guard is cheap and protects against editing mistakes).

## A-SCH-64. Label declutter

- Inputs: all labels (local, global, hierarchical) with anchor, angle, text; obstacles = envelopes of the selected symbols.
- Label box per angle: text runs from the anchor +x at 0°, up at 90°, −x at 180°, down at 270°; length = text width (A-SCH-60, including flag allowance) + 1 mm; thickness one text height centred on the anchor.
- Score = number of overlapping (label, label) and (label, obstacle) pairs with `margin`.
- Greedy: sort labels by current collision count descending; for each still-colliding label try the four angles and keep the one with fewest collisions (ties: current angle, then horizontal); update its working angle immediately.
- Proposals are recorded by label UUID. Apply sets angle and horizontal justification (`right` for 180 and 270, else `left`; vertical justification kept; inserted if absent) on exactly those labels. `plan_revision` = hash of (file revision, margin, obstacle set, proposals).

## A-SCH-65. Cosmetic lint

- **hide_pin_names:** for each embedded symbol (header only, before unit sub-symbols) in scope whose every pin name is empty, `~`, or equal to its pin number, ensure the pin-names directive is hidden: add the hide flag to an existing directive that does not mention hide; insert a directive with offset 1.016 and hide when absent. An explicit "hide no" is a user choice and is left alone. Idempotent.
- **orient_labels:** map each pin connection point (IU) to its outward screen direction (pins within 1° of a quadrant only). For each label at such a point set angle and justification so the text continues in the pin's outward direction, away from the body: outward right → angle 0, justify left; outward left → angle 180, justify right; outward up → angle 90, justify left; outward down → angle 270, justify right. (The reference expressed the same table in terms of the pin's library direction, which points towards the body; the two are equivalent. Confirm the justification tokens against a KiCad-drawn label: SC-SCH-524.) Labels not on a pin are counted and left untouched.

## A-SCH-66. Rendering

- **Export:** `kicad-cli sch export svg` into a private temp directory. If the sheet belongs to a project and is not the root, export from the root and pick the page for the requested sheet instance (by kicad-cli's per-sheet output naming, or its page-selection option where the probe finds one); `sheet_instance_path` chooses among several uses; default is the first instance in hierarchy order. If the page cannot be identified, render the file standalone and warn `rendered_standalone`. Options: monochrome, theme, no background when `transparent`.
- **Crop:** when `region` is given, verify the SVG's outer width/height are in mm and its viewBox spans the page; then set the viewBox to the region (offset by the viewBox origin) and the size to the target pixel size. If the units check fails, rasterise the whole page and crop pixels (warning `crop_by_pixels`).
- **Rasterise:** in-process with a pinned SVG rasteriser whose licence is Apache-2.0 compatible (AGPL MuPDF bindings and LGPL cairo bindings are not permitted; external programs are not used). No system fonts are loaded: KiCad draws schematic text as stroked paths and adds only invisible text elements, so a visible text element makes the render non-deterministic and is refused (`external_tool_failed`, `reason: visible_text_in_svg`). Scale to `width_px` (fit inside `height_px` when given) keeping aspect ratio; fill opaque white first unless transparent.
- **Identity:** `renderer` = rasteriser name and exact version + kicad-cli version. Identical input and identity give identical pixels.

## A-SCH-67. Visual baseline diff

- Render at the baseline's stored width (and instance). Compare on a canvas of the larger size; missing area is white.
- A pixel is changed when any RGBA channel differs by more than 8/255. Background = the most common colour in the baseline; a content pixel differs from the background in either image.
- Report changed % of page and of content (3 decimals), changed pixel count and bounding box. `DRIFT` when changed-of-content > `threshold_pct`, else `PASS`. Report whether the schematic's SHA-256 differs from the stored one; warn `renderer_changed` when identities differ.
- Storage: `<project dir>/.okm/baselines/<name>.png` and `<name>.json` (width, height, source sha256, renderer, sheet path, instance path, created time). Missing width in metadata → `invalid_argument` asking to re-set.

## A-SCH-68. Sheet box operations and instance patching

- **Add:** resolve child path (relative to the parent's directory, written with forward slashes, `..` allowed, never absolute); refuse cycles (child equals the parent or an ancestor file in any instance chain) and duplicate names. Create the child when needed in the parent's format version (fresh root UUID, parent's paper size, empty `lib_symbols`). Write the box: position, size, border stroke at KiCad's default width, transparent fill, fresh UUID, `Sheetname` field just above the top-left corner (bottom-left justified), `Sheetfile` field just below the bottom-left corner (top-left justified), 1.27 mm font, and an instances block with one page entry per instance path of the parent. Insert before the parent's `sheet_instances` (or before the final closing parenthesis), on its own lines.
- **Instance patching:** for the child and every sheet below it, each placed symbol gets an instance entry for every new path. If the symbol had no entry for any real use (placed while unlinked), the first new path keeps its existing reference; further paths get the reference another unit of the same part already has in that instance, else the first free number with the same prefix project-wide (keeping a leading zero style). Existing entries are never changed. New entries copy the first existing entry's shape with path/reference substituted.
- **Delete:** remove the box and any legacy page entry; with pruning, remove from the child tree every instance entry whose path contains the box UUID.
- **Duplicate:** copy the child file; regenerate every UUID in the copy (root and items); add a box for the copy; rewrite the copy's instance entries for the new box paths; assign new references per the free-number rule; copy the source box's pins.
- **Transactions:** all files of one operation are written through the multi-file transaction (journal, before-image check, atomic replace, after-image check) in 02-behaviours.

## A-SCH-69. Sheet-pin placement and validation

- (KiCad fact) A sheet pin's edge follows its rotation: right 0°, top 90°, left 180°, bottom 270°; KiCad moves a pin onto that edge on load and clamps pins past a corner.
- Edge coordinates: right x = box x + width; left x = box x; top y = box y; bottom y = box y + height. A point is on an edge when the fixed coordinate matches (IU) and the other lies strictly between the corners.
- **Infer side:** the unique edge the point lies on; none → refuse naming the nearest edge's expected value.
- **Import:** collect child hierarchical labels with no pin of that name; on left/right edges stack downward at 2.54 mm beginning 2.54 mm past the lowest pin already on that edge (or 2.54 mm down from the corner when the edge is empty); on top/bottom edges stack rightward from the left corner likewise; gaps are not filled. Check the last pin stays strictly inside the edge before writing; otherwise refuse the whole import. Pin type copies the label shape.
- **Resize/move:** moving translates all pins; resizing moves right/bottom pins with their edge and keeps left/top pins; a pin that would end past a corner refuses the edit.
- **Validate:** per box, names in child labels but not pins, pins without labels, type vs shape mismatches, and pins whose stored position is off the edge implied by their rotation or past a corner, with the suggested on-edge position (projection onto the edge, clamped one pitch from corners).

## A-SCH-70. Page numbering

- New boxes: next page = max(numeric pages found in all files of the tree, 1) + 1, one consecutive page per parent instance. Non-numeric page labels are ignored.
- Renumber: root instance page 1; walk the instance tree depth-first, children in box file order, assigning 2, 3, …; page entries live in the parent's box instances block per instance path (and in the root's `sheet_instances` for the root). Write only files whose entries change.

## A-SCH-71. Assembly variants (KiCad 10)

- **Registry:** `.kicad_pro` → `schematic.variants`, a list of `{name, description?, …}`. The implicit default (`< Default >`) is never stored. Name rules: non-empty, printable, no surrounding whitespace, no leading `-` (kicad-cli would read it as an option), not the default name, unique case-insensitively. Writes keep key order, 2-space indentation, trailing newline; lock-file check first (beside project, root schematic, board); atomic.
- **Overrides (KiCad fact):** stored inside a placed symbol's instance entry for a project and path, as a variant clause holding the variant name, optional flags (`dnp`, `in_bom`, `on_board`, `exclude_from_sim`, `in_pos_files`; yes/no) and field entries (name, value).
- **Locating:** parse with an exact-range tokenizer (comment lines allowed, nothing re-serialised); require one root and a format version ≥ the first KiCad 10 schematic version; allowed paths = the sheet's instance paths (A-SCH-54); select instance entries for the project name whose reference matches; each unit at most once per path; at most one clause per variant name.
- **Reading:** per unit and path, each flag true/false or null (inherit), fields map.
- **Editing:** plan all edits first. Reset removes the clause. A flag equal to the symbol's base value (default `no` when absent) removes the stored override, otherwise it is set. A field must be an existing property other than Reference; `null` or base value removes, otherwise set (KiCad escaping). New text goes after the parent's last child, copying its indentation and newline style; a missing clause is created; an emptied clause is removed together with its own leading whitespace (a preceding comment line keeps its terminator). Apply edits from the end of the file backwards, re-parse, confirm the file on disk is byte-identical to what was read, write atomically keeping the file mode. No-op → `changed:false`, file untouched.
- **Resolution (`list_variants` with `variant`):** for each component instance, start from base values and flags, apply the variant clause; record which items were overridden. Diagnostics: clauses naming unregistered variants, overrides on unreachable paths, units of one part disagreeing, unreadable sheets.

---

# Part 4. PCB and placement


Prose algorithms: approach, constraints, expected results. No code. Where a problem has several reasonable treatments, the chosen rule is stated.

---

## A-PCB-01 Board identity resolution

**Goal.** Know, per call, whether KiCad holds exactly the requested board, without ever acting on a different one.

1. Canonicalise the requested path: make absolute (against the project directory if known, else the working directory), resolve symlinks, normalise separators; compare case-insensitively only where the filesystem is case-insensitive.
2. If no IPC endpoint is configured, the outcome is `unreachable` (`ipc_failure.kind: not_configured`) without any network activity.
3. Send KiCad's "get open documents" request for PCB documents with a bounded timeout. Classify transport failures per 02-behaviours (`no_listener`, `access_denied`, `handshake_failed`, `transport_error`) as `unreachable`. A KiCad status reply proving receipt (e.g. not ready) is `rejected`, not `unreachable`.
4. Canonicalise every returned document path the same way. Exactly one match → `holds_board` (keep the document specifier for all later commands in this call). Zero matches in a complete, parseable list → `other_or_none` (record the held paths, or "no PCB editor" when the list is empty). Anything else (unparseable entries, missing paths, two matches) → `ambiguous`.
5. Update the seen-live set (A-PCB-02) after classification.

**Constraints.** Never use a document-less board command. Never connect to a socket during discovery other than through a complete IPC handshake (a half-open connect can wedge KiCad's API server). **Expected:** a request naming board A while KiCad holds B never modifies B.

## A-PCB-02 Guarded write gate

Inputs: probe outcome, seen-live set, lock file state. Decision table as in `pcb.md` P5. Order of checks:
1. Probe (A-PCB-01).
2. If `holds_board`: add the canonical path to the seen set; apply live.
3. Otherwise inspect the lock file (`~<name>.lck` in the board's directory, pattern from the version adapter): present → refuse `not_permitted` (`file_open_in_kicad`); error other than not-found → `not_permitted` (`file_lock_unreadable`) (owner ruling 2026-12-16).
4. If the path is in the seen set → refuse `board_previously_observed_live`.
5. `ambiguous` or `rejected` → refuse (no file fallback).
6. `other_or_none` or `unreachable` → file edit (A-PCB-04) with `fallback_reason`.

**Chosen rule.** The lock file is checked before every file write, not only when the transport is unreachable, because a second KiCad instance (different socket) can hold the board while the reachable one says it is not open. The seen set is process-lifetime and checked after the probe so that a board that disappears mid-call is still "lost". `file_only` tools use the same steps but refuse `holds_board` with `conflict` (`board_open_in_kicad`).

## A-PCB-03 Read source selection

1. `saved`: read the file; reason `explicitly_requested`, or `explicitly_requested_after_live_observation` if the path is in the seen set.
2. `live`: probe; `holds_board` → live read; otherwise `kicad_unavailable` / `wrong_document`.
3. `auto`: probe. `holds_board` → live. `unreachable`, `other_or_none` with the board not in the seen set → saved, with reason `kicad_unreachable`, `board_not_open_in_kicad` or `no_pcb_editor`. Board in the seen set → refuse (`unsafe_file_fallback`, `board_previously_observed_live`). `ambiguous` → refuse.
4. A live query failing after `holds_board` is an error; never retried from the file.
5. Fields that IPC does not expose are filled from the saved file and labelled in `sources`. Whole-content consumers use the live snapshot (serialise-document-to-string) and parse it with the same parser as files.

## A-PCB-04 Revision-aware board file edit

1. Read bytes; compute revision (00-architecture §6). If `expected_revision` is given and differs → `conflict`.
2. Parse to an S-expression tree that preserves unknown tokens, token order, and formatting closely enough that untouched regions are byte-identical after writing (re-emit only changed nodes; keep the file's indentation style: tabs in KiCad 10, two spaces in KiCad 9).
3. Plan the change on the tree. Validate (locked items, layers, references).
4. Serialise; write to a uniquely named sibling temp file; fsync; re-read the target's revision; if it changed → abandon with `conflict`; else rename over the target; fsync the directory; preserve permissions.
5. Re-parse the written file; verify every changed object; report values as written; failures → `readback_mismatch`.
6. Number formatting: KiCad's minimal decimal form (no exponent, trailing zeros trimmed). New UUIDs are random v4.
7. KiCad 9 files: maintain the top-level net table (new net = next free number; pads carry number and name). KiCad 10 files: nets are named on copper items only.

## A-PCB-05 Live mutation protocol

1. Probe (A-PCB-01); if `expected_revision` is given, take a snapshot and compare its hash.
2. Representability check for footprint rewrites (A-PCB-22).
3. Begin a commit; send create/update/delete requests (batch where the API allows; for large creates, chunks of at most 32 footprints, all inside the same commit); end the commit with a descriptive message. On any error before the end, drop the commit.
4. Read the affected items back over IPC; compare with the plan (positions within 1 nm after unit conversion, layers, nets, ids). Mismatch → `readback_mismatch`.
5. Snapshot to compute the new `revision`.
6. **Uncertain outcomes.** If a mutating request was delivered and the reply is lost, undecodable or lacks status, or the drop fails → `outcome_uncertain` (`board_state: unknown`, `retry_safe: false`). For sync apply only, a recovery window (receive timeout plus up to 30 s shared by drop and verification): drop the commit, take a snapshot, compare byte-for-byte with the pre-apply snapshot; equal → `outcome_uncertain` with `board_state: unchanged`, `drop_confirmed: true`; else `board_state: unknown`. Never retry automatically; never touch the file afterwards.

## A-PCB-06 Layer names, ids and copper-count changes

- Canonical name table and file-id table per file version live in the version adapter. KiCad 9/10: F.Cu 0, B.Cu 2, In<n>.Cu = 2n+2, technical and user layers per KiCad's fixed table. Ids are never invented (a "lowest free id 1..30" rule is wrong for these versions).
- Input resolution: canonical name → layer; else exact user name of exactly one enabled layer → that layer; else `unknown_layer`. Then enabled check, then tool-specific allowed set.
- `add_layer` for `In<n>.Cu`: required copper count c = 2 + n rounded up to even; if the board's count is lower, add rows for every missing inner layer In<k> (k ≤ c−2) with canonical names and type `signal` (the requested layer gets the requested type and user name), insert them in KiCad's board order, and update the general copper count. If a stackup section exists, insert a copper row (KiCad default copper thickness) per new layer and a dielectric row per new pair with KiCad defaults, then emit `stackup_defaults_inserted`. For a non-copper layer, insert the row with KiCad's standard type for that layer. Never lower the count.

## A-PCB-07 Outline construction

- **Rectangle** (corner x,y, size w,h): four lines (x,y)→(x+w,y)→(x+w,y+h)→(x,y+h)→(x,y). Coordinates converted to integer nm once, so shared corners are identical.
- **Rounded rectangle** (radius r, 0 < r ≤ min(w,h)/2): four straight edges shortened by r at each end; four 90° arcs with centres r inside each corner, each defined by start, mid (centre + r at the 45° direction toward the corner) and end, traversed so the outline is continuous. r = 0 gives a rectangle. r > min(w,h)/2 → `invalid_argument` (refused, not clamped).
- **Circle:** one circle shape, centre (x,y), radius point (x+r, y).
- **Polygon:** validate ≥ 3 vertices, pairwise distinct, first not repeated, non-zero shoelace area, no two non-adjacent edges intersecting or touching; then emit one closed polygon graphic (not separate segments) so the classifier sees one closed item.
- Stroke 0.05 mm unless given; fill off; fresh UUIDs; layer Edge.Cuts.

## A-PCB-08 Outline classification

1. Collect top-level Edge.Cuts graphics (footprint children excluded).
2. Build closed loops: rect, circle and polygon items are each a closed loop; lines, arcs and Béziers are chained by endpoint equality within 1 µm. Items that do not close are "open pieces"; text and dimensions are "non-geometry".
3. `missing`: no items. `single_outline`: exactly one closed loop and nothing else. Otherwise: list the loops, open pieces and other items.
4. **Rectangular proof** (used for containment): `single_outline` and one of: a single rect; a single polygon whose de-duplicated vertices, in order, are exactly the four corners of its own bounding box (a bow-tie order fails); exactly four lines that are the four sides of their combined bounding box, each side once. A zero-area box proves nothing. Anything else (arcs, rounded corners, notches, rotation, extra loops) is `unproven`.
5. `set_board_outline` removes the loop only in the `single_outline` case (or everything with `clear_all_edge_cuts`).

## A-PCB-09 Footprint transforms on the file path

Facts used: in KiCad board files a footprint's children store positions in the footprint's unrotated local frame, while pad, field and text **angles** are stored as absolute board angles; footprint-owned zones are stored in board coordinates.
- **Move:** rewrite the footprint's position; if no rotation change, keep the angle text exactly. Translate footprint-owned zone outlines (and any stored fill polygons) by the delta.
- **Rotate to θ:** Δ = θ − current. Root angle written normalised to (−180, 180]. Add Δ to every pad, field and text angle (not normalised). For each text/field whose resulting angle would read upside down (KiCad's keep-upright rule: angle in (90, 270] after normalisation), add 180°. Rotate footprint-owned zones about the anchor by Δ (board convention: positive = counter-clockwise on screen, Y down; a local offset (x, y) rotated by θ becomes (x·cosθ + y·sinθ, −x·sinθ + y·cosθ)).
- **Flip (mirror about the footprint's local X axis):** root angle negated and normalised; every child's local Y negated (pads, text, graphic points, arc start/mid/end, polygon points); pad angles negated; text angles become 180° − angle with the mirror flag toggled; arcs have start and end swapped (traversal reverses); layers swapped F↔B for Cu, Adhes, Paste, Mask, SilkS, CrtYd, Fab (including wildcard layer lists and per-pad lists); inner copper In<k> ↔ In<N−1−k> where N is the board's inner count; position-less properties pass through; 3D models keep their offset, scale and rotation unchanged (KiCad 10.0.6's flip does not touch them; the 3D viewer mirrors back-side footprints when drawing); footprint-owned zones mirrored about the anchor's horizontal line with layers swapped. Refuse (`plan_blocked`) when: inner copper the board lacks; private layers; any child kind the adapter does not know how to mirror. Already on the target side → no write, `changed: false`.
- **Live path** never uses these rules; it uses KiCad's own operations.

## A-PCB-10 Library footprint resolution and instantiation

1. Parse `Library:Footprint`. Library tables: the project table beside the board, then the global table; URIs expanded with KiCad's variables (`KIPRJMOD`, versioned footprint-dir variables) (libraries domain owns table parsing).
2. Bare name: search every resolved library for `<name>.kicad_mod`; exactly one hit → use it; several → `ambiguous_target`; none → `not_found` with up to five suggestions ranked by case-insensitive substring match.
3. Read the `.kicad_mod`; reject (`unsupported_capability`) tokens that cannot be represented in the board's file version.
4. Instantiate: set reference and value fields, library id, position, layer F.Cu, rotation (A-PCB-09 rules on the file path), fresh UUIDs for the footprint and every child; keep fields' positions, models, attributes. Live: build the footprint item from the same parsed definition and create it in one commit.
5. Back side: instantiate on the front, then flip (live: KiCad's flip inside the same commit; file: A-PCB-09).
6. Duplicate reference check before writing.

## A-PCB-11 Mounting hole selection

- Stock table (KiCad 10 MountingHole library), drill exact to 1e-6 mm: 2, 2.1, 2.2, 2.5, 2.7, 3, 3.2, 3.5, 3.7, 4, 4.3, 4.5, 5, 5.3, 5.5, 6, 6.4, 6.5, 8.4. Name `MountingHole_<d>mm` with a trailing `.0` dropped; screw suffixes for 2.2 `_M2`, 3.2 `_M3`, 4.3 `_M4`, 5.3 `_M5`, 6.4 `_M6`, 8.4 `_M8`; where both plain and screw variants exist the plain one is chosen. Verify the name against the installed library at runtime.
- `auto`: library when drill in table, unplated, default pad diameter and the library resolves; else generated.
- Generated: one circular pad numbered "" for NPTH (KiCad convention) or "1" for PTH; NPTH pad size = `pad_diameter` (default drill) with the layer set KiCad's own MountingHole library uses for NPTH holes (`*.Cu *.Mask`; with pad size equal to the drill no copper ring results); PTH layers `*.Cu *.Mask`. Reference text above, value below, offset by drill/2 + 1 mm; Fab and courtyard circle at pad_diameter/2 + 0.25 mm. Attributes exclude-from-BOM and exclude-from-position-files; no library link.
- Next free reference: smallest n ≥ 1 with `H<n>` unused.

## A-PCB-12 SVG artwork import

1. Parse XML safely (no external entities, no network). Recurse `svg` and `g`; skip elements (and children) hidden by `display:none` or `visibility:hidden` in attributes or in simple inline `style` declarations; skip `text` (counted). Compose `transform` attributes (matrix, translate, scale, rotate with optional centre, skewX, skewY) down the tree; honour the root viewBox and width/height units.
2. Convert elements to subpaths: `path` (absolute and relative M L H V Z C S Q T A, with packed arc flags), `rect` (including rounded corners), `circle`/`ellipse`, `polygon`, `polyline`, `line`. Flatten: cubic and quadratic Béziers 16 segments each, elliptical arcs 20 segments (endpoint-to-centre conversion), circles/ellipses 36 segments.
3. Fill: when `filled`, an element is drawn if its fill is not `none`; elements with stroke only are skipped and counted in `strokes_not_drawn`. Combine each element's subpaths with its fill rule (`nonzero` default, `evenodd` when specified) into regions with holes, using a polygon boolean library with an Apache-compatible licence.
4. Fracture each region with holes into one simple polygon by joining each hole to the outer boundary with a zero-width bridge (the technique KiCad uses for zone fills), so a board polygon can carry it.
5. Scale uniformly: scale = `width` / bounding-box width of all kept geometry; translate so the box's top-left is at (x, y). SVG +Y down matches KiCad; no flip.
6. Drop polygons with < 3 points or zero area after scaling. `filled: false`: emit each outline as an unfilled polygon with `stroke_width`.
7. Emit all polygons in one commit (live) or one write (file).
**Expected:** a letter "O" yields one polygon with a visible hole; a 100×50 rectangle scaled to width 20 at (10,10) spans 10..30 × 10..20.

## A-PCB-13 Stackup read, compare and write

- **Read (file):** setup → stackup; each `layer` row is a row in order; within a row every `thickness` starts a sub-layer, and following `material`, `epsilon_r`, `loss_tangent` belong to it; a `locked` keyword after a thickness marks it locked. Map row tokens to canonical layers (dielectric rows have labels). Board thickness = general thickness if present, else sum of rows. Type mapping: copper; core/prepreg/anything containing "dielectric" → dielectric; mask → soldermask; paste → solderpaste; silk → silkscreen; else undefined. **Read (live):** KiCad's stackup query, mapped to the same row model.
- **Missing findings:** zero copper or mask thickness, a dielectric at KiCad's "not specified" marker, empty finish.
- **Compare:** locate each expected row by index and/or name (must agree; a name may match only one row); compare type exactly, thickness with absolute tolerance, material case-insensitively on every sub-layer, εr and loss tangent with absolute tolerances on every sub-layer; each difference → finding `{field, expected, actual, delta, sublayer?}`; unmatched row → `not_found`; a value KiCad does not report for that row → `not_reported`.
- **Write:** edit only the target row's tokens in place; insert missing material/εr/loss after the sub-layer's thickness; a row without thickness may receive one on sub-layer 0; keep `locked`; when thickness changed and every copper and dielectric row has a thickness, update the general thickness to the sum (silk/mask rows may lack thickness). Atomic write (A-PCB-04).

## A-PCB-14 Footprint geometry domains

For each footprint (from the live snapshot or file), all in board space using the footprint transform:
- `raw`: union of all children's extents (KiCad's whole-footprint box), excluding hidden text.
- `pads`: union of pad boxes (each pad's rotated shape box; fallback centre ± rotated half-size).
- `courtyard`: union of F.CrtYd outlines if any, else B.CrtYd; each outline's extent measured on the centre line (stroke width excluded, so touching courtyards do not overlap). Keep per-outline boxes for overlap tests.
- `fab`, `silk`: unions of graphics on F/B.Fab and F/B.SilkS (matched by layer, not name).
- `text`: reference, value and visible text items.
- `keepout`: footprint-owned rule areas plus graphics on user layers whose user name contains "keepout".
- `body`: fab if present, else pads, else raw; `body_source` says which.
- **Courtyard box for placement:** courtyard, else pads (labelled `pads_fallback`), else the anchor point (`anchor_only`, zero area). Record side and locked flag. Footprints without a reference are skipped and counted.

## A-PCB-15 Footprint exchange and routed-pad analysis

- **Routed net:** a net is routed if any track, arc or via carries it, or a zone of that net has a non-empty fill touching one of the footprint's pads (zones with no stored fill count as routed for their own net only). Routing is tested per net, not assumed for every net whenever any zone exists.
- **Pad comparison** old vs new by pad number: removed (number absent), moved (centre in board space differs by > 1 µm after applying the instance transform), layers lost (copper layers of the old pad not all present). Any such pad carrying a routed net is a `routed_pad_*` finding.
- **Exchange:** new footprint instantiated (A-PCB-10) at the old position, rotation and side; copy reference, value, user fields with their placement (position, angle, size, thickness, layer, visibility, mirror, justification, keep-upright), schematic link (path, sheet name, sheet file), attributes, lock flag; nets assigned by pad number; remove the old footprint; keep the old KIID where the API accepts it. Live: one commit.

## A-PCB-16 Update footprints from library (plan)

1. Select footprints (all, or allowlists). Unlinked (no library id) → skipped and counted; duplicates of a reference → `duplicate_reference`.
2. Resolve and read each library footprint once per call (A-PCB-10). Failures → diagnostics.
3. For each footprint compute the refreshed version: library-owned content replaced (pads, graphics, description/keywords, mounting type, clearance and mask/paste overrides, 3D models); instance-owned kept (position, rotation, side, KIID, reference, value, user fields and their placement, lock flag, board-only/BOM/position/DNP flags, schematic link, pad nets by number). Compare canonically with the current footprint; equal → unchanged.
4. Routed-pad analysis (A-PCB-15) on changed footprints; locked footprints may change only non-geometric library content.
5. `plan_revision` (A-PCB-20). Apply: recompute; compare; one commit or one write; read back.

## A-PCB-17 Schematic → board synchronisation

**Inputs.** `kicad-cli sch export netlist` (KiCad S-expression format) of the saved root schematic. Per component: reference, value, footprint id, full symbol path (sheet path + symbol UUID), sheet name and file, user fields, DNP / exclude-from-BOM / exclude-from-board flags, pin → net map. Virtual components (reference starting `#`) are ignored. Board snapshot: footprints with KIID, reference, library id, symbol path, position, rotation, side, lock, attributes, fields, pad nets; content bounding box. If kicad-cli is unavailable the tool fails (there is no geometric fallback tracer).

**Matching.**
1. By full symbol path (handles re-annotation and reused sheets: each instance has its own path).
2. Footprints without a symbol path, when `relink_by_reference`: by reference to a component not matched in step 1. Several candidates → `reference_only_match_ambiguous`.
3. Duplicate references or symbol paths on either side → conflict diagnostics.

**Planned changes.**
- **Matched:** rename to the schematic reference if different (`reference_rename_collision` if another footprint not renamed in the same plan holds it); value; fields (if `update_fields`: set every symbol user field except Footprint; new fields hidden on the Fab layer of the footprint's side; if `remove_extra_fields`, remove user fields the symbol lacks); DNP and exclude-from-BOM flags; schematic link. Footprint id differs: `keep` → listed in `kept_footprints` (`footprint_id_changed`); except a missing library nickname with the same name, which is adopted silently; `replace` → exchange (A-PCB-15) with routed-pad checks.
- **Pad nets:** for each pad of a matched footprint, the net for (reference, pad number); a pad in the netlist's component with no net → cleared. A changed net on a routed pad → `routed_pad_net_change` conflict. Pads of components the netlist lacks are left and listed in `unmatched_pads`.
- **Unmatched components** with a footprint id → `add`: instantiate (A-PCB-10) with reference, value, fields, symbol link and pad nets; position in a staging column: x = content box right edge + 10 mm, y = content box top + 10·i mm in component sort order (natural reference order); empty board → start at (10, 10). The library footprint must have every pad the netlist connects, else `footprint_pad_missing`.
- **Components without a footprint id** → `unassigned_footprints` (never block). Excluded-from-board components → skipped; conflict if a board footprint still represents them (`on_board_exclusion_conflict`).
- **Board-only** footprints (attribute set, or no match and `delete_unused_footprints` false) → preserved and counted.
- **Delete** (only with `delete_unused_footprints`): unmatched footprint, unless board-only, locked (`locked_item` diagnostic, kept), or its symbol UUID matches a component whose own path has no footprint yet (kept; it is relinked instead). Deleting a footprint with routed pads → `routed_pad_removed` unless allowed.
- **Nets:** names come from the netlist; on KiCad 9 boards add missing nets to the net table.

**Status.** Any conflict diagnostic → `conflict`. No changes → `noop`. Else `ready`.
**Revision.** A-PCB-20 over the netlist's design-bearing content (excluding date and tool-version stamps), the canonical board snapshot and the options.
**Apply.** Recompute the plan; compare revisions (`stale_target`); live: one commit, creations in chunks of ≤ 32 footprints, read back and compare (`board_readback_differs`), recovery per A-PCB-05; file: one atomic write (board creation with no-replace semantics when `create_board`).
**Expected:** a second run on an up-to-date board is `noop`; renumbering a symbol renames its footprint instead of adding/deleting; reused-sheet instances keep their own footprints.

## A-PCB-18 Back-annotation of footprint ids

1. Board read per `board_source`. Board references from each footprint's Reference field (legacy `fp_text reference` on old files). A reference on more than one footprint is ambiguous → conflict, never written.
2. Sheets: walk the hierarchy from the root (explicit or `<board stem>.kicad_sch`). Missing root → `not_found`.
3. For each placed symbol: candidate designators from its instance entries (all project paths, file order, deduplicated), else its Reference field; drop virtual (`#`) ones. Classify each: ambiguous (skip), unannotated (ends with `?`, skip), not on board (skip), placed. If its placed designators map to different footprints → `shared_symbol_differs` conflict (one Footprint field is shared by all instances). Else if the Footprint field exists and differs → update its value text only; if absent and `add_missing` → insert a hidden field at the Value field's position (else Reference's); else skip (`no_field`). All units of a multi-unit symbol are updated.
4. `not_in_schematic`: board references (filtered by `references`) no symbol carries.
5. Plan revision over the board snapshot, every sheet's revision and the options. Apply: recompute, compare, write all changed sheets as one multi-file transaction (edits applied from the end of each file backwards; line endings kept); refuse while a sheet's KiCad lock file exists.

## A-PCB-19 Board render

- **2D:** `kicad-cli pcb export svg` with an output file, single-file mode, the chosen layers (comma-joined), drawing sheet excluded, page fitted to the board, black-and-white off (colour). Success = SVG file exists and is non-empty (newer kicad-cli may exit non-zero on deprecation warnings; the exit code alone is not trusted, but stderr is returned on failure). Raster: render the SVG with an Apache-compatible renderer at a scale that fits inside width×height keeping aspect; JPEG from the RGB raster. No renderer → return SVG with `raster_unavailable` warning.
- **3D:** `kicad-cli pcb render` with side top/bottom, the pixel size, and PNG/JPEG output.
- Live board: write the live snapshot to a private temp file and render that. Timeout 120 s (owner may tune); temp files removed.

## A-PCB-20 Plan revision (PCB planners)

A plan revision is a SHA-256 over a canonical encoding of: tool name and version of the planning algorithm; all inputs that affect the plan (options, allowlists); the canonical board content used (live snapshot or file, with UUID order and whitespace normalised but UUIDs themselves kept); any other inputs (netlist design content, library footprint file hashes, sheet revisions); and the planned changes. Any change to inputs or output changes the revision. Apply always recomputes and compares; it never trusts a cached plan (no server state).

## A-PCB-21 Arrays, alignment and duplicate numbering

- **Grid array:** element (r, c) at (x + c·column_spacing, y + r·row_spacing); index = r·columns + c; reference = prefix + (start + index). Default start: smallest s ≥ 1 such that all generated references are free.
- **Circular array:** angle_i = start_angle + i·angle_step; position = centre + radius·(cos angle_i, −sin angle_i); rotation = angle_i + rotation when `rotate_with_angle`, else `rotation`.
- **Align:** target = `value`, or `align_to`'s anchor coordinate, or the mean of the anchors (computed in nm, rounded to nearest nm). `equal` distribution: sort by the other axis; keep first and last; place inner ones at equal steps. `spacing`: from the first in sorted order, each next at +spacing.
- **Duplicate numbering:** prefix = leading non-digit characters of the source reference (default `U` if empty); next free = smallest positive integer not used on the board, including copies made earlier in the same call; `new_reference` names only the first copy.

## A-PCB-22 Live representability check

Before a live update that rewrites an existing footprint: locate the footprint in the live snapshot and check for content the connected KiCad's API cannot round-trip. Refuse (`api_unrepresentable_footprint`): a pad-to-unit map (`units` block) when KiCad < 10.0.8 or its version is unknown; a component class; nested groups involving the footprint. Warn (`api_rewrite_lossy`): graphic stroke type "default", pad fabrication properties (e.g. heatsink) on versions known to drop them. The lists live in the version adapter and are extended as KiCad fixes or adds issues. Creations from library definitions are not subject to the refusal (nothing pre-existing can be lost) but the same warnings apply.

---

## A-PLC-01 Placement scoring

**Content.** Live snapshot or saved file (A-PCB-03). Courtyard boxes per A-PCB-14.

**Hard failures** (decide the verdict regardless of score):
1. *Courtyard overlap:* two footprints on the same side whose courtyard boxes intersect with positive area (opposite sides ignored; anchor-only boxes ignored). Detail: overlap area.
2. *Outside the outline:* only against a proven rectangular outline (A-PCB-08); a box not fully inside fails.

**DRC evidence** (`drc_evidence`): with kicad-cli available (`auto`, `require`), run DRC on the scored content with the saved project rules and collect courtyard-overlap and courtyard-outside-board / edge-clearance violations by footprint. A box overlap with no DRC courtyard violation for that pair → `courtyard_candidates` (no failure, no deduction). A box outside the outline: DRC confirms → hard failure; DRC silent → no failure; DRC off/unavailable and every pad inside the outline → `needs_evidence` (verdict `needs_evidence` unless a hard failure exists); DRC off/unavailable and a pad outside → hard failure. `off`, or `auto` without kicad-cli: box overlaps are hard failures (sound, because boxes over-approximate).

**Soft deductions** (score starts at 100, floored at 0):

| Deduction | Per item | Cap |
|---|---|---|
| Courtyard-overlap pairs (confirmed or geometry-only) | 20 | 40 |
| Parts outside the outline | 20 | 40 |
| Connectors far from an edge | 15 | 30 |
| Decoupling caps too far from their IC | 15 | 30 |

- *Reference prefix:* leading letters, matched exactly (`CN3` is not a capacitor; `JP1` is not a connector).
- *Connector edge* (rectangular outline only): every `J` footprint; distance from its box centre to the nearest outline edge; > 10 mm is a violation. All distances listed.
- *Decoupling association:* candidates are `C` footprints whose value, case-insensitively, tolerating `µ` for `u` and a trailing `F`, is in a family: 100n / 0.1u / .1u → limit 2.5 mm; 1u / 1000n → 5 mm; 10u → 10 mm; others ignored. Pad-level net index (owner reference, net, copper on both faces). Qualifying nets: not ground-like (name trimmed, leading `/` removed, upper-cased, `-` and `_` removed: equals `0` or `0V`, starts or ends with `GND`, or starts with `VSS`) and fanout ≤ 8 distinct references. Among qualifying nets choose the smallest fanout, ties by name. Associated IC: the nearest `U` footprint on that net, distance from the cap's box centre to the IC's box edge (0 inside); ties by fanout then reference. No association → `uncoupled_caps` and `unproven_decoupling_caps` with reason. Within limit → `within_limit`. Beyond: interface-filter check — a `J` footprint carrying every one of the cap's nets, on the cap's side or carrying those nets on copper reaching both faces, within the same limit → `interface_filter`, no deduction; else `too_far` with a deduction.

**Verdict precedence:** hard failure → `hard_fail`; else `needs_evidence` findings → `needs_evidence`; else missing outline → `outline_missing`; else unproven outline → `outline_unproven`; else `pass`. The score never decides the verdict. (The weights come from an MIT-licensed project; see OQ-31.)

## A-PLC-02 Planner contract

Gather blocking reasons; `applicable` only when none. Dry run always returns the full plan. Scores before and after come from A-PLC-01 run on the current content and on a scratch copy with the planned positions (DRC evidence `off` for speed unless the caller's scoring needs otherwise; the after-scoring uses the same mode as before-scoring). Apply recomputes the plan and its revision (A-PCB-20), compares with `expected_plan_revision`, refuses if blocked, applies through the P5 gate in one commit or write, then re-scores.

## A-PLC-03 Decoupling row planner

1. Validate IC and capacitors (exist, courtyard or pads box, no duplicates, not locked).
2. Sort capacitors by natural reference order.
3. Side `auto` → `bottom`. Row axis horizontal for top/bottom, vertical for left/right.
4. Row length = sum of the caps' box extents along the row axis + `spacing` between neighbours. Centre the row on the IC box centre along the row axis. Set back `spacing` from the IC box edge on the chosen side (the caps' near box edges touch that line).
5. Each target is a box centre; anchor = target + (anchor − box centre) of that cap. Rotation unchanged. Round to 0.001 mm.
6. Blocking: unproven outline; any target box outside a rectangular outline; score after ≤ score before; a non-hard-fail board becoming hard-fail; locked cap.

## A-PLC-04 BGA fanout planner

1. Pads of the footprint (board coordinates, nets).
2. Pitch: sort X coordinates, merge values within 0.02 mm, take consecutive differences; pitch = smallest difference if every difference is an integer multiple of it within 5 %; same for Y; axes must agree within 0.05 mm; pitch = their mean. Else `invalid_argument` (not a regular grid).
3. Grid index: column/row whose coordinate is within pitch/4. First/last row or column = outer ring: no via, no stub.
4. Inner pads with a net: one via and one stub (pad centre → via). Array centre = mean of pad positions. Dogbone: via offset diagonally outward by 0.55·pitch/√2 on each axis, sign from the pad's offset from centre (zero offset → +). Inline: via offset a full pitch outward in X only.
5. Sizes: track 0.1 mm if pitch ≤ 0.65 mm else 0.15 mm; via 0.45/0.2 mm; all overridable. Layer: the footprint's own copper side.
6. Blocking: a via's copper (diameter) overlapping another net's pad or via (box-and-circle test), or a locked footprint.
7. Apply: all stubs and vias in one commit or write; `items_created`.

## A-PLC-05 Connectivity placement

**Objective:** deterministically reduce the summed half-perimeter (HPWL) of each net's pad bounding box, subject to courtyards staying `margin` apart and within the region.

**Model.** Each footprint: anchor, starting rotation, courtyard box (A-PCB-14) as a centre offset in the local frame plus half sizes, and its connected pads (non-empty net) as local offsets. Rotation re-projects the offset and swaps half sizes on odd quarter turns. Fixed: KiCad-locked, in `fixed`, or not in `references`. At least two movable nodes else `nothing_to_optimise`.

**Region.** `bounds` if given; else a proven rectangular outline; else none → blocked `outline_unproven` (plan still computed without clamping).

**Steps.**
1. *De-stack:* movable parts sharing an identical anchor: duplicates are fanned out on a 1 mm circle, the k-th one at angle 2πk/8.
2. *Edges:* for each net with F ≥ 2 distinct parts, add weight m/(F−1) to each part pair, m = `power_weight` if the net name contains a power fragment (case-insensitive) else 1; nets named empty, `NC` or `unconnected*` are ignored; multiply by `decoupling_boost` when one part has ≤ 2 pads and the other > 2. Process nets and pairs in sorted order.
3. *Score before:* HPWL = Σ over nets of the width + height of the box of its pad positions; overlap count = pairs whose centre distance on both axes is below summed half sizes + margin.
4. *Relaxation* (`iterations` passes): temperature T falls linearly 1 → 0; max step 5T + 0.2 mm. Spring force along each edge k·w·(d − rest), rest = mean half-size of A + mean half-size of B + margin, k = 0.08; repulsion for overlapping (margin-inflated) pairs along the axis of least penetration, magnitude 0.6 × penetration; fixed nodes push but never move. Cap displacement, apply, clamp to region.
5. *Rotation* (if `rotate`, 2 sweeps): for each movable part try each candidate (start + step, mod 360); cost = Σ over its nets of the half-perimeter of the box of its pads at that rotation plus the other parts' pads on the net; take strict improvements; after each sweep re-relax max(20, iterations/4) passes.
6. *Spreading* (if `spread`, 80 passes, strength 0.08 with falling temperature): bin the region into nx × ny cells (nx = clamp(⌊1.5√N⌋, 4, 48), ny proportional to aspect, same clamp); accumulate courtyard area per bin; smooth with a 3×3 average; move each movable part against the local density gradient, capped at half a bin; clamp.
7. *Align* (if `align`): on Y then X, sort movable parts by centre, chain into groups where each next centre is within `align_tolerance` of the previous; set members to the group mean.
8. *Snap* movable anchors to `grid`.
9. *Legalise* (≤ 200 passes): for each overlapping pair (not fixed–fixed), least-penetration separation, split half/half between two movable parts or wholly to the movable one; cap 1.5 mm per part per pass; clamp; stop when none. If the overlap count fails to improve for 3 passes, add a 0.4 mm outward bias from the movable centroid to parts being pushed. Legalisation runs after snapping, so positions may be slightly off-grid.
10. *Score after*; `converged` = no overlaps and legalisation finished within its pass limit.

**Blocking reasons:** region unproven; any target outside the region; overlaps remaining; HPWL not reduced and overlaps not reduced (`no_improvement`); placement score after < before or verdict after `hard_fail`; any displacement > `max_displacement`; not converged.

**Expected:** identical inputs → identical proposals and revision; stacked parts after a sync are separated; caps end near their IC.

## A-PLC-06 Grouped placement

1. Movable parts per A-PLC-05's fixed rules. Working box per part = its raw box inflated by `margin`.
2. Keys: `sheet` → the footprint's symbol path with its own (last) element removed (the sheet instance it came from); footprints without a path go to a "board-only" group. `nets` → union-find over shared nets, ignoring ground-like names (A-PLC-01 rule), empty/`NC`/`unconnected*` names and nets with fanout > 8; each cluster is a group.
3. **Pack a group** (published HierPlace-style packing): order members by decreasing box area; the first is the anchor; keep a list of candidate points (each placed box contributes its upper-left and lower-right corners as new candidates); for each later member try placing its box's bottom-left corner at each candidate point, reject positions where it touches a placed member (boxes shrunk by 1 nm so abutting is allowed), choose the point minimising (height + width + |height − width|) of the group's box, ties to the later point; remove the used point.
4. Treat each packed group as one item with box inflated by 5 × margin. For `sheet`, its key becomes the parent sheet; regroup by parent and pack again; repeat until one group remains (sub-sheet clusters nest inside their parent's). For `nets`, pack all cluster items once, ordered by smallest member reference.
5. Place the final block so its top-left is at the region's top-left plus margin (region per A-PLC-05; without a region, keep the block's top-left at the movable parts' previous minimum corner). Snap anchors to `grid`. Any target overlapping a fixed part is moved outward on the grid in a spiral to the nearest free cell.
6. Blocking: region unproven (when containment is needed), target outside region, score after < before (ties allowed for an initial layout), hard-fail after.

## A-PLC-07 Courtyard overlap check

1. Courtyard boxes per footprint (A-PCB-14), with per-outline boxes for multi-outline courtyards; no courtyard → whole-footprint box.
2. Virtual placement `{x, y, rotation?}`: express boxes relative to the current anchor; if rotation differs from the current by > 0.01°, rotate the box corners by the difference (convention in A-PCB-09) and take their envelope (never smaller than the true rotated shape); translate to the virtual anchor.
3. Inflate by `margin`.
4. Sort by natural reference order. For each same-side pair, test every outline box of A against every one of B for strict overlap (touching does not count); report the pair once with its largest intersection (x extent, y extent, area, rectangle).
5. Boundary (if enabled and an outline is proven rectangular or given): for each combined box, how far it exceeds each side (tolerance 1e-6 mm). No usable outline → `boundary_checked: false` with reason.

## A-PLC-08 Placement clearance classification

For each unordered pair of selected footprints (same side unless `same_side_only` is false; through-hole bodies and keepouts are also checked across sides), and each enabled check: inflate both boxes by `margin` (body, courtyard, silk, text, keepout) or `pad_clearance` (pads) and test strict overlap. Keepout-vs-body is tested in both directions. Record `{type, a, b, intersection}`; summarise by type; `clear` when none. Whole-envelope pad boxes can over-report for interleaved parts; this is stated in `notes`.

## A-PLC-09 Ratsnest estimate

1. Group pads with a non-empty net by net; optional net filter.
2. Skip nets with more than `max_pads_per_net` pads (reported with pad count and reason).
3. With `consider_copper`: build connectivity islands per net from tracks and vias (track endpoints and via centres connected within 1 µm; a pad joins an island if a track end or via lies inside its copper shape); each island is one node at the position of its first pad (natural order); otherwise each pad is a node.
4. Prim's minimum spanning tree over nodes by Euclidean distance, starting from the first pad in (reference, natural pad number) order; ties to the first found.
5. Each edge → segment {from, to (reference, pad), start, end, dx, dy, length, angle = atan2(dy, dx) degrees}. Totals per net and overall.
**Expected:** a 2-pad net → one segment of the pad-centre distance; N pads → N − 1 segments; with `consider_copper`, a fully routed net → 0 segments.

---

# Part 5. Routing and verification


Prose algorithms: approach, constraints, expected results. No code. KiCad facts are stated as facts to be confirmed against KiCad's public documentation during implementation.

---

## A-RTE-01. Net existence and name resolution

- Build the board's net inventory from the chosen source (live IPC net list, or the saved file).
  - KiCad 9 format files: the top-level net table (code → name) is authoritative; copper refers to codes.
  - KiCad 10 format files: there is no net table; every distinct net name carried by pads, tracks, arcs, vias and zones is a net. Detect the format from the file's structure first (presence of a top-level net table, net references by name), the version token second.
- A requested net name resolves by exact, case-sensitive match. If there is no exact match and `/NAME` exists (a root-sheet local net), resolve to `/NAME` and add a `net_resolved` warning. If several candidates could match (should not happen with the single `/` rule), `ambiguous_target`.
- The empty name and net 0 are never valid targets for copper-creating tools.
- Expected result: no tool ever creates copper on an unintended or empty net.

## A-RTE-02. Other-net contact check

- Applies to every tool that adds or moves copper.
- Model the new copper on each copper layer it occupies: a track as a capsule (segment swept by a disc of half its width); an arc as the swept arc band; a via as a disc of its diameter on every layer it spans; pads from their real shape (rectangle, rounded rectangle, oval, circle, custom polygon) transformed to board space.
- Compare against existing copper of other nets (pads, tracks, arcs, vias) on the same layer. Zone fills are ignored (they refill around new copper). Net-less pads count as other-net copper unless the tool explicitly targets them.
- Contact means the shapes overlap or touch (distance ≤ 0 after rounding to 1 nm). Anything greater is accepted; clearance is DRC's job.
- Same-net contact is allowed and expected.
- On contact: refuse with `plan_blocked`, code `other_net_contact`, listing each touched item (uuid, kind, net, layer, position).
- Use a spatial index (bounding-box grid or R-tree) so the check scales to large boards.

## A-RTE-03. Default sizes from net classes

- Resolve the net's effective class settings with A-RTE-09.
- Track width ← `track_width`; via ← `via_diameter`/`via_drill`; differential pair ← `diff_pair_width`/`diff_pair_gap`.
- If there is no project file, the project is unreadable, or no class supplies the value: fallbacks 0.25 mm track, 0.8/0.4 mm via, 0.2/0.25 mm pair.
- Report `size_source` so callers and the harness can see which applied.

## A-RTE-04. Pad-to-pad routing

1. Resolve both footprints by reference and the pad by pad number (string compare). Several pads with the same number: use the one whose copper is nearest the other pad and add a warning; if none is unique within 1 nm, `ambiguous_target`.
2. Endpoints are pad centres (board space).
3. Net: if `net` is given, every pad that has a net must carry exactly that net; else the pads' common net; pads on different nets → `plan_blocked` (`pad_net_mismatch`). Neither pad has a net and none given → `invalid_argument`.
4. Side of each pad comes from its footprint's side (front/back), not the pad's reported layers, because some KiCad versions report front copper for SMD pads on flipped footprints. Through-hole pads have copper on every layer.
5. Routing layer:
   - If `layer` is given, both pads must have copper on it, otherwise `plan_blocked` (`pad_no_copper_on_layer`), unless the via case below applies.
   - Otherwise: the outer layer shared by both pads (both front SMD → F.Cu; both back SMD → B.Cu; one through-hole → the SMD pad's side; both through-hole → F.Cu).
6. Via case: one pad SMD on the front and the other SMD on the back. Place a via at (source pad x, mean of the two pad y values); route source pad → via on the source side and via → target pad on the target side. The via uses the net class via sizes.
7. Each leg is drawn per `path_style`: `direct` = one segment; `l_horizontal_first` = horizontal from the start to the end's x, then vertical; `l_vertical_first` the reverse. If the start and end are within 0.01 mm on either axis, the leg is a single segment.
8. Run A-RTE-02 on all planned copper; create everything in one commit or one write.
- No obstacle avoidance, no 45° shaping. Expected: straight copper that DRC may flag for clearance, never for shorts.

## A-RTE-05. Differential pair geometry

- d = unit vector from start to end (start = end → `invalid_argument`). Perpendicular p = (−d.y, d.x); in KiCad's +Y-down frame p points to the right of the travel direction on screen.
- Offset o = (gap + width) / 2. Positive track: start + o·p → end + o·p. Negative track: start − o·p → end − o·p.
- Edge-to-edge spacing is exactly `gap`, which is how KiCad defines the pair gap.
- Both tracks on `layer`, both checked by A-RTE-02, one commit.
- Width and gap default to the positive net's class; if the negative net resolves to a different class, warn `netclass_mismatch`.

## A-RTE-06. Via modification with track-end dragging

1. Validate every item (exists, is a via, not locked, at least one change, drill < diameter after the change, uuid unique). Any failure refuses the whole request.
2. Resize: allowed only for vias whose padstack is uniform (the same diameter on every layer); others `unsupported_capability`.
3. Move with `drag_tracks`:
   - Attached ends = same-net straight track endpoints exactly on the via centre (within 1 nm) on any layer the via spans.
   - Refuse (`plan_blocked`): an attached track is locked (`locked_item`); an arc ends on the centre (`arc_attached`); moving the end would make a track zero length (`zero_length_after_drag`); a same-net track end lies inside the via copper but not on the centre (`off_centre_attachment`), because it is unclear whether it should follow.
   - Each attached end moves by the same displacement as the via.
4. Without dragging, tracks are untouched and a note says so.
5. Run A-RTE-02 on the moved vias and the dragged track segments.
6. Apply all items in one commit / one write; read back positions, sizes and dragged ends.

## A-RTE-07. Stitching vias

Inputs after validation: net N, via diameter D (r = D/2), drill d, extra clearance c, pitch p, edge margin m, strategies.

- **Pre-checks:** d < D; D ≥ board minimum via diameter; d ≥ board minimum through-hole; (D − d)/2 ≥ board minimum annular width (minimums from `.kicad_pro` rules; absent minimums are not checked). A closed board outline must exist.
- **Usable area:** the outline polygon (arcs flattened conservatively). A candidate centre must lie inside the outer loop, outside every inner cut-out, and at least m + r from every outline edge. This replaces any bounding-box approximation.
- **Obstacles**, all copper layers together (a through via spans the stack):
  - Other-net tracks: capsule of half-width w/2. Arcs: chain of chords on a radius enlarged so the chain encloses the true arc.
  - Other-net vias: disc of their diameter.
  - Other-net pads: their real shape (preferred) or, if unavailable, the circle through their corners.
  - Every drilled hole on any net (vias, plated and unplated holes): centre distance ≥ d/2 + hole radius + board hole-to-hole minimum (0.25 mm if unset).
  - Rule areas forbidding vias (board-level and footprint-owned).
  - Vias accepted earlier in this call: centre distance ≥ D + c.
- **Acceptance:** distance from candidate centre to an obstacle edge ≥ r + c (for tracks: r + w/2 + c from the segment).
- **Candidates:** `around_references`: for each named footprint, a (2k+1)×(2k+1) lattice of pitch p centred on its anchor (k = `reference_radius`), generated first. `grid`: a lattice of pitch p from the usable area's top-left corner, column-major; also generated when only `in_zones` is requested. `in_zones` is a filter on all candidates: keep a point only if it lies inside the current fill of a zone of net N (if fills are absent, inside the zone outline, with a note).
- **Selection:** greedy in candidate order until `max_vias`; count skips by reason.
- **Optional DRC verification (during planning):** write a temporary copy of the board with the accepted vias added plus copies of `.kicad_pro`/`.kicad_dru`; run kicad-cli DRC (refill zones when supported, all track errors reported). Remove from the plan every new via named by a clearance-type violation (clearance, hole clearance, hole-to-hole, items not allowed, shorting items, copper-edge clearance, drill out of range, via diameter, annular width), recording `{x, y, rule}`. kicad-cli caps violations per type; while a clearance-type category is at its cap and the last pass removed vias, run again. Stop when no category is capped, nothing was removed, or the time budget (480 s) is spent; then add `drc_note`. Without zone refill support, ignore zone-related violations and note it.
- **Plan revision:** hash of board revision, inputs and the final via list. Apply recomputes and compares (`stale_target` on mismatch; the DRC pass is not re-run when the revision matches).
- **Apply:** free through vias on N, one commit / write.

## A-RTE-08. Zone creation and rule areas

- Validate the polygon: ≥ 3 vertices, finite, pairwise distinct, non-zero area, no two non-adjacent edges touch or cross. A closing vertex equal to the first is dropped.
- Default copper-zone outline: the board's single closed outer Edge.Cuts loop (lines and arcs chained within 1 µm; arcs flattened with chord error ≤ 5 µm). Several outer loops, an open loop or no outline → `plan_blocked` (`no_board_outline`).
- Copper zone: net, one layer, clearance, minimum width, priority, name, pad connection (`thermal`/`solid`/`none`), fill mode. Live: create in one commit, then ask KiCad to refill (separate step; failure is a warning). File: write a zone block without filled polygons (KiCad fills on open or via `refill_zones`).
- Rule area: name, layers, outline, keepout flags (copper fill, tracks, vias, pads, footprints). After creation, read back and compare type, layers, name, flags and outline; outline equality allows either winding and any start vertex, tolerance 1e-6 mm. Live mismatch → delete the created zone (compensation) and report `readback_mismatch`; if that cannot be proven, `outcome_uncertain`.

## A-RTE-09. Net-class storage and resolution

KiCad facts (9 and 10): net classes live in `.kicad_pro` under `net_settings`:
- `classes[]`: objects with `name`, `priority` and mm settings (`clearance`, `track_width`, `via_diameter`, `via_drill`, `microvia_diameter`, `microvia_drill`, `diff_pair_width`, `diff_pair_gap`, `diff_pair_via_gap`, plus schematic and colour keys). Non-Default classes may omit settings; omitted settings come from Default.
- `netclass_patterns[]`: `{netclass, pattern}`. KiCad matches a pattern against the whole net name both as a wildcard (`*`, `?`) and as a regular expression; a net matches if either interpretation matches.
- `netclass_assignments`: net → class list, rebuilt by KiCad from schematic net-class directives when the board is updated from the schematic.

Resolution for a net:
1. Collect the classes that apply: from `netclass_assignments` and from every matching pattern.
2. For each setting, take the value from the applicable class with the best priority (lowest number) that defines it; if none does, from Default.
3. A net with no applicable class gets Default.

Reporting (`get_netclasses`): each class's settings resolved against Default, `inherits` listing the settings taken from Default, matched board nets, orphan patterns (class missing), unmatched patterns (no board net matches; null if the net list is unavailable).

Default completeness: whenever `Default` is written, missing keys are filled with KiCad's defaults without touching present keys — priority: maximum integer; clearance 0.2; track width 0.2; via 0.6/0.3; microvia 0.3/0.1; pair width 0.2, gap 0.25, via gap 0.25; schematic wire width 6 and bus width 12 (mils, KiCad's units for these keys); line style 0; colours transparent; empty tuning profile where the format has one. (Values to be confirmed against KiCad 10's defaults table.)

New class: store `name`, `priority` and only the supplied settings. Default priority: one more than the highest existing non-Default priority (0 if none).

All `.kicad_pro` writes: parse JSON, modify, serialise with the original key order and two-space indentation KiCad uses, atomic write with revision check.

## A-RTE-10. Exact-match net-class patterns

- Goal: one `netclass_patterns` entry that matches exactly one net name under both KiCad interpretations.
- Build the pattern from the net name: precede each of the regular-expression metacharacters `\ . ^ | ? * + ( ) [ ]` with a backslash; write `{`, `}` and `$` as single-character bracket classes (`[{]`, `[}]`, `[$]`), because KiCad's regex engine does not accept a backslash-escaped brace and a backslash-dollar at the end may be read as an anchor. Other characters stay literal.
- Under the wildcard interpretation the escaped pattern contains literal backslashes or brackets, which no real net matches, so the regex interpretation decides.
- Before adding, look for an existing entry for the same net in any form (escaped, raw, or a known older escape form). If found, change its class in place; never leave two entries for one net. If the entry already names the class, write nothing.
- Expected: `HV+` stored as `HV\+`; `HV` is unaffected; `~{RESET}` stored with bracketed braces.

## A-RTE-11. Copy routing pattern

- **Region mode:** region R = normalised source rectangle; offset = destination − (x1, y1).
- **Group mode:** pairs (source_i, target_i). All pairs must have the same side and the same rotation difference of zero (target rotation = source rotation), and target_i.position − source_i.position must be the same vector for every pair within 0.001 mm; otherwise `plan_blocked` (`inconsistent_target_offset`). Offset = that vector. R = bounding box of all source pads grown by `margin`. Derived net map: for each source footprint and each pad number, source pad net → target pad net (same pad number); a source net mapping to two different target nets → `plan_blocked` (`net_map_conflict`). Explicit `net_map` entries override derived ones. Items whose net is not a source-pad net are skipped (`skipped_net_filter`), which prevents copying unrelated copper such as a ground network that passes through the region.
- **Selection:** tracks with both endpoints (and arc mid point) inside R; vias whose centre is inside R (when `include_vias`). Items crossing the boundary are counted in `partly_inside_not_copied`.
- **Transform:** translate by the offset; remap nets through the map (region mode: unmapped nets keep their name); keep layer, width (or `track_width`), via diameter, drill, type and start/end layers; new UUIDs; unlocked.
- **Checks:** every destination net must exist (A-RTE-01); skip a copy that exactly duplicates an existing same-net item at the destination (`skipped_duplicates`); run A-RTE-02 on the rest.
- **Plan/apply:** plan revision = hash of board revision, inputs and the planned item list. Apply in one commit / write.

## A-RTE-12. Layer resolution

- Accept a canonical name or the board's user name for an enabled layer; output canonical plus `layer_name` when different.
- Copper layers enabled on a board are read from its layer table (file) or the live board's enabled layer set (IPC).
- Errors as in routing.md convention 6.

## A-RTE-13. Freerouting discovery and probe

- JAR resolution order: tool argument `jar_path` (used only if it exists; no fallback search) → `OKM_FREEROUTING_JAR` → config `freerouting.jar_path` → search.
- Search order (depth limit in brackets): directories named in KiCad's third-party path environment variables for KiCad 10, 9, 8 [5]; KiCad plugin-and-content-manager plugin directories for 10.0, 9.0, 8.0 under the user's KiCad documents and data directories, per OS [5]; the current working directory [0]; `/usr/local/lib/freerouting`, `/opt/freerouting` [3]; each `PATH` entry [1]. A match is a `.jar` whose name contains "freerouting" (case-insensitive). Within a directory: sorted order, files before subdirectories, symlinked directories not followed. If several match, prefer the highest version found in the file name.
- Required Java: read the JAR manifest's main class and that class file's header; release = class-file major version − 44, floor 21; if unreadable, 21.
- Java search: `JAVA_HOME/bin`, `PATH`, common per-OS install locations; first whose `-version` major meets the requirement.
- Probe: `java -version` and `java -jar <jar> --version` (10 s each). CLI interface is available when the version call succeeds. With `probe_mcp`, start the JAR headless with its API and MCP servers enabled on loopback, authentication disabled, MCP over stdio, GUI off, analytics off; complete the MCP initialise handshake (30 s) and list tools; require the job tools for session creation, job enqueue, input upload from a local file, job start, job detail polling and output download, with the argument shapes expected (session id in the enqueue body, job id as path parameter). Shut the child down within 3 s, killing it if needed.

## A-RTE-14. Freerouting routing job

**Validation:** JAR exists; input is an existing `.dsn`; output ends `.ses` and does not exist; `max_passes` 1–100; `overall_timeout_seconds` 10–86400; `job_timeout_seconds` 0–86400; `cli`-only options rejected with `mcp`.

**Router time budget** (when `job_timeout_seconds` not given): margin = clamp(overall/10, 60, 120) s; ceiling = overall − margin; budget = ceiling if ceiling ≥ margin, otherwise none. An explicit value is capped at the ceiling; 0 means none; a budget under 1 s is dropped. Example: overall 300 → 240; 1800 → 1680; 100 → none.

**MCP interface:** create a session; enqueue a job in it; upload the DSN by absolute path; if any settings were requested, update job settings (`maxPasses`, optimiser enabled, job timeout as `HH:MM:SS`) — if the settings tool is missing, fail with `unsupported_capability`; read the job settings back where possible and report `honoured`; start; poll job details every 3 s until `COMPLETED` (`FAILED`/`CANCELLED` → `external_tool_failed`); download the output to a hidden temporary file beside the target. Session/job ids are accepted from `sessionId`/`session_id`/`id` and `jobId`/`job_id`/`id`, including JSON embedded in text content.

**CLI interface:** working directory = private staging dir. Arguments: design input (`-de <dsn>`), design output (`-do <tmp ses>`), GUI disabled, max passes (`-mp`) when given, thread count (`-mt`) when given, rules file (`-dr`) when `signal_layers` or `layer_trace_costs` are given, router job timeout (`--router.job_timeout=HH:MM:SS`) when a budget applies, each `router_settings` entry as `--router.<key>=<value>` (lists comma-joined), and the analytics-disable option. Rules file content: one inactive `layer_rule` per copper layer not in `signal_layers` (vias still pass); for costed layers, preferred-direction cost k and against-direction cost 2k; untouched layers are omitted. `router_settings` validation: keys of lower-case dotted words; scalar or non-empty scalar-list values; no newlines; keys that duplicate dedicated parameters (job timeout, max passes) are refused; thread keys refused when the caller runs several attempts. After the run, scan the engine log for keys it reports as unknown or not applied (`router_settings_rejected`) and for its "completed with timeout" marker (`time_budget_reached`; null when the log format is not recognised).

**Both:** overall timeout kills the child; stderr captured to `<ses>.stderr.txt` when non-empty. Validate the temporary SES: non-empty, ≤ 512 MiB, parses as an S-expression whose root is `session`. Publish with a create-new rename; remove the temporary file on every path.

## A-RTE-15. Specctra DSN export (OKM exporter)

**Source:** the exact board text: live serialisation through IPC when KiCad holds the board (`board_source` auto/live), else the saved file. `source_sha256` = SHA-256 of that text; `board_revision` per 00-architecture. If the board changes during capture (two snapshots differ) → `stale_target`.

**Supported profile** (anything else → `plan_blocked: unsupported_profile` with one reason per violation; never approximate):
- Copper layers: 2 (F.Cu, B.Cu) or 4 (F.Cu, In1.Cu, In2.Cu, B.Cu). Inner layers whose stack type is `power` are exported as planes and must carry exactly one zone each whose net becomes the plane net.
- Footprints: at least one; on either side; unique references; every footprint with pads; no footprint-local clearance overrides; at least one pad on a net. Repeated pad numbers within a footprint are allowed and given distinct DSN pin names (number plus an occurrence suffix).
- Pads: circle, rectangle, rounded rectangle, oval; SMD on one outer layer, or through-hole with round or oval drill; no custom-shape or per-layer padstacks.
- Outline: one closed Edge.Cuts outer loop of lines and arcs (arcs flattened within 5 µm); inner closed loops are exported as keepouts on all layers; open or crossing geometry refused.
- Zones: copper zones outside plane layers → refused unless `zone_policy: ignore` (then omitted with a warning). Rule areas that forbid tracks and/or vias → keepouts (every outline, every listed copper layer; both forbidden → `keepout`, tracks only → `wire_keepout`, vias only → `via_keepout`); rule areas forbidding only fill or footprints are ignored for routing.
- Existing routing: no arcs; straight tracks and vias only if locked; locked tracks on copper with non-zero length and a known net; locked vias through, round drill < diameter. Locked items are written as fixed (protected) wiring.
- Rules: `.kicad_dru` present → refused unless `custom_rules_policy: ignore` (warning: custom rules not represented). For every routed net, effective track width, clearance, via diameter and via drill must resolve (live: KiCad's per-net effective class; file: A-RTE-09); via drill < diameter.
- Edge clearance E from `.kicad_pro` `min_copper_edge_clearance` is required (missing → `missing_copper_edge_clearance`); any pad copper closer than E to the outline → `pad_too_close_to_edge`. E is encoded as a boundary clearance so the router keeps copper ≥ E from the outline; if the target Freerouting cannot honour boundary clearance classes, fall back to insetting a convex boundary by (E − default clearance) when every pad stays inside, else refuse. SES planning re-checks E (A-RTE-17).
- All coordinates finite and inside KiCad's coordinate range.

**Net selection:** `route_nets` (wildcards, case-sensitive; empty = all) then minus `exclude_nets`. Unselected nets are left out of the network section (their pins remain as obstacles); their locked copper stays fixed wiring; their unlocked copper causes the normal refusal.

**Lowering:** units µm, resolution 10 per µm; padstacks one per unique (shape, size, layers, drill); one image per footprint (pins named `<pad number>` with occurrence suffix where repeated) placed with side and rotation; components and places; nets with their pins as `<reference>-<pin>`; routing classes grouping nets with identical rule tuples, numbered in stable sorted order, each with width, clearance and via padstack; boundary; keepouts; planes; fixed wiring. Names are quoted when empty, starting with `#`, or containing whitespace, parentheses, quotes, `%`, `{`, `}` or `-` other than first.

**Determinism:** every collection sorted by a stable key; numbers formatted canonically. Same board revision and inputs → byte-identical DSN and manifest. The DSN is re-parsed before writing.

## A-RTE-16. Reverse manifest

JSON written beside the DSN (default `<dsn>.okm.json`), create-new, as a pair with the DSN. Contents: `schema_version: 1`; canonical board path; `source_sha256`; `board_revision`; `coordinate_unit: "um"`, resolution; profile record (copper layer count, plane layers, pad shapes used, locked track and via counts with their UUIDs, zone policy, custom-rules policy, outline description, edge clearance and its source); layer map (KiCad canonical ↔ DSN name); components (reference, UUID, image, position, rotation, side, pins with pad number, DSN pin name, net, padstack); nets (board name ↔ DSN name, pins, class); classes (width, clearance, via padstack); padstacks with purpose `pad` or `via` and geometry; nets left out.

## A-RTE-17. SES validation (plan)

All before anything changes:
- **Manifest:** schema 1, units µm, resolution 10; recorded board path resolves to the requested board; current board text hashes to `source_sha256` (else `stale_target`, "board revision changed"); locked track/via inventory equals the recorded UUID sets; the board still has no routed arcs and no unlocked routing; layer, net and padstack names non-empty and unique; nets have complete pin lists.
- **SES structure:** each expected section once, no unknown children; the session's base design equals the DSN stem or the session id; resolution unit `um` with a positive integer value.
- **Placement:** every manifest component appears at most once and, if present, at the unchanged position, rotation and side (else `placement_changed`); no unknown components.
- **Via library:** each via padstack is round, through, matches a manifest via padstack geometry, covers the copper layers once each.
- **Network:** every net maps to a manifest net (else `unknown_net`); wires are single paths or quarter-arcs; no zero-length or duplicate segments; vias match their enclosing net and a known padstack; all coordinates finite, in range, on whole µm.
- **Rules:** every wire width ≥ the effective class width of its net minus 1 µm (`wire_below_netclass_width`); all wire and via copper inside the outline (`copper_off_board`) and at least E from it (`copper_edge_clearance`).
- At least one route primitive (`no_route_primitives`).
- Map DSN names back to board names through the manifest (this makes leading-`/` repairs unnecessary). Report `nets_routed` and `nets_unrouted` (selected nets with no wiring).
- **Plan revision:** hash of `source_sha256`, SES bytes hash, manifest hash and the planned item list.

## A-RTE-18. SES apply, DRC gate and compensation

1. Recompute the plan (A-RTE-17); its revision must equal `expected_plan_revision` (`stale_target`).
2. If `candidate_output` is given, it and its `.drc.json` sibling must not exist.
3. **Live path:** snapshot the board text ("before"); confirm the locked inventory; build items (tracks, arcs, vias with exact net, layer, width, diameter, drill; vias marked free); snapshot again and abort if it changed; create all items in one commit; the commit must return exactly one id per requested item; read back track, arc and via totals = locked + planned.
4. **File path (board closed):** build the new board text in memory (items appended with new UUIDs); do not write yet.
5. **Candidate:** write the post-import board text to the candidate path (or a private temp dir), with copies of `.kicad_pro` and `.kicad_dru` renamed to the candidate's stem so the same rules apply. Run kicad-cli DRC with zone refill when plane layers exist or zones are present (`zones_refilled`). Parity is not judged (`schematic_parity: null`).
6. **Gate (`imported_errors`):** fail when any error-severity violation lists an item whose UUID is one of the created items (file path: UUIDs assigned in step 4). DRC that cannot run also fails the gate. `drc.clean` is true only with zero violations and zero unconnected items, else false; null when not run.
7. **On gate pass:** live — keep the commit, do not save; file — atomically replace the board file (revision check against the read).
8. **Compensation (live, any failure after creation):** delete exactly the created ids in one commit; verify the board text equals the "before" snapshot byte for byte; remove candidate files unless the caller asked to keep them for a failed gate (`candidate_output` given: kept, path reported). If deletion fails or the board does not match "before", report `outcome_uncertain` naming the remaining ids.
9. `next_step`: `refill_zones` when planes or pours exist; then `run_drc` (with `sync_live_board` when live) for parity.

## A-RTE-19. One-shot autoroute and best-of-N

1. Export (A-RTE-15) into a private staging dir.
2. For attempt i of N: max passes = `max_passes` when N = 1, else `pass_schedule[(i − 1) mod len]`; force a single router thread when N > 1 so attempts are comparable; run A-RTE-14 with the per-attempt timeout; record status and timing. A failed or timed-out attempt is recorded and skipped; if N = 1, its failure is the call's failure.
3. Score each produced SES by parsing it: routed nets = selected nets with at least one wire; score = routed_nets × 1000 + wire count + 50 000 when `target_nets` is non-empty and all are routed. Also count vias. Ties go to the earlier attempt.
4. Plan the best SES (A-RTE-17). If it fails validation, try the next best; record why each was rejected.
5. `apply: false` → return the plan and `plan_revision`. Artifacts are copied to `keep_artifacts` when given; without it they are deleted and the response says that a later `apply_specctra_ses` needs `keep_artifacts`. No folder is created in the project. `apply: true` → A-RTE-18.
6. Remove the staging dir unless artifacts are kept.

## A-RTE-20. Zone refill

- **Live:** ask KiCad to refill all zones (or the listed zones when the IPC call supports a zone list; probed). KiCad acknowledges then reports busy; poll read-only status every 50 ms up to `timeout_seconds`, retrying only the typed busy status. The board is not saved.
- **File (board provably closed, `file_only` rules):** run kicad-cli's DRC with zone refill and board save options, only when the installed kicad-cli advertises both (probe `--help`) and its major version matches the board's format generation (a KiCad 10 kicad-cli must not rewrite a KiCad 9 file into 10 format). Otherwise `unsupported_capability` (`cli_zone_fill_save`). Revision-check before and verify after: the file changed only in zone fill data (other content equal after normalisation), else `outcome_uncertain`.
- Never use an in-process filler.

---

## A-VER-01. ERC run and root selection

1. Resolve the root: from `project`, the root schematic `<project stem>.kicad_sch`. From `schematic`: if a project file in the same directory names it as root, use it; if it is a sub-sheet reachable from the project's root, refuse `invalid_argument` (`not_root_sheet`, naming the root); if no project owns it and it contains hierarchical labels, refuse (`loose_sheet_with_hierarchical_labels`), because its ports would all be reported as unconnected.
2. Run `kicad-cli sch erc --format json --output <temp> <root>`, adding the option that includes excluded violations when `include_exclusions` (KiCad 8+ flag for exclusion severity). A non-zero exit is expected when violations exist and is not a failure by itself.
3. Failure: no output file, empty file, timeout, or a report without the per-sheet structure (`sheets` list, each with a `violations` list; empty lists are valid and mean clean) → `external_tool_failed`.
4. Flatten violations from every sheet, recording sheet path and page. Apply coordinate correction (A-VER-02) and the severity filter (A-VER-07).
5. Status: `incomplete` when `include_exclusions` was requested and exclusions could not be checked; otherwise `violations` when any error or warning remains after exclusions, else `clean`. Withheld coordinates do not affect status.

## A-VER-02. ERC coordinate correction

- KiCad fact: kicad-cli's ERC JSON from 8.0 up to and including 10.0.6 writes positions 100× too small; fixed in 10.0.7. DRC JSON is not affected.
- Use the KiCad version stamped inside the report, parsed strictly as `major.minor.patch`.
- Stamp < 10.0.7 → multiply every position by 100 (`corrected`, `scale_applied: 100`). Stamp ≥ 10.0.7 → unchanged (`verbatim`). Missing or unparseable stamp, or a development stamp (minor 99) → `withheld`: `pos` null, raw values in `kicad_reported_pos`.
- Lengths inside description text are never rewritten.

## A-VER-03. ERC exclusion classification

- Project ERC exclusions are stored in `.kicad_pro` (`erc.erc_exclusions`). Each entry identifies a violation (rule type, positions/item UUIDs) and, in newer KiCad, carries a comment.
- Parse each entry. Unparseable → `unrecognized`. Matches no violation in the report's excluded set → `stale`. Matches, with an empty comment → `missing_reason`; with a non-empty comment → `accepted`.
- Excluded violations from the report are listed in `hidden_violations` with the matching entry's status; if the project file cannot be read or entries cannot be matched, their status is `unverified` and `run_erc.status` is `incomplete`.

## A-VER-04. DRC execution and live sync

- Command: `kicad-cli pcb drc --format json --units mm --output <temp> [--schematic-parity] [--refill-zones] [--all-track-errors when needed] <board>`. Option support is probed once per kicad-cli executable from `--help` and cached.
- Always request parity when `schematic_parity` is true; without it, KiCad still writes an empty parity list that would read as "checked, nothing found", so when parity is not requested report it as null.
- Sync matrix:
  - No sync, board not held by KiCad: saved-file DRC; no IPC contact except a read-only check whether KiCad holds the board.
  - No sync, board held by KiCad: DRC on a live copy (the board as text from `SaveDocumentToString`, written into a private temporary folder with the project's saved `.kicad_pro` and `.kicad_dru` and its other inputs linked; verification.md convention 8), `checked_source: live_copy`. When no copy can be made, saved-file DRC with `unsaved_editor_changes_not_checked` when KiCad's board differs from the file (or could not be compared).
  - `sync_live_board`: bind the exact open board (pcb.md); ask KiCad to save it; verify the saved file equals KiCad's own serialisation (S-expression comparison ignoring footprint `version`/`generator`/`generator_version` metadata); run DRC; verify the file did not change during DRC (else `stale_target`). One save, no retries of mutating steps.
- Failure handling: wrong/ambiguous target before mutation → structured error, no DRC; save not provable → `outcome_uncertain`, DRC not run; DRC failure after save → error carrying `source_evidence` (the save happened). This is a barrier, not a lock: callers finish other edits first.
- `output`: refuse aliases of design files and directories before any mutation; write atomically; on failure after a completed run, return the error with `source_evidence`.

## A-VER-05. DRC report parsing, categories and parity

- KiCad reports three lists: `violations`, `unconnected_items`, `schematic_parity`. A list absent from the report → category null and listed in `categories_not_reported`.
- Each entry → `{category, rule (KiCad rule key, e.g. clearance), severity (default error), description, items[{description, uuid, pos}], pos = first item's pos}`.
- Counts: `by_rule`, per category, per severity.
- Parity "not run": KiCad looks for `<board stem>.kicad_sch` beside the board. When kicad-cli's stderr says it could not fetch the schematic netlist and the parity list is empty, parity = null with `schematic_parity_diagnostic {expected_schematic, exists}`. A non-empty parity list is always kept.
- Status: `incomplete` if any requested category is null; else `violations` if any error-severity entry in any category or any unconnected item; else `clean` (warnings alone keep `clean` but are counted).

## A-VER-06. DRC item ownership

- Only when items exist. Parse the checked board file once and index UUID → identity: node kind (`pad`, `segment`, `arc`, `via`, `zone`, `fp_line`, `gr_line`, …), single layer if it has one, owner (`board` or the footprint with reference and UUID).
- Per item: no UUID → `uuid_missing`; one index hit → `resolved`; none → `not_found`; several → `ambiguous`; board unreadable → `unavailable`.
- Never infer owners from description text.

## A-VER-07. Severity filter

Ranks error > warning > info. Keep entries at or above the requested level. `run_drc`/`run_erc` truncate to `limit` after filtering (`shown`, `truncated`, `filtered_count`); `get_drc_violations` does not truncate unless asked.

## A-VER-08. Design-rule keys

- Edit `board.design_settings.rules` in `.kicad_pro`; field names equal KiCad's keys (listed in verification.md). Create missing `board`, `design_settings`, `rules` objects. Refuse non-object roots/sections.
- Report old and new values per key; write nothing when unchanged.

## A-VER-09. Predefined sizes

- Keys `board.design_settings.track_widths` (mm list), `via_dimensions` (`{diameter, drill}` list), `diff_pair_dimensions` (`{width, gap, via_gap}` list).
- KiCad fact: the first entry of each list is the "use net class value" sentinel (0 / all zeros). Always store it first; reject caller zeros.
- Validate finite positive values, drill < diameter; de-duplicate keeping first occurrence; replace only lists passed.

## A-VER-10. Custom-rules file editing

- KiCad facts: `.kicad_dru` beside the board with the same stem; content `(version 1)` followed by `(rule "<name>" (layer "<layer>")? (condition "<expr>")? (constraint <kind> (min <v>mm))…)`; `#` starts a comment to end of line; when several rules apply, later rules take precedence; KiCad ignores a file it cannot parse.
- Parse check before any write: a tokeniser that respects quoted strings (with escapes) and `#` comments must find balanced parentheses and well-formed top-level `version` and `rule` forms. Failure → `plan_blocked` (`rules_file_unparseable`), nothing written.
- Rule replacement: locate a rule by its exact name token and its matching closing parenthesis (quote-aware); replace the span in place; insert new rules after a blank line at the end; removal deletes the span and one following blank line.
- `later_rules`: after writing, list rules that appear after ours and constrain the same kind (on any or the same layer).
- Write atomically with revision check.

## A-VER-11. Voltage-graded clearance rules

- Potential: range [lo, hi]; a number v means [v, v]; negatives allowed.
- Working voltage between A and B: max(|A.hi − B.lo|, |B.hi − A.lo|); for fixed nodes |Va − Vb|. An explicit pair overrides it (two distinct listed classes, voltage ≥ 0).
- Spacing table: non-negative values; sorted by `up_to`; duplicates refused; clearance and creepage non-decreasing; once a row has creepage, all higher rows must. A voltage uses the first row with `up_to` ≥ voltage; above the last row → error (no extrapolation).
- Plan: one rule per unordered class pair (input order); if `other_nets_voltage` is not null, one per class versus all nets in none of the listed classes.
- Rendering: pair rule condition "A in class X and B in class Y" using KiCad's net-class test (matched in either order by KiCad); constraints `clearance` and, when present, `creepage`. Catch-all: "A in class X and B in none of the listed classes", plus "B's net name is not an `unconnected-*` net" when requested. A `#` comment before each rule states the voltage and its source. Lengths with up to 4 decimals, trailing zeros removed. Deterministic unique names with an `okm_hv_` prefix.
- File: the block sits between fixed begin/end comment markers and is always at the end of the file (later rules win). Re-runs remove the old block and append the new; collapse runs of three or more newlines; empty or missing file gets `(version 1)`. Parse check per A-VER-10; a begin marker without end → refuse.
- Version gate: the kicad-cli used for DRC must be ≥ 9.

## A-VER-12. Clearance measurement

- **anchor:** Euclidean distance between footprint positions.
- **courtyard:** transform each footprint's authored courtyard (front or back courtyard layer per side) to board space; take axis-aligned boxes; overlap → 0 and `overlaps: true`; else √(gx² + gy²) of the separating gaps. Missing or malformed courtyard → `available: false` with `reason_code` and `unavailable_reference`; opposite sides → `applicable: false`. Pads or anchors are never substituted.
- **copper:** build exact copper shapes (A-RTE-02 models; zones from current fill polygons) on each shared copper layer (or `layer`); distance = minimum edge-to-edge distance over shared layers; report closest points and layer. Required clearance = max(effective class clearance of each net, board `min_clearance`); same-net pairs → `meets_requirement: null`. Custom rules are not evaluated (stated in `note`).

## A-VER-13. Via net audit

1. Parse vias from the saved board text: check one balanced `kicad_pcb` form; read the layer table and (KiCad 9) the net table; for each top-level via record UUID (or legacy timestamp id), position, start/end layer names, net name (resolving codes through the net table), drill. Skip footprints and zones for speed.
2. Reference: an existing file is used directly. Otherwise refuse empty or `-`-prefixed values; find the git top level of the board; resolve `<rev>^{commit}` with end-of-options protection; extract the board's repository-relative path at that commit into a private temp file.
3. Match: by UUID first; then remaining vias by exact (x, y, start, end) in file order. Unmatched current vias → added; unmatched reference vias → removed.
4. Report net changes (with match method), a transition histogram, and UUID-matched vias whose position changed.

## A-VER-14. PCB readiness gate

- Resolve the root schematic and board from the project.
- Run each requested check independently; a check's own failure to execute makes it `blocked`, never `pass`.
  - `erc`: A-VER-01 with exclusions; fail when any active error-severity violation remains.
  - `erc_exclusions`: fail when any exclusion is `missing_reason`, `stale` or `unrecognized`; blocked when exclusions could not be checked.
  - `schematic_board_sync`: run `update_pcb_from_schematic` as a dry run (pcb.md); fail on any planned addition, removal, net change, or diagnostic of conflict type (including footprints the planner would hold back); blocked when the planner cannot run (e.g. the live board is required and unavailable).
  - `drc`: A-VER-04/05 with zone refill; fail on any error-severity design-rule violation; blocked when any category is null.
  - `unconnected`: fail when unconnected items > 0; blocked when null.
  - `schematic_parity`: fail when parity findings > 0; blocked when parity is null.
  - `board_outline`: fail when there is not exactly one closed outer Edge.Cuts loop.
  - `zones_filled`: fail when any copper zone in the board that will be fabricated (the saved file, or the live board when synced) has no fill polygons; blocked when fills cannot be read. Detecting fills that are present but out of date is not required in this version.
- Gate: blocked > fail > pass (A-VER-16). `verdict`: blocked → INCOMPLETE, fail → NOT READY, pass → READY. Checks not requested count as blocked for the verdict.
- Evidence per check: tool used, counts, report KiCad version, file revisions read.

## A-VER-15. Structural file validator

- **Single string-aware scan:** track line and column (characters). Quoted strings skipped whole with backslash escapes (an escaped newline still advances the line); an unterminated string → `unterminated_string` at its start and the scan stops. `(` opens a node (name = following atom; record position, depth, parent). `)` with nothing open → `unbalanced_close`. Each form still open at end → `unclosed_form` at its opening. Non-whitespace after the root closes → `trailing_content` once.
- **Root check:** first node must be `kicad_sch` (schematic) or `kicad_symbol_lib` (library); no nodes → `empty_file`; else `wrong_root`.
- **Indentation divergence:** when the file has tab-indented lines, for each node that starts a line with pure-tab indentation (excluding nested nodes at column 1, which are legal hand edits), the first whose tab count differs from its depth → `indent_depth_mismatch`. This locates paren errors that cancel out.
- **Stop early:** if the scan or root check found anything, skip semantic checks (`semantic_checks_ran: false`); kicad-cli still runs.
- **Schematic semantics:** `orphan_fragment` (property, effects, hide, at, font or justify directly under the root); `item_in_sheet_instances` (inside `sheet_instances` only `path` children, and `page` inside those; report once at the outermost misplaced item); `reference_mismatch` warning (a placed symbol's Reference property differs from every instance reference of the current project on a sheet path the project hierarchy actually reaches; symbols without reachable entries and other projects' data are ignored); `missing_lib_symbols` warning (symbols placed, no `lib_symbols`).
- **Library semantics:** `orphan_fragment` under the root, or effects/hide/at/font/justify directly inside a symbol; `unnamed_symbol`; `duplicate_symbol` warning (first kept); `escaped_unit` warning (top-level `<stem>_<digits>_<digits>` where `<stem>` is also top-level); `unit_name_mismatch` error (a unit symbol not prefixed `<parent>_`).
- **kicad-cli confirmation:** copy only the target file into a private temp dir (skip above 64 MiB); run kicad-cli's schematic or symbol upgrade command on the copy with that dir as working directory; record exit code and first 2000 characters of output; if it rejected the file and the scan found no error, add `kicad_cli_rejected`.
- Sort issues by line then column; `valid` = no errors.

## A-VER-16. Evidence-gated verdicts

Verdict-issuing tools rank results blocked > fail > pass, where blocked means a check never ran or its result could not be read (A-X-06). A missing outline, an unrecognised report, a crashed kicad-cli, a null category, or partial coverage can never produce a pass. Applies to `run_erc.status`, `run_drc.status`, `get_drc_violations.status`, `check_pcb_readiness`, and to review-domain tools that consume these results.

---

# Part 6. Libraries and parts sourcing


Approach, constraints and expected results. No code. Numbers given are either KiCad conventions or OKM choices that tests check.

---

## A-LIB-01 KiCad configuration and stock-library discovery

**Goal.** Find (a) the user's KiCad configuration directory holding the global tables and `kicad_common.json`, (b) the stock symbol, footprint, 3D-model and template directories, (c) the third-party (PCM) directory, for KiCad 9 and 10 (11 best effort) on Windows, macOS and Linux.

**Configuration directory.**
1. If KiCad's own `KICAD_CONFIG_HOME` is set, use only `<KICAD_CONFIG_HOME>/<ver>` (KiCad itself reads only that location when it is set).
2. Otherwise the base is: Windows `%APPDATA%\kicad`; macOS `~/Library/Preferences/kicad`; Linux `$XDG_CONFIG_HOME/kicad` when that variable is absolute, else `~/.config/kicad`.
3. `<ver>` is chosen from `11.0` (only if the detected KiCad major version is 11), `10.0`, `9.0`: prefer the directory matching the KiCad version detected by the version adapter; otherwise the newest that exists. Only one version directory is read; a `9.0` table is never merged with a `10.0` table.

**Global table for reading.** `<config>/<ver>/sym-lib-table` or `fp-lib-table`. When it does not exist (KiCad installed but never started), read the stock table shipped in KiCad's template directory instead and report `global_table_source: kicad_template`. **For writing**, never fall back and never create: a newly created global table would make KiCad skip its first-run setup and leave the user without stock libraries.

**Stock data roots** (each yields `symbols/`, `footprints/`, `3dmodels/`, `template/`):
- Environment overrides first: `KICAD10_SYMBOL_DIR`, `KICAD9_SYMBOL_DIR` (and `…_FOOTPRINT_DIR`, `…_3DMODEL_DIR`, `…_TEMPLATE_DIR`), version matching the detected KiCad first.
- macOS: `KiCad.app/Contents/SharedSupport` in `/Applications/KiCad/`, `/Applications/`, then the `~/Applications` equivalents (paths compared by device+inode, since the file system is usually case-insensitive); then `/opt/homebrew/share/kicad`, `/usr/local/share/kicad`.
- Linux: `/usr/share/kicad`, `/usr/local/share/kicad`, `/opt/kicad/share/kicad`, system and per-user Flatpak export paths, the Snap path.
- Windows: `<install>\share\kicad`, with install roots from the uninstall registry entries whose display name mentions KiCad (HKLM, HKLM WOW6432Node, HKCU) and from child directories of the usual Program Files locations; newest version first, duplicates removed.
- The first existing directory of each kind wins.

**Moved app bundles (macOS).** If a table row holds an absolute path into a `KiCad.app` that no longer exists, keep the part after `Contents/` and retry it under each discovered bundle.

**Third-party directory.** `KICAD10_3RD_PARTY` / `KICAD9_3RD_PARTY` env when it names an existing directory; else the variable of that name in `kicad_common.json`; else `~/Documents/KiCad/<ver>/3rdparty` (Windows, macOS) or `~/.local/share/kicad/<ver>/3rdparty` (Linux).

**User path variables.** `environment.vars` of the chosen `kicad_common.json`; KiCad may write `null` there, which means "none".

**Expected results.** Same answers as KiCad's own library manager for the same environment; tests set `KICAD_CONFIG_HOME` and the `*_DIR` variables to temp directories.

## A-LIB-02 Library table parsing, nesting and URI expansion

**Parsing.** Parse the table with a real S-expression parser (string-aware, escape-aware). Rows are the direct `lib` children of the root (`sym_lib_table` / `fp_lib_table`); a parenthesis inside a quoted description can never create a row. Each row yields `name`, `type`, `uri`, `options`, `descr`, and the flags `disabled` / `hidden` when present. A row that does not parse is skipped with a warning; the rest of the table is still used. A table file that is absent counts as empty; one that exists but does not parse is an error for list tools and a skipped table (warning) for search tools.

**Variable expansion** of `${NAME}` in a URI. The map, highest priority first:
1. `KIPRJMOD` → the project directory (for a table given by path: the table's directory). In a global table without project context it stays unresolved.
2. User path variables from `kicad_common.json`.
3. The process environment.
4. KiCad's built-in variables (never in the environment): `KICAD{9,10,11}_SYMBOL_DIR`, `KICAD_SYMBOL_DIR`, `KISYSSYM` → stock symbol dir; `…_FOOTPRINT_DIR`, `KISYSMOD` → stock footprint dir; `…_3DMODEL_DIR` → stock 3D dir; `…_TEMPLATE_DIR` → template dir; `…_3RD_PARTY` → third-party dir.

After substitution expand a leading `~`. A relative result is resolved against the table's directory. A URI still containing `${…}` is unresolved: listed with `resolved_path: null`, `exists: false`, and `unresolved_variables`.

**Nested tables (KiCad 10).** A row of type `Table` points at another table file. Resolve its URI and parse that table, recursively, up to depth 4 (the top table is depth 0; deeper rows are skipped with warning `table_depth_limit`). Keep a set of canonical table paths already visited on the current chain: revisiting one is a cycle, skipped with warning `table_cycle`. Libraries reached this way carry `via_table`.

**Effective set.** Global rows (with nested rows expanded in place), then project rows. When a nickname occurs in both, the project row wins and the global one is reported `shadowed: true` by list tools and ignored by resolution. Within one table, a nickname occurring twice: resolution uses the first, editors refuse to touch it.

**Caching.** Parsed tables and expansions may be cached keyed by the revision of every file read (tables, `kicad_common.json`) and the relevant environment values. A change to any of them invalidates the entry on the next call.

## A-LIB-03 Item resolution (`Lib:Item`, derived symbols)

**Lib id test.** A string is a lib id when it contains `:`, contains no `/` or `\`, and the text before the first `:` is longer than one character.

**Footprints.** Nickname looked up in the effective set (project, then global). Found → `<resolved .pretty>/<Item>.kicad_mod`; if the file is missing there, that is `not_found` (do not continue searching). Nickname not in any table → stock footprint dir `<Nickname>.pretty/<Item>.kicad_mod`. Not found → `not_found` listing up to 20 known nicknames and the directories tried.

**Symbols.** Same order (project, global, stock directory). For each candidate location accept both layouts: single file `<Nick>.kicad_sym` (symbol is a direct child of the root with that exact name) and directory `<Nick>.kicad_symdir/<Item>.kicad_sym` (shard file). For a stock directory try the single file first, then the directory.

**One resolver.** Every tool (search, list, info, pins, placement in other domains) uses this one resolver, so a symbol found by search is always found by pin lookup.

**Derived symbols.** A symbol with `extends "<Parent>"` inherits the parent's units, graphics and pins; the parent is looked up in the same library (for a directory library: the parent's shard). Chains are followed to the root; a missing parent or a cycle stops the chain with warning `extends_unresolved`. Merging: child properties override parent properties of the same name; units and pins come from the root ancestor (KiCad allows a derived symbol to change only fields); unit names are reported with the child's name prefix. When a symbol is handed to another domain for embedding, sibling `extends` references are qualified with the library nickname as KiCad does.

**Suggestions on miss.** Up to 5 symbol names of the resolved library ranked by: case-insensitive equality, then shared prefix length, then Levenshtein distance ≤ 3; or, for an unknown nickname, up to 5 nicknames ranked the same way.

## A-LIB-04 Name matching and search ranking

**Footprint pattern.** Split the query on `*`; each piece is literal; the pieces must occur in order, case-insensitively, anywhere in the name (an implicit leading and trailing `*`). So `0.5` matches only a literal `0.5`, and `(` is harmless.

**Footprint ranking.** Match tier: `exact` (name equals query ignoring case, query without `*`), `prefix` (name starts with the first piece), `substring`, `metadata` (only description/tags matched, when enabled). Order by tier, then effective library order (project rows first, then global, table order), then name case-insensitively. `limit` is applied after ranking; `total_matches` is the full count. The library filter is applied before scanning.

**Symbol scoring.** Lower-case the query and every field. Sum the points of every rule that holds:

| Condition | Points |
|---|---|
| LCSC equals query (after LCSC normalisation, A-PRT-04, when the query is an LCSC id) | 1000 |
| name equals query | 500 |
| value equals query | 400 |
| name contains query | 100 |
| value contains query | 80 |
| MPN contains query | 70 |
| keywords (`ki_keywords`) contain query | 60 |
| description contains query | 50 |
| manufacturer contains query | 30 |
| category contains query | 20 |

Zero means no match. With `fields: name` only the name rules apply. Every library in the effective set (or those whose nickname contains the `library` filter) is scored completely; sort by score descending, then library order, then name; cut to `limit`. Unit sub-symbols are not candidates (structural parse: only direct children of the library root, or the shard's top symbol). Field sources: `Value`, `Description` (or legacy `ki_description`), `ki_keywords`, `Footprint`, `Datasheet`, `LCSC`, `Manufacturer`, `MPN` (or `Part`, `Manufacturer Part Number` by normalised key as in A-LIB-12), `Category`.

**Performance.** Parsed libraries may be cached by revision; the stock libraries (≈ 20 000 symbols) must be searchable in a few seconds cold and well under a second warm. A background warm-up may run but must never delay server readiness.

## A-LIB-05 Library-table editing

**Registration URI choice** (project scope; first rule that applies):
1. The library's canonical path is inside the project directory → `${KIPRJMOD}/<relative>`.
2. The project directory and the library share a git work tree (nearest ancestor containing `.git` is the same for both) → `${KIPRJMOD}/<relative with ../ segments>`.
3. Otherwise the absolute path.
Separators are written as `/`; Windows extended-length prefixes (`\\?\`) are stripped. Global scope always writes the absolute path.

**Registration states.** Parse the table. If the nickname occurs twice → refuse. If absent → insert a new row as the last child of the root (`inserted`). If present: without `replace_existing` → `unchanged` (report `existing_uri`; warn when it differs); with it and the same URI → `unchanged`; with a different URI → replace only the `uri` child's value (`updated`); other children untouched. If the root names the other table kind → rewrite only the root token (`repaired_table_root`). Nothing is written when the bytes would be identical. A missing project table is created with root, `(version 7)` and the row, using create-new semantics. Global tables are only edited, never created.

**Row removal.** Locate each target row by parse; remove the row's text span; if the row's span plus surrounding whitespace occupies whole lines, remove those lines. Re-parse the result: it must have the same root and exactly the expected rows left, otherwise refuse.

**URI replacement.** Replace the value of the row's `uri` child only, escaping backslash first then double quote. Re-parse and read back: the stored URI must equal the requested one.

**Writes.** Guarded atomic write; existing newline style kept; new rows indented like their siblings.

## A-LIB-06 Structural, byte-preserving edits of library files

Applies to `.kicad_sym`, `.kicad_mod`, and library tables.
1. Read the file once; record its revision. Validate every argument before any I/O.
2. Parse with a lossless S-expression parser that records each node's byte span. Confirm the root (`kicad_symbol_lib`, `footprint`, `sym_lib_table`/`fp_lib_table`).
3. Locate targets structurally (direct children of the root, by name), never by text patterns or indentation.
4. Build replacement text for only the changed nodes, using the file's indentation unit (tabs or spaces, detected from existing children) and line endings. Numbers are written in shortest round-trip form with at most 6 decimals for mm, strings escaped (backslash, then quote, then newline as `\n`).
5. Splice replacements into the original bytes; every other byte is unchanged (comments, unknown tokens, formatting).
6. Re-parse the result and check post-conditions specific to the tool (e.g. same number of top-level symbols ± the intended change).
7. Guarded atomic write: under the per-document advisory lock, re-check the revision and the KiCad lock file, write a temporary sibling, flush, rename over the target. Mismatch → `conflict`, nothing written.
8. Read back and build the response from the written file.

**Footprint groups.** A primitive listed as a member of a `group` in the footprint must not be removed (it would leave a dangling member); the edit is refused with `conflict` (`reason: grouped_item`).

**Directory libraries.** Each shard is edited by the same procedure; several shards are staged, then renamed one by one; a failure after the first rename is `outcome_uncertain` listing replaced shards.

## A-LIB-07 Symbol generation: pins, automatic layout, rectangle body

**Validation** (before I/O): pin type and style tokens (A-LIB conventions), numbers as strings, `length` > 0, angles in {0, 90, 180, 270} (others refused), indexed error fields.

**Automatic pin side** (pins with neither `x` nor `y`, rectangle body only): side from type: `power_in` → top, unless the name matches a ground/negative pattern (`GND`, `AGND`, `DGND`, `PGND`, `VSS`, `VEE`, `V-`, `VSSA`, names starting `GND`) → bottom; `output`, `tri_state`, `open_collector`, `open_emitter`, `power_out` → right; everything else → left. On each side pins keep input order, top to bottom (left/right) or left to right (top/bottom), spaced 2.54 mm, centred on the origin and snapped to the 1.27 mm grid. Angle follows the side (left 0, right 180, top 270, bottom 90).

**Rectangle body** (all pins positioned):
1. Root of each pin (body end) = connection point moved `length` along `angle`.
2. Initial box = bounding box of roots.
3. Push each edge with no pins outward by 2.54 mm; minimum 2.54 mm on each axis.
4. If names are shown: for every row (left and right pins with equal y), required width = left name width + right name width + 2.54 mm gap (only when both exist) + 2 × pin-name offset. Name width = character count × 0.65 × 1.27 mm (stroke-font average advance). Same for columns (top and bottom pins with equal x) against the height. Grow symmetrically about the centre; snap the new edges outward to the 1.27 mm grid.
5. Slide each edge pin along its axis so its root lies on the final edge, keeping its length. The connection point moves outward; report the final position and `requested`.
6. Reference text 2.54 mm above the top edge, Value 2.54 mm below the bottom edge; hidden properties stacked below Value at 2.54 mm pitch.
7. Body drawn as a rectangle, stroke 0.254, fill `background`, in unit `_0_1`.

**Custom graphics.** No automatic body; pins written exactly as given (every pin must have `x`/`y`).

**Expected results.** Pins on the 1.27 mm grid when input is on grid; ERC-clean pin placement; facing names never overlap.

## A-LIB-08 Glyph bodies, multi-unit symbols, power units

**Glyphs.** Fixed shapes centred on the origin, stroke 0.254, fill `background`, pin names in 0.762 mm text:

| Glyph | Body | Inputs | Input points (connection) | Input length |
|---|---|---|---|---|
| `opamp` | triangle, 10.16 mm wide | 2 (+ first, then −) | x −7.62, y +2.54 / −2.54 | 2.54 |
| `buffer`, `inverter` | triangle, 7.62 mm | 1 | x −7.62, y 0 | 3.81 |
| `schmitt`, `schmitt_inverter` | buffer triangle plus hysteresis mark | 1 | x −7.62, y 0 | 3.81 |
| `and`, `nand` | flat back, semicircular front | 2 | x −7.62, y ±2.54 | 3.81 |
| `or`, `nor` | concave back arc, pointed front | 2 | x −7.62, y ±2.54 | lengthened so roots touch the back curve |
| `xor`, `xnor` | OR body plus a second back arc | 2 | x −7.62, y ±2.54 | lengthened as OR |

Output: one pin at x +7.62, angle 180. Inverting glyphs give the output style `inverted` unless the caller set a style. Exact outline vertices are modelled on KiCad's stock 74xx/op-amp symbols (drawn independently).

**Glyph eligibility.** Inputs are pins of type `input`; outputs are `output`, `tri_state`, `open_collector`, `open_emitter`. The glyph is used only when the input count matches and there is exactly one output; `power_in`/`power_out` pins are moved to a power unit (below). Any other pin type, or a mismatch, falls back to a rectangle with warning `glyph_fallback` (reason). An unknown glyph name falls back with `unknown_glyph`.

**Units.** `units[i]` becomes unit i+1, written as sub-symbols `<name>_<i+1>_1` (graphics and pins together). A single-unit symbol uses `<name>_0_1` for graphics and `<name>_1_1` for pins.

**Power unit.** `power_pins` (or power pins split off a single-unit triangular glyph, warning `power_unit_split`) go into one extra last unit with a rectangle body. Without explicit angles: distinct pin numbers alternate top, bottom, top…; top pins point down from y +7.62, bottom pins point up from y −7.62; columns 2.54 mm apart, centred; pins with the same number (stacked) share a slot. With explicit positions the caller's layout is used. Two different numbers at the same connection point → `invalid_argument` naming `power_pins`.

## A-LIB-09 Footprint generation

**Pads.** Written in input order with fresh UUIDs; default layers SMD `F.Cu F.Paste F.Mask`, holes `*.Cu *.Mask`; layers sorted into KiCad order. Rotation normalised to [0, 360).

**Pad envelope (rotation-aware).** For each pad take its outline: rectangle/roundrect/oval as the rotated `width × height` rectangle's four corners (oval and roundrect use their bounding rectangle, a safe over-estimate), circle as centre ± radius (rotation irrelevant). Envelope = bounding box of all outlines. Rotation is never ignored.

**Courtyard clearance** (first rule that applies): explicit `courtyard_clearance`; `package_type` (bga 1.0, through_hole 0.5, smd 0.25, small 0.15); any hole pad → 0.5; body given and its longer side < 1.6 mm → 0.15; else 0.25. Courtyard = union of envelope and body rectangle (when given), expanded by the clearance, rounded outward to 0.01 mm, rectangle on F.CrtYd, stroke 0.05.

**Silkscreen.** Envelope expanded by 0.15 mm (keeps silk off copper), rectangle on F.SilkS, stroke 0.12.

**Fabrication outline.** Body rectangle centred on the envelope centre when a body is given, else the envelope; polygon on F.Fab, stroke 0.10, with the corner nearest pin 1 chamfered by 25 % of the shorter side, clamped to 0.3–1.0 mm and never more than 40 % of the shorter side.

**Pin 1** is the pad numbered `1`, else the first pad. Silk dot: filled circle radius 0.15 mm, 0.4 mm outside the silk outline on the side pin 1 is nearest to (compare its horizontal and vertical offsets from the envelope centre, normalised by the half-sizes), aligned with pin 1's coordinate along that side — not at a corner, which would be ambiguous.

**Text.** `REF**` on F.SilkS 1 mm above the courtyard; Value (name) on F.Fab 1 mm below; 1 mm text, 0.15 mm stroke. **Attribute** `smd` if any SMD pad, else `through_hole`, unless given. Explicit Rect inputs replace the corresponding auto element; `none` omits it.

**Expected results.** `kicad-cli fp upgrade` (or a library load) accepts the file; DRC of a board using the footprint reports no courtyard/silk-to-pad issues from the generated graphics.

## A-LIB-10 Pin extraction and ordering

1. Resolve and flatten the symbol (A-LIB-03).
2. Visit every unit sub-symbol; record each pin's type, style, connection point, angle, length, hidden flag, name, number, alternates, unit and body style (from the unit name `<name>_<unit>_<style>`; unit 0 = common).
3. Order by unit, then natural pin-number order: split numbers into digit and non-digit runs and compare run by run (digits numerically), so `1, 2, …, 10` and `A1, A2, …, A10, B1`. Ties by name.
4. `pin_envelope` = bounding box of connection points padded by 1.27 mm, rounded to 4 decimals; null without pins. `body_bbox` = bounding box of the drawn graphics of all units (arcs and circles by true extent); null without graphics.

## A-LIB-11 Pin type/style rewrite

1. Parse the library losslessly; for each `pin` node record its byte span, its top-level symbol (outermost enclosing `symbol`) and unit (innermost), and its own `name`/`number` children (never nested font names).
2. Filters, AND-combined: symbol set, pin numbers, pin names, current type.
3. A change rewrites only the type and style tokens right after `(pin`. Text in names, descriptions and `alternate` definitions is never touched.
4. Apply all replacements in one pass in ascending offset order (linear in file size; a 16 MB library with ~28 000 pins must take seconds, not minutes).
5. Post-conditions before writing: each replacement landed at its expected adjusted offset; the sequence of (symbol, unit) per pin is unchanged; the file re-parses. Any failure → nothing written (`internal_error`).
6. Symbols that exist but have no own pins are reported, with their `extends` parent.
7. The dry run returns the full change list (truncated at 200 in output) and a `plan_revision` = hash of (library revision, normalised arguments, change list).

## A-LIB-12 Duplicate-symbol detection

**Per-symbol record.** Name; properties; normalised property map (keys upper-cased with spaces, `_`, `-`, `.`, `#` removed); `extends`; pin count; graphics fingerprint (empty for derived symbols): a short hash over the unit blocks, sorted, with whitespace collapsed and the symbol-name prefix removed from unit names, so identical bodies under different names hash equally.

**Placeholders** give no key: empty, `~`, `-`, `--`, `N/A`, `NA`, `NONE`, `TBD`, `?`, `X` (case-insensitive).

**Keys per strategy.** `mpn`: first non-placeholder of normalised keys MPN, MANUFACTURERPARTNUMBER, MFRPARTNUMBER, MFGPARTNUMBER, MANUFACTURERPARTNO, MFRPN, PARTNUMBER. `supplier`: same over DIGIKEY, DIGIKEYPARTNUMBER, DIGIKEYPN, SUPPLIERPARTNUMBER, SUPPLIERPARTNUMBER1, LCSC, LCSCPARTNUMBER, MOUSER, MOUSERPARTNUMBER. `value_footprint`: `"<Value> @ <Footprint>"`, none if either is a placeholder. `graphics`: the fingerprint. `name`: name with whitespace, `_`, `-` removed (decimal points kept, so `1.0uF` ≠ `10uF`). Keys upper-cased when `ignore_case` (not `graphics`).

**Grouping.** Bucket by key per strategy; keep buckets of at least `min_group_size`; union-find over all kept buckets so each symbol is in at most one group; every contributing bucket is evidence.

**Usage.** Expand the schematic paths (rules in the tool entry); build the sheet graph from each sheet's `sheet` blocks (file references relative to the referring sheet); roots are sheets referenced by no scanned sheet; a sheet's instance count is the number of distinct root-to-sheet paths (cycles cut; unreachable sheets count 1; beyond 100 000 traversal steps, fall back to 1 per sheet). For each placed `lib_id`: with a nickname, count only accepted nicknames (case-insensitive); without one, count by name; add the sheet's instance count.

**Keep choice.** Highest usage; then most filled of MPN, datasheet, description; then shortest name; then reverse character comparison as a deterministic tie-break. Reason: `only_one_in_use`, `most_used`, or `none_used_most_complete`.

## A-LIB-13 Flat-symbol repair

1. Container: `kicad_symbol_lib` root, or the `lib_symbols` block of a schematic.
2. A direct `symbol` child is flat when it has no `symbol` child, no `extends`, and at least one drawable child (`pin`, `rectangle`, `polyline`, `circle`, `arc`, `text`, `bezier`, `text_box`).
3. Repair: cut the drawable children's spans (with their leading whitespace) in order, and insert a new child `(symbol "<base>_1_1" …)` containing them after the symbol's last non-drawable child. `<base>` = name after any `Lib:` prefix. Non-drawable children (properties, flags) keep their place.
4. Apply edits back to front so earlier offsets stay valid. Re-parse; check that each repaired symbol now has exactly one unit holding all its former drawables.
5. Idempotent: a repaired symbol is no longer flat.

## A-LIB-14 Image-to-footprint tracing

1. Decode PNG/JPEG (by signature); refuse > 16 megapixels; apply EXIF orientation.
2. Ink mask: composite onto white (onto black when `invert`), greyscale, ink = (grey < threshold) XOR invert; fully transparent pixels are never ink; 16-bit greyscale compared at full precision against any transparency key.
3. Crop to the ink bounding box; no ink → error.
4. Mirror horizontally for `B.SilkS`.
5. Row sweep: each horizontal ink run carries a left and right outline; a run continues the polygon above only when it has exactly one predecessor and that predecessor has exactly one successor; at splits and merges close the old polygons along the shared horizontal seam and start new ones, so holes stay empty without winding rules or hole tokens; diagonal-only contact keeps polygons separate; joins at pixel-edge midpoints.
6. Simplify each outline (Douglas–Peucker, tolerance 0.25 pixel), drop collinear vertices; use balanced splits on very long outlines to avoid quadratic time.
7. Scale so the cropped width equals `width` mm; centre on the origin; refuse a pitch below 2 nm or a height above 2000 mm; refuse more than 100 000 runs.
8. Each polygon becomes a filled footprint polygon, stroke 0, on the target layer.

## A-LIB-15 Library format versions

- Every format stamp comes from the version adapter table (one place), never from tool code.
- Existing file: write back with its own `version` stamp and generator fields untouched (except that OKM may add a `generator "open-kicad-mcp"` only to files it creates). Tokens the file's version cannot represent are omitted with warning `field_dropped_for_format`; a requested feature that cannot be dropped is `unsupported_capability`.
- New symbol library: KiCad 10 format, unless the nearest enclosing project (walk up from the library's directory to the first `.kicad_pro`) has a root schematic in KiCad 9 format, then KiCad 9 format with warning `kicad9_format`.
- New footprint: KiCad 10 format, unless the target `.pretty` already holds footprints and all are KiCad 9 format, then KiCad 9.
- New table: `(version 7)`.

---

## A-PRT-01 Catalogue schema (OKM's own)

One SQLite file, `PRAGMA application_id` = 0x4F4B4D4A ("OKMJ"), `PRAGMA user_version` = schema version (1).

- `meta(key TEXT PRIMARY KEY, value TEXT)`: `schema` = `okm-jlcpcb-catalogue`, `schema_version`, `source` (`community_feed`|`community_sqlite`|`jlcpcb_api`), `source_url`, `snapshot_observed_at` (ISO 8601 or empty), `downloaded_at`, `part_count`.
- `part`: `lcsc_num INTEGER PRIMARY KEY` (the digits of the C-code; outputs re-add `C`), `mpn TEXT`, `manufacturer TEXT`, `package TEXT`, `package_key TEXT` (A-PRT-05, precomputed), `category TEXT`, `subcategory TEXT`, `tier INTEGER` (0 basic, 1 preferred, 2 extended), `description TEXT`, `datasheet_url TEXT NULL`, `stock INTEGER`, `unit_price REAL NULL` (first tier USD), `price_tiers TEXT` (JSON `[[min_qty, unit_price], …]` ascending), `solder_joints INTEGER NULL`, `value_si REAL NULL`, `value_unit TEXT NULL` (A-PRT-05, precomputed from description), `search_text TEXT` (lower-cased concatenation of id, MPN, manufacturer, package, category, subcategory, description, separated by a unit-separator character).
- Indexes: `mpn COLLATE NOCASE`, `package_key`, `(category, subcategory)`, `(tier, stock)`, `(value_unit, value_si)`.
- Optional accelerator: an FTS5 trigram index over `search_text` when the SQLite build supports it. Results must be identical with or without it (it only pre-filters candidates; the substring rule is re-checked).

**Validation on open.** application_id, `meta.schema`, required tables and columns present; otherwise `foreign_catalogue_schema` naming what is missing. Opened read-only for queries.

## A-PRT-02 Community feed ingestion

**Feed format (interoperability facts, learned from the feed's public documentation).** At the base URL: a small text file giving the number of archive chunks (1–64) and chunks `<archive>.001 … .NNN` that concatenate to one zip containing one SQLite database whose `parts` table has (at least) the columns LCSC Part, First Category, Second Category, MFR.Part, Package, Solder Joint, Manufacturer, Library Type, Description, Datasheet, Price, Stock. Missing required columns → refuse naming them (Solder Joint optional).

**HTTP.** Each request: up to 3 attempts; retry on 429, 5xx and network errors with backoff 0.3 s, 0.6 s (honour Retry-After up to 30 s). Chunks are streamed to disk; a partial chunk is resumed with a Range request when the server supports it (200 → restart the chunk; 416 → accept if size equals the expected size, else restart).

**Safety caps.** Concatenated archive ≤ 1 GiB; exactly one member, with a plain file name (no directories, no `..`, no absolute path, no links); extracted size ≤ 8 GiB (checked from the header and while extracting).

**Conversion** (stream rows in batches of 10 000 inside one transaction):
- LCSC: accept `C123`, `123`, integer; keep the digits.
- Tier: `Basic` → basic; `Preferred` (or a preferred flag) → preferred; anything else → extended.
- Price: accept (a) tier strings `qty1-qty2:price,…` where an empty upper bound means open-ended, (b) `qty:price` lists, (c) a JSON array of objects with a start quantity (`qFrom`/`qty`) and price, (d) a single number (one tier at qty 1; 0 means no price). Malformed segments are skipped; tiers sorted by start quantity; `unit_price` = first tier.
- Category/subcategory: First/Second Category; empty strings kept empty.
- Datasheet: empty → NULL.
- Precompute `package_key`, `value_si`/`value_unit`, `search_text`.
- After load: `PRAGMA integrity_check` must return ok; row count > 0; write `meta`.

**community_sqlite** source: a single SQLite file downloaded with the same HTTP rules (resume by Range; a result under 1 MB is refused). Conversion reads a components table or view by column-name aliases (as above) and maps a basic/preferred flag pair to tier.

**Install.** Build in a temporary directory beside the destination; rename the old catalogue aside, rename the new one in, delete the old; on failure restore the old one. Only one build at a time (advisory lock in the data dir; a second caller gets `conflict`).

**Staleness.** `age_days` = now − `snapshot_observed_at` (never negative); `stale` when ≥ `OKM_JLCPCB_STALE_DAYS` (default 14).

## A-PRT-03 JLCPCB official API source (owner-scope)

Used only for `source: jlcpcb_api` when `OKM_JLCPCB_APP_ID`, `OKM_JLCPCB_ACCESS_KEY`, `OKM_JLCPCB_SECRET_KEY` are all set (base URL `OKM_JLCPCB_API_URL`, default JLCPCB's public open-platform host). Requests are signed per JLCPCB's published scheme: an Authorization header carrying app id, access key, a 32-character random nonce, a Unix timestamp and a base64 HMAC-SHA256 (secret key) over method, path, timestamp, nonce and the exact body bytes, newline-separated. The body is serialised once and the same bytes are both signed and sent (the reference failed exactly here on later pages). A response succeeds only when its JSON `code` is 200. Pagination follows the response's next-page key with a 0.5 s pause; an empty key or empty page ends it. An error after some pages keeps what was fetched only if `allow_partial` (internal default true) and reports `partial_catalogue`. Fields map to the schema of A-PRT-01; tier from the library/assembly type hint, default extended. Credentials and the Authorization header are never logged.

## A-PRT-04 LCSC ids and catalogue search

**Normalisation.** Trim; strip one leading `C`/`c`; remainder must be 1–10 ASCII digits; canonical `C<digits>` with leading zeros removed (`C0` invalid).

**Search.** Tokenise the query on whitespace; drop empty tokens; lower-case. A part matches when every token is a substring of `search_text` (SQL `instr`, never `LIKE`, so `%` and `_` are literal). Filters are ANDed. Order: exact match first (a token equal to the canonical LCSC id or the whole query equal to the MPN, case-insensitive), then tier, stock descending, LCSC number ascending. `total_matches` counted up to 10 000.

## A-PRT-05 Value parsing and package keys

**Values.** Parse the first value-like token of a string: a number (decimal point or the SI letter used as decimal separator, e.g. `4k7`, `2R2`, `4u7`), an optional SI prefix (`p n u µ m k M G`, and `R` meaning ×1 for resistors), and an optional unit (`F`, `H`, `Ω`/`ohm`/`R`, `V`, `A`, `W`, `Hz`). A bare number with `k`/`M` and no unit is a resistance. Result `{magnitude in base unit, unit}`. Two values agree when units match and magnitudes differ by less than 0.1 %. From catalogue descriptions, the capacitance/resistance/inductance is the primary value; voltage, current, power, tolerance (`±n%`) and temperature are collected as parameters for `qualify_part`.

**Package keys.** Normalise both KiCad footprint names and catalogue package strings to a key:
- Chip passives: imperial codes `0201 0402 0603 0805 1206 1210 1812 2010 2512`; metric forms `0603Metric`→`0201`, `1005Metric`→`0402`, `1608Metric`→`0603`, `2012Metric`→`0805`, `3216Metric`→`1206`, `3225Metric`→`1210`, `4532Metric`→`1812`, `5025Metric`→`2010`, `6332Metric`→`2512`; catalogue prefixes like `R0603`, `C0603`, `LED0603` reduce to the code. Key `chip-<code>`.
- Multi-pin families: family name (SOT-23, SOT-223, SOT-89, SOD-123, SOD-323, SOIC, SOP, SSOP, TSSOP, MSOP, QFN, DFN, QFP, LQFP, TQFP, BGA, TO-252, TO-263, SMA, SMB, SMC) plus pin count when stated (`SOT-23` alone means 3 pins; `SOT-23-5` → `sot-23-5`). Longest family name is matched first, so `SOT-23-5` never maps to 3-pin SOT-23. Body size (e.g. `4x4mm`) and pitch are appended when both sides state them; comparison ignores parts one side lacks only for `suggest_jlcpcb_alternatives`, never for `qualify_part`/`set_part_selection` (exact there).
- Unrecognised → no key (`unknown_package`).
- `footprint_hints` maps chip keys to the KiCad stock `Resistor_SMD`/`Capacitor_SMD`/`LED_SMD` footprints chosen by the part's category (resistor, capacitor, LED, else none), and family keys to stock `Package_TO_SOT_SMD` / `Package_SO` / `Package_DFN_QFN` names when the standard name can be formed; otherwise empty.

## A-PRT-06 Alternatives ranking

1. By `lcsc`: load the reference (missing → `not_found`); candidates have the same `package_key` and the same subcategory (equality; category when subcategory empty) and, when the reference value parses, an agreeing value. By `value`+`footprint`: candidates have the footprint's package key and an agreeing parsed value.
2. Exclude the reference itself. Exclude (and report, up to 20) candidates below `min_stock` or above `max_unit_price`.
3. Sort the full candidate set in SQL: tier (basic, preferred, extended), unit price ascending (NULL last), stock descending, LCSC number ascending; cut to `limit`.
4. `saving_percent` = round((1 − candidate price ÷ reference price) × 100); negative means more expensive and is labelled so.

## A-PRT-07 Part qualification

For each candidate in order: (1) exists in catalogue; (2) package key equals the requested key exactly; (3) value agrees when given (unknown if the description has no parseable value); (4) each limit: parameter parsed from the description (`unknown` when absent; for ratings, the part's rating must be ≥ `min` and ≤ `max` as given); (5) tier allowed; (6) stock ≥ quantity × margin; (7) applicable tier price at `quantity` ≤ `max_unit_price`. Status: any fail → `rejected`; else any unknown → `uncheckable`; else `qualified`. The first qualified candidate is returned; all candidates are evaluated so every reason is reported.

## A-PRT-08 Datasheet resolution and enrichment

**Sources.** `catalogue`: by LCSC id, else by exact case-insensitive MPN (if several rows match the MPN, prefer one with a datasheet, then lowest tier, then highest stock). `lcsc_pattern`: construct LCSC's public datasheet URL pattern for the canonical id (`https://www.lcsc.com/datasheet/<C-id>.pdf`) and product page (`https://www.lcsc.com/product-detail/<C-id>.html`); no request is made, `verified: false`. `lcsc_api`: one GET to LCSC's public product-detail endpoint for the id (base URL `OKM_LCSC_API_URL`, default LCSC's public host), taking the datasheet field of the result; 15 s timeout; A-PRT-02 retry rules; an empty field is a miss.

**Enrichment.**
1. Walk the hierarchy from the root (each sheet file once; sheets reused by several instances are processed once).
2. In each sheet, find placed symbols structurally (top-level `symbol` nodes of the sheet, not inside `lib_symbols`), handling all layouts (`(symbol (lib_id …)` on one line or split over lines).
3. Validate every candidate: at most one `lcsc_property` and one `Datasheet` property, a UUID present. Any ambiguity refuses the whole run with `stale_target`.
4. Classify: no LCSC; invalid LCSC (normalisation fails); no Datasheet property; already set (non-placeholder and not `overwrite_existing`, or already equal to the new URL); update.
5. Resolve each distinct id once through the sources; a miss is `lookup_miss`.
6. Dry run: return the plan and `plan_revision` = hash of (each sheet's revision, normalised arguments, planned edits).
7. Apply: recompute the plan; mismatch → `stale_target`. Replace only the quoted value of each target Datasheet property (string escaped). Write each changed sheet with a guarded atomic write; read back and count.

## A-PRT-09 Part selection and the evidence file

**Checks** (all must pass, nothing written otherwise): part exists; stock ≥ quantity; package key of the symbol's `Footprint` field equals the part's package key (symbol without footprint → `package_mismatch` with reason "no footprint"); value agreement when `check_value` and both parse; MPN/manufacturer equal the catalogue's when given; existing part-number fields (normalised keys as in A-LIB-12 `mpn` and `supplier` lists) are empty, placeholders, or equal to the new values unless `replace_existing`.

**Locating the symbol.** Walk the hierarchy; match `reference` against instance references (the per-path instance data); collect all units. More than one distinct symbol object → `ambiguous_target`. A symbol whose sheet file is instantiated more than once requires `allow_shared_sheet` (its fields are shared).

**Field write.** On every unit, set the three properties (insert hidden properties after the last existing property when absent; replace value in place otherwise), via the schematic safe-write path.

**Evidence file** `<project dir>/.okm/part_evidence.json` (UTF-8 JSON, written atomically, appended record by record, never rewritten except to append):
```
{ "format": "okm-part-evidence", "version": 1,
  "records": [ { "id": "<uuid>", "recorded_at": "<ISO 8601 UTC>",
     "reference": "C12", "symbol_uuid": "<uuid>", "sheet": "<relative path>",
     "lib_id": "Device:C", "footprint": "Capacitor_SMD:C_0402_1005Metric",
     "part": { "lcsc": "C1525", "mpn": "...", "manufacturer": "...", "package": "...",
               "library_tier": "basic", "unit_price": 0.0, "stock": 0 },
     "catalogue": { "source": "community_feed", "snapshot_observed_at": "..." },
     "quantity": 10,
     "checks": [ { "check": "package", "outcome": "pass", "expected": "chip-0402", "actual": "chip-0402" } ],
     "fields_written": true, "note": null, "tool": "set_part_selection" } ] }
```
Unknown top-level keys and unknown record keys are preserved on append. A file with an unknown `format` or a higher `version` is not modified (`conflict`, `reason: evidence_format`).

## A-PRT-10 Parts registry client and download safety

**Protocol (registry contract we consume).** Base URL from `OKM_PARTS_REGISTRY_URL` (no default; trailing slashes trimmed; HTTPS required except loopback). `GET <base>/parts.json` → `{parts: [{id, name, category?, family?, manufacturer?, keywords? (string or list), verified?, pins?, page?, files?: {footprint?, symbol?, model_3d?}, has_3d?}]}`. `GET <base>/parts/<url-encoded id>.json` → `{id, name?, description?, files: {footprint?, symbol?, model_3d?, …}, datasheet?, license?, provenance?: {…}, parameters?: {…}}`. JSON bodies capped at 20 MiB; requests time out (15 s connect, 60 s read). Index cached 10 minutes per base URL.

**Download safety.**
1. Format → file key and allowed extensions: `kicad_mod` → `files.footprint`, `.kicad_mod`; `kicad_sym` → `files.symbol`, `.kicad_sym`; `step` → `files.model_3d`, `.step`/`.stp`/`.stpz`/`.wrl`/`.glb`, default `.step`.
2. Asset URL allowed only when its scheme is HTTPS (or matches a loopback base) and its host equals the base host, is a subdomain of it, or is listed in `OKM_PARTS_REGISTRY_ASSET_HOSTS` (comma-separated, case-insensitive exact hosts). Unparseable URL → refused. Redirects are re-checked against the same rule.
3. Size cap 50 MiB: refuse on a declared Content-Length above it before reading; stop reading and refuse when the body exceeds it.
4. File name: the URL path's base name if its lower-cased extension is allowed, with characters outside `[A-Za-z0-9._-]` replaced by `_` and leading dots removed; otherwise `<sanitised id><default extension>`. This prevents a hostile index from making a footprint request write a script or a dotfile.
5. Write via temporary sibling and rename; refuse an existing target unless `overwrite`.

## A-PRT-11 Digi-Key client

- **Token:** form-encoded client-credentials POST to Digi-Key's OAuth2 token endpoint; reuse until 60 s before `expires_in` (default 1800 s). One client per (site, language, currency) per process, rebuilt when the credential env values change; nothing cached without credentials.
- **Search:** POST JSON `{Keywords, Limit (1–50), Offset}` to the Product Information v4 keyword-search endpoint with bearer token, client-id header, JSON content type and the three locale headers (site, language, currency). Locale: explicit `locale` fields, else `OKM_DIGIKEY_LOCALE_*`, else `US`/`en`/`USD`, field by field.
- **Throttle:** ≥ 0.25 s between requests per client.
- **Retries:** 401 on search → drop token, retry once; 429 → wait Retry-After (seconds or HTTP date; missing/invalid/negative → 5 s; capped 30 s), retry once; other non-200 → error with the start of the body (scrubbed); 200 with a non-JSON body → error quoting at most 200 characters (scrubbed); 404 → explained as locale headers rejected.
- **Redaction:** every message has client id, secret and token replaced by `***`; credential values shorter than 4 characters are refused before any request.
- **Product flattening:** the Digi-Key number lives on packaging variations. With `prefer_packaging`, choose the first variation whose packaging name contains a synonym: TR {"tape & reel", "tape and reel", "(tr)"}, CT {"cut tape", "(ct)", plus the localised cut-tape names of supported locales}, DKR {"digi-reel", "digireel"}; else the first variation. `active` is decided from the numeric status id (id 0 assumed active; flagged as unverified against the live service), never the localised text.

## A-PRT-12 Library availability sweep

1. Read the library (file or directory); root must be `kicad_symbol_lib`. Credentials are checked first.
2. For each top-level symbol (units not visited): normalised property keys (A-LIB-12); MPN from the `mpn` key list; distributor number from DIGIKEY, DIGIKEYPARTNUMBER, DIGIKEYPN, SUPPLIERPARTNUMBER1, SUPPLIERPARTNUMBER.
3. Filter by `symbols`, cut to `max_symbols` (`truncated`).
4. Terms: distributor number then MPN (reversed with `search_by_mpn_first`); empty terms dropped; identical terms searched once (`searched_by: both`). No terms → `no_part_number`, no request. Search each term with limit 1; first hit wins.
5. A client error ends that symbol as `error`; five consecutive errors abort the sweep (`aborted` names how many remain); any success resets the streak.
6. Classify a hit: not active → `inactive`; quantity ≤ 0 → `no_stock`; chosen variation has no Digi-Key number → `not_orderable`; else `available`. No hit → `not_found`.

---

# Part 7. Export, manufacturing, review


These algorithms are written as prose: approach, constraints and expected results. Each one states the rule chosen.

---

## A-EXP-01. Running kicad-cli and judging success

**Approach.**
- Each tool maps to a fixed kicad-cli subcommand:
  - `pcb export gerbers|gerber|drill|pdf|svg|dxf|pos|gencad|ipc2581|odb|ipcd356|step|stpz|brep|xao|glb|stl|ply|vrml|u3d|3dpdf`
  - `sch export bom|netlist|python-bom|pdf|svg|dxf|ps`
- Each tool also has a static table from its snake_case inputs to kicad-cli flags, in three classes: switches, valued options and list options.
- The argument vector is assembled in a stable order: the subcommand, `--output`, the options in table order, and the input file last. A stable order makes logged commands comparable between runs.
- The process runs without a shell, with stdin closed and no console window on Windows.
- stdout and stderr are both captured, each up to 1 MiB. Only the last 4 KiB of stderr is returned to the caller.

**Mapping rules.**
- A switch is emitted only when its value is true.
- A valued option is emitted when the caller supplied it, including an explicit empty string, or when the tool entry declares an OKM default. Otherwise kicad-cli's own default applies.
- List options are joined with commas. A list element that contains a comma is refused.
- Each define-variable entry becomes its own `--define-var KEY=VALUE`. Keys must match `[A-Za-z_][A-Za-z0-9_]*`.

**Timeouts.**
- 300 s, or 600 s for 3D exports. These are raised by the server's configured kicad-cli timeout.
- On expiry the whole process tree is killed and the call fails with reason `timeout`.

**Success judgement.**
- KiCad's exit code is not reliable on its own. Some builds exit non-zero after printing deprecation or migration notices, even though they wrote the output.
- Each tool therefore declares its *expected outputs*: a file, a set of files (one per layer or page), or "at least one file of extension X". Success is judged against those, in this order:
  1. If every expected output exists and is non-empty, the call succeeds. A non-zero exit then adds the warning `kicad_cli_nonzero_exit`, carrying the stderr tail.
  2. If any expected output is missing or empty, the call fails with `external_tool_failed`. When the exit code was 0, the reason is `no_output`.
- stderr is also scanned for the "file is newer than this version" family of messages, which map to `unsupported_capability`.

**Why.**
- The exit code alone is not proof of success.
- Checking that each expected file exists and is non-empty is, and non-zero exits that are only warnings are tolerated.

## A-EXP-02. Staging and publishing outputs

**Approach.**
1. Create a fresh staging directory next to the final destination (same filesystem), named `.okm-stage-<random>`.
2. Point kicad-cli at the staging location. For a single-file output, use a staging file name with the requested extension. For a directory output, use the staging directory itself.
3. Verify the expected outputs (A-EXP-01).
4. Map staged files to final names:
   - A single-file output always lands at exactly the caller's path. This holds even when kicad-cli chose a different name, for example a sheet or board name prefix.
   - Directory outputs keep kicad-cli's names.
5. Unless `overwrite` is false, publish each file with an atomic rename over any existing file of the same name. With `overwrite: false`, check every destination first and fail with `conflict` before anything is renamed.
6. Remove the staging directory whether the call succeeded or failed.

**Constraints.**
- Files in the destination directory that this run did not produce are never touched.
- `files` is built from the staged set, never by listing the destination directory, so stale files are never listed.
- Outputs that are symlinks, or that resolve to design or library files, are refused before kicad-cli runs.
- Multi-part tools publish all-or-nothing. Two examples are Gerbers with drill files, and the manufacturing package. If a late rename fails after some files have already been moved, the call returns `outcome_uncertain` and lists which files were published.

**Expected result.** A failed export never leaves a partial or empty file where the caller expects output.

## A-EXP-03. kicad-cli capability probe

**Approach.**
- On first use of a kicad-cli binary, the adapter runs `kicad-cli version` once.
- It runs `<subcommand> --help` lazily, the first time each subcommand is needed. It parses the listed subcommands and long options.
- Results are cached against the binary's resolved path and modification time.
- A tool asks the probe for every subcommand and every option it is about to pass:
  - A missing subcommand or option fails with `unsupported_capability`. The error names the capability string (for example `pcb export stpz`, `sch export bom --variant`) and the first KiCad version known to provide it, taken from a static table.
  - When an option has a fallback (single-file Gerber, A-EXP-05), the tool takes the fallback path instead of failing.

**Why.**
- Matching kicad-cli's "did you mean" error text to detect a missing command is fragile.
- Probing the help output is deterministic, and it also catches removed formats such as HPGL.

## A-EXP-04. Default Gerber layer set

**Rule.**
- When no explicit layer list is given and the selection is `fabrication`, OKM plots:
  - every copper layer the board enables, from the board's layer table;
  - `F.Mask` and `B.Mask`;
  - `F.SilkS` and `B.SilkS`;
  - `Edge.Cuts`.
- The plot uses the board's layer-table order.
- Paste, adhesive, fab, courtyard, margin and user layers are never included automatically.
- An explicit list replaces the set completely.

**Edge cases.**
- If no copper layer is enabled and none of the five standard non-copper layers exist, the call is refused as `invalid_argument`.
- The `all_enabled` selection plots every enabled layer.

**Drill files.**
- Whenever drill files accompany Gerbers, OKM writes Excellon files in mm with absolute origin.
- Plated and non-plated holes go in separate files. Many fab readers ignore the plating attribute in a combined file and would plate holes that must stay bare.

## A-EXP-05. Single-file Gerber

**Approach.**
1. If the capability probe finds the singular `pcb export gerber` subcommand, use it, passing all the requested layers.
2. Otherwise, emulate it:
   - Run `pcb export gerbers` into staging.
   - Pass the first requested layer as `--layers`.
   - Pass the remaining requested layers, together with any `common_layers`, as `--common-layers`. KiCad draws common layers into each plotted layer's file, so one file receives the union of all of them.
   - Keep every other option.
3. Exactly one plot file must result. The `.gbrjob` file does not count. Any other count fails with `external_tool_failed` (`reason: unexpected_file_count`, listing the files).
4. The single file is published at the caller's path. The result reports `emulated_single_file`.

**Expected result.** One Gerber file containing every requested layer, on both KiCad 9 and KiCad 10.

## A-EXP-06. BOM from board footprints

This is used when a BOM is wanted for a board that has no schematic. It reads the board file, not SWIG: a live copy of the board when KiCad holds it, else the saved file (export-manufacturing.md E1).

**Approach.**
1. Parse that `.kicad_pcb`.
2. For each footprint, collect:
   - reference, value, `lib_id` and side;
   - the attribute flags for exclude-from-BOM and DNP.
3. Skip footprints marked exclude-from-BOM; their references are listed in `excluded_from_bom`. Skip DNP footprints only when `exclude_dnp` is true.
4. Grouping is on by default. The key is the exact pair (value, lib_id). Within a group, references are sorted in natural order (`R2` before `R10`), and groups are sorted by their first reference.
5. Columns:
   - Grouped: `Value, Footprint, Quantity, References`. In CSV the references are joined with `", "`; in JSON they are an array.
   - Ungrouped: `Reference, Value, Footprint, Side`.
6. CSV follows RFC 4180, with a header row that is always present, even for an empty BOM. JSON is `{"rows": [...]}`.

**Expected result.**
- R1 and R2 at 10k 0603, plus C1 at 100n 0603, give two grouped rows: quantity 2 (`R1, R2`) and quantity 1.
- A mounting hole marked exclude-from-BOM is listed in `excluded_from_bom`.

## A-EXP-07. Netlist parsing (inline netlist and audits)

**Approach.**
1. Run `sch export netlist --format kicadxml` on the root schematic into a temporary file.
2. Read the components: reference, value, footprint, the library part, the sheet path, and the DNP and exclude-from-BOM properties.
3. Read the nets: code, name, and nodes. Each node gives reference, pin, pin function or name, and pin type.
4. Power symbols do not appear as components. Their net names do appear as net names.
5. Return the components sorted by natural reference order, the nets sorted by name, and the nodes sorted by (reference, pin).
6. The canonical netlist hash (`netlist_sha256`) is SHA-256 of a JSON serialisation of the sorted structure. Net codes are excluded from the hash, because KiCad renumbers them.

**Constraints.**
- Net names are kept exactly as KiCad writes them, including `/sheet/` prefixes and `Net-(…)` names.
- A multi-unit part appears once.

## A-EXP-08. 3D model coverage

**Approach.**
1. Before running the export, scan the board that kicad-cli will read (E1) for each footprint's model entries.
2. Resolve each model path using KiCad's path variables, from the project, the user configuration and the environment.
3. Check each footprint the export would include, honouring `include_unspecified`, `include_dnp` and `component_filter`:
   - A model whose file does not exist is listed as `missing_file`.
   - For OpenCASCADE formats (`step`, `stpz`, `brep`, `xao`, `glb`, `stl`, `ply`, `u3d`, `pdf3d`), a model with a VRML extension is listed as `vrml_only`. The exception is when `substitute_models` is true and a STEP or IGES file with the same stem exists beside it.
4. After the run, parse kicad-cli's output for model-load failures and add those references.
5. A non-empty list sets `complete: false`. This is a warning, not an error.

**Why.** The caller must be told when parts are missing from the 3D model.

## A-EXP-09. Fab house resolution and capability table

**Resolution order.**
1. The tool argument.
2. The project design preference `fab_constraints.fab_house`.
3. The user design preference of the same key.
4. `jlcpcb`.

**Rules.**
- Values are trimmed and compared case-insensitively. Stored values such as `JLCPCB` are accepted.
- An unrecognised value is refused, and the source it came from is named. There is no silent "generic" fallback.

**Capability table, version 1.** These are fab minimums used for DFM checks. They are not guarantees.

| fab | min track width (mm) | assembly offered | CPL format |
|---|---|---|---|
| jlcpcb | 0.127 | yes | JLCPCB CPL (A-EXP-11/12) |
| pcbway | 0.10 | yes | KiCad CSV |
| oshpark | 0.152 | no | KiCad CSV |
| generic | 0.15 | yes | KiCad CSV |

## A-EXP-10. Manufacturing package pipeline

**Steps.**
1. **Validate the arguments up front.** Nothing runs until all of these pass:
   - Resolve the fab house.
   - JLCPCB with assembly requires mm units.
   - A correction policy requires JLCPCB with assembly, and is validated (A-EXP-12).
   - Assembly requires a schematic, either given or found as `<board stem>.kicad_sch`.
   - A `variant`, if given, must be registered.
   - `expected_revision`, if given, must match the saved board.
2. **JLCPCB with assembly:** capture the live snapshot (A-EXP-11). Gerbers, drill and CPL are produced from the snapshot copy. In all other cases, they are produced from the saved board.
3. **Gerbers.** Use the default set (A-EXP-04), or the given `gerber_layers`. They go into `gerbers/`.
4. **Drill.** Write into `gerbers/`, with plated and non-plated holes in separate Excellon files, mm, absolute origin.
5. **Placement file** (when assembly is included):
   - **JLCPCB:** the CPL from A-EXP-11/12, written to `CPL-<stem>.csv`.
   - **Other fabs:** KiCad's CSV position file in the requested units and side, with DNP parts excluded, written to `positions.csv`.
   - **With `variant`:** rows for parts that are DNP in that variant are removed by designator. The variant data comes from the schematic-domain variant reader.
6. **BOM** (when assembly is included): from the saved schematic through kicad-cli, with `variant` passed when given, and DNP parts excluded.
   - **JLCPCB defaults:**
     - fields `Value, Reference, Footprint, LCSC`, with labels `Comment, Designator, Footprint, JLCPCB Part #`;
     - grouping on `Value, Footprint, LCSC`;
     - reference delimiter `,`;
     - **empty range delimiter**, so every designator is listed individually;
     - output file `BOM-<stem>.csv`.
   - **Other fabs:** kicad-cli's default columns, with the caller's fields, labels and grouping passed through, written to `bom.csv`.
7. **Designator cross-check** (A-EXP-13).
8. **Verify and publish.** Every output must exist and be non-empty. Then publish everything at once (A-EXP-02).

**Failure policy.**
- Any failure aborts the whole package, and nothing is published.
- The error carries the failing step, plus the details the caller needs to fix it.
- The package is never presented as complete when a part is missing. It is all-or-nothing: there is no "incomplete package with warnings".

## A-EXP-11. JLCPCB live snapshot and pad-centroid positions

**Approach.**
1. Over KiCad IPC, confirm that KiCad has this exact board open, using document path identity. Otherwise fail with `wrong_document` or `kicad_unavailable`.
2. Ask KiCad to serialise the open board to text. This is snapshot A.
3. Enumerate the footprints. Skip those marked exclude-from-position-files and those that are DNP (for the base design or the requested variant).
   - Placeholder references such as `REF**` are tolerated on skipped artwork.
   - Duplicate references among the included footprints are refused with `plan_blocked`.
4. For each included footprint:
   - Ask KiCad for the board-space, axis-aligned bounding box of each of its pads.
   - The **centroid** is the centre of the union of those boxes. KiCad's integer nanometre coordinates are kept until the final conversion to mm, so no rounding drift accumulates.
   - A footprint with no pads uses its anchor and is recorded with method `anchor_no_pads`.
5. Serialise the board again. If the text differs from snapshot A, fail with `stale_target` (`board_changed_during_capture`).
6. Write snapshot A, plus a copy of the sibling `.kicad_pro`, into a private temporary directory. Run the Gerber, drill and position exports on that copy, so all three describe the same moment.
   - The live board is never saved.
   - Unsaved live edits are therefore included in the package, while the BOM comes from the saved schematic.
7. **Cross-check frames.** KiCad's position file gives anchor positions in a Y-up frame. Negating Y must reproduce the snapshot anchors within 1 nm; otherwise fail with `plan_blocked` (`position_frame_mismatch`). The rows then take the centroid, expressed in the same Y-up frame: X unchanged, Y negated.

**Why the centroid.** Assembly houses place parts by the centre of the copper pads. Footprint anchors are often not at that centre, for example on connectors and some ICs.

**Never claimed.** This procedure does not prove that the parts are oriented or placed correctly. The result always carries `status: PREVIEW_REQUIRED` and `physical_validation: false`.

## A-EXP-12. CPL rotation and correction policy

**CPL file.**
- Columns: `Designator, Mid X, Mid Y, Layer, Rotation`.
- `Layer` is `top` or `bottom`.
- Coordinates are in mm with 6 decimals, in the Y-up frame of A-EXP-11.
- Rows are sorted by natural designator order.
- The file is refused if there are zero rows, a duplicate designator, an unparsable number or an invalid side.

**Base rotation.**
- Let r be KiCad's footprint orientation.
- Top side: r mod 360.
- Bottom side: (180 − r) mod 360. This mirrors the view, so the bottom side is seen from below.
- The result is always normalised to [0, 360).

**Correction policy file (OKM format, version 1).** The file is JSON and is parsed strictly:
- Duplicate keys are rejected, unknown keys are rejected at every level, and the file size is at most 1 MiB.
- Top-level keys:
  - `okm_cpl_corrections` (integer, must be `1`, required): the format version.
  - `id` (non-empty string, required): the policy's name.
  - `source` (non-empty string, required): where the corrections came from, for example "checked against the JLCPCB preview, 2026-11".
  - `by_designator` (array, optional): entries `{rule_id, designator, rotate_deg, shift_x_mm, shift_y_mm}`.
  - `by_footprint` (array, optional): entries `{rule_id, footprint_starts_with, rotate_deg, shift_x_mm, shift_y_mm}`.
- Validation rules:
  - `rule_id` must be non-empty and unique across both arrays.
  - Designators must be unique.
  - `footprint_starts_with` must be non-empty.
  - Every number must be finite.
  - `rotate_deg`, `shift_x_mm` and `shift_y_mm` are required in every entry; zero is allowed.
- Any violation makes the whole call fail with `invalid_argument` before any export. The reason names a JSON pointer.

**Location.**
1. The tool argument.
2. Otherwise, `<project dir>/.okm/cpl-corrections.json` if that file exists.
3. Otherwise, no project policy.
The result lists every policy used, under `policies`.

**Matching.**
- The footprint name used for matching is the footprint identifier with the library prefix removed (everything up to and including the last `:`).
- Prefix matching is case-sensitive.
- Precedence:
  1. a project `by_designator` entry, by exact designator;
  2. the first project `by_footprint` entry whose prefix matches;
  3. the first built-in rule whose prefix matches;
  4. no correction. The footprint is then listed in `unmatched_footprints`.

**Applying a rule.**
- The shift is added to the centroid in CPL axes (X right, Y up). It is not rotated with the part.
- Top side: rotation = (r + rotate_deg) mod 360.
- Bottom side: rotation = (180 − (r − rotate_deg)) mod 360.
- The before and after values are recorded in `applied_corrections`.

**Built-in rules, version 1.** These are narrow, observed corrections between KiCad 10 and the JLCPCB placement preview:
- footprints starting `SOIC-8_3.9x4.9mm_P1.27mm`: +270°;
- footprints starting `USB_C_Receptacle_HRO_TYPE-C-31-M-12`: +180°.

Built-in rules are versioned data, not code, and each carries a `rule_id` (`builtin.soic8`, `builtin.hro_typec_31_m_12`).

**Expected results.**
- A top-side SOIC-8 at 0° gives 270.
- A bottom-side unmatched part at 90° gives 90.
- A bottom-side SOIC-8 at 0° gives (180 − (0 − 270)) mod 360 = 90.
- A designator rule on U3 with `shift_x_mm: 0.5` moves U3's X by 0.5 and is reported as `designator_override`.

## A-EXP-13. BOM and placement designator cross-check

**Approach.**
1. Parse the BOM's designator column. Accept a column named `Designator`, `Reference`, `Refs` or the label the caller chose. Split each cell on the reference delimiter.
2. Refuse the BOM if any cell contains a range (for example `R1-R4`), an empty designator, or a duplicate across rows.
3. Parse the placement file's designators.
4. `bom_only` = designators in the BOM but not in the placement file. This must be empty: such a part would be bought but never placed.
5. `placement_only` = designators in the placement file but not in the BOM.
   - Allowed when the footprint is marked exclude-from-BOM, as with fiducials and mounting holes. These are reported in `placement_only_excluded_from_bom`.
   - Otherwise refused.
6. Any refusal is `plan_blocked`, with each offending designator named.

**Why.** Exact equality would wrongly flag legitimate placement-only parts. The rule above keeps the safety purpose and applies to every fab house.

## A-EXP-14. Manufacturing readiness rules (`validate_for_manufacturing`)

**Board facts read from the saved file:**
- outline presence (any Edge.Cuts geometry, parsed);
- footprint count;
- copper layer count;
- net count: distinct non-empty net names, or non-zero net codes for older files that have a net table;
- track count: segments + arcs + vias;
- the minimum track width found on the board;
- the project's minimum-track-width rule, from `.kicad_pro`.

**Issues:**
- `no_outline`, `no_footprints` (error).
- `unrouted`: more than 3 nets and no tracks (error).
- `track_below_fab_minimum` (error).
- `rule_below_fab_minimum` (warning).
- `drc_error`: one issue per DRC violation of error severity (error).
- `drc_unconnected` (error, with the count).
- `drc_warning` (warning, aggregated with a count).
- `drc_category_not_reported`: one per missing category, quoting KiCad's reason for schematic parity (blocked).
- `drc_not_run` (blocked).

**Lattice.** The first match wins:
1. Any blocked issue: `blocked` / `INCOMPLETE`.
2. Any error: `fail` / `NOT_READY`.
3. Any warning: `pass` / `NEEDS_REVIEW`.
4. Otherwise: `pass` / `READY`.

`READY` therefore always rests on a DRC that ran and reported every category.

## A-EXP-15. Cost model, version 1

**Inputs.**
- q: quantity, at least 1.
- n: footprint count, counting every footprint.
- L: copper layers. The requested value if given, otherwise the board's.
- extra = max(q − 5, 0). This is floored everywhere.
- Board size, from A-EXP-16.

**Formulas (USD).**

| fab | PCB | SMT assembly | components |
|---|---|---|---|
| jlcpcb | L ≤ 2: 2.00 + 0.40·extra; L = 4: 7.00 + 1.40·extra; L = 6: 15.00 + 3.00·extra; otherwise 30.00 + 5.00·extra | 0 if n = 0, else 8.00 + 0.003·n·q | 0.05·n·q |
| pcbway | L ≤ 2: 5.00 + 0.50·extra; L = 4: 12.00 + 2.00·extra; otherwise 25.00 + 4.00·extra | 0.005·n·q | 0.08·n·q |
| oshpark | The board is sold in sets of 3, so sets = ceil(q / 3). Area A is in square inches (A-EXP-16). L ≤ 2: 5.00·A·sets; L = 4: 10.00·A·sets; otherwise the 4-layer rate with warning `unsupported_layer_count`. | 0 | 0 |
| generic | 10.00 + 2.00·extra | 0 | 0 |

**Results.**
- total = PCB + assembly + components.
- per_board = total / q.
- Values are rounded half-up to cents only at output.

**Expected results:**
- jlcpcb, 2 layers, n = 10, q = 5: PCB 2.00, SMT 8.15, components 2.50, total 12.65, per board 2.53.
- pcbway, 4 layers, n = 0, q = 10: PCB 12.00 + 2.00·5 = 22.00, total 22.00.
- generic, q = 2: PCB 10.00 (not 4.00).

**Notes in the result:**
- Prices are indicative.
- The model ignores board size for jlcpcb, pcbway and generic.
- It ignores surface finish, colour, thickness, shipping and taxes.
- `model_version: 1`.

## A-EXP-16. Board extent from Edge.Cuts

**Approach.**
1. Collect every Edge.Cuts item, including graphics inside footprints: lines, arcs, circles, rectangles, polygons and Bézier curves.
2. Extent:
   - lines and rectangles: their corners;
   - circles: centre ± radius on both axes;
   - arcs: their endpoints, plus each axis extreme (0°, 90°, 180°, 270°) that falls within the swept angle;
   - polygons: their vertices;
   - Bézier curves: the endpoints plus the curve's axis extremes, found by solving the derivative.
   The width and height are taken from the overall bounding box.
3. Area:
   - Try to chain the items into closed loops, with endpoint tolerance 0.001 mm.
   - Arcs are flattened with a chord error of at most 0.005 mm, and Béziers likewise.
   - If at least one closed loop is found, the area is the outer loop's area minus the areas of the loops inside it, and `outline_closed` is true.
   - Otherwise the area is the bounding-box area, with the warning `outline_not_closed`.
4. With no Edge.Cuts items, the size is 0 × 0 and the warning `no_outline` is given.

**Why.** Using straight segments only would make boards with rounded corners or circular outlines come out undersized or 0 × 0.

---

## A-REV-01. Netlist-based audit model

**Approach.**
1. Find the root that owns the input file. Look for `.kicad_pro` files in the input's directory and its parents up to the allowed root, and take the first whose root schematic's hierarchy reaches the file. If none does, the file is its own root.
2. Export the root's netlist (A-EXP-07). Also walk the hierarchy with the schematic reader, collecting:
   - sheet instances;
   - power-symbol net names;
   - pin no-connect flags;
   - DNP and on-board flags;
   - coverage counts.
3. Subject parts:
   - `file` scope: the components whose sheet path is an instance of the input file.
   - `hierarchy` scope: every component.
4. Every check evaluates a subject's pins against whole-project nets.

**Diagnostics.**
- Missing child sheets and cycles become diagnostics. A diagnostic makes the status `partial`.
- If the netlist export fails, the call fails with `external_tool_failed`. Without connectivity no audit can be evaluated, so the failure is not reported as "no findings".

**Why.** Auditing each file in isolation would miss capacitors on other sheets. A netlist-based approach is correct for hierarchical designs.

## A-REV-02. Shared classifiers

All name matching is case-insensitive, after the leading `/sheet/` path and any `~{…}` or `~` overbar markers are removed.

- **Ground net:**
  - the name equals one of GND, GNDA, GNDD, AGND, DGND, PGND, SGND, GNDPWR, VSS, VSSA, 0, Earth;
  - or starts with `GND` or `VSS`.
- **Power-net name:**
  - starts with `+` or `V+`;
  - or starts with VCC, VDD, VBUS, VBAT, VIN, VSYS, VREF;
  - or matches `^\d+V\d*$`, as in 3V3, 5V, 12V or 1V8;
  - ground nets are excluded.
- **Power symbol nets:** net names introduced by power symbols, from the schematic reader.
- **Supply rail:** a non-ground net that is a power symbol net or has a power-net name.
- **Power-pin name**, used only for the opt-in in `audit_decoupling`:
  - starts with VCC, VDD, VBUS, VIN, V+, VCAP, VREF, AVCC, AVDD, DVCC, DVDD, or a digit followed by `V`;
  - or contains PWR or POWER.
- **Capacitor:** the reference prefix (the letters before the first digit) is exactly `C`. This excludes CN, CON and so on.
- **Resistor:** the reference prefix is `R` or `RN`. For an `RN` network, each pin pair is considered.
- **Test point:** the reference prefix is `TP`, or the value contains TESTPOINT or TEST_POINT.
- **Capacitance parsing:**
  - Accepted forms:
    - a number with an optional SI prefix p, n, u, µ or m, followed by an optional `F`, as in `10u`, `10uF` or `10µF`;
    - RKM notation, as in `4u7` (4.7 µF) or `n47` (0.47 nF).
  - Trailing tokens such as voltage or dielectric are ignored: `10uF 16V X5R` reads as 10 µF.
  - Anything else does not parse.
- **Pull-up for a net N:** a resistor with one pin on N and another pin on a supply rail. A resistor whose other pin is on a ground net is a pull-down.

## A-REV-03. Decoupling audit

1. Collect the candidate pins on subject parts:
   - Include `power_in` pins. When `include_named_power_pins` is true, also include pins whose name matches the power-pin pattern.
   - Exclude capacitors, parts that are DNP or not on the board, pins with a no-connect, pins on ground nets, and pins whose net has only one node.
2. Count the pass and total figures, and emit a `missing_decoupling` finding per failing pin.
3. A pin passes when its net has a node on any non-DNP capacitor.
4. With a `board`, the nearest same-net fitted capacitor pad must lie within `max_capacitor_distance_mm` (default 5, centre to centre) of the IC pin, else `decoupling_capacitor_far`; `pcb_distance_checked` is true only when every passing pin was judged. Without a board it is false and `capacitor_distance_on_board` goes to `not_checked`.

**Expected result.**
- A U1 with VCC on +3V3 (C1 present) and VDDA on its own net (no capacitor) gives total 2, pass 1 and one error naming VDDA.
- A capacitor on another sheet of +3V3 still makes VCC pass.

## A-REV-04. Connections audit

1. **I2C.**
   - A subject part with at least one pin whose name contains SDA and one whose name contains SCL is an I2C part.
   - Each such pin's net needs a pull-up. A missing one gives `missing_i2c_pullup`, reported once per net.
2. **Reset.**
   - A pin is a reset pin when its name, after removing active-low markers, equals RESET, RST, NRST, MCLR or XRES, or starts with RESET.
   - Names containing OUT are excluded.
   - Each reset pin's net needs a pull-up. A missing one gives `missing_reset_pullup`.
3. Nets are checked whether named or unnamed.
4. Nets with a no-connect are skipped.

## A-REV-05. Power-rail audit

1. Find the supply rails (A-REV-02). In `file` scope, keep only the rails that touch a subject part.
2. Classify the capacitors on each rail:
   - Bulk means the parsed value is at least `bulk_threshold_uf`, which defaults to 10 µF.
   - A capacitor whose value cannot be parsed gives `unparsed_capacitor_value` (info) and does not count as bulk.
3. Report per rail:
   - `rail_without_capacitor` (error) when there are no capacitors;
   - otherwise `rail_without_bulk_capacitor` (warning) when there are capacitors but none is bulk;
   - separately, `rail_without_test_point` (info).

**Expected result.**
- +5V with only 100 nF gives a warning and an info finding.
- Adding 10 µF clears the warning.
- With no capacitors, the warning becomes an error.
- GND is never reported.

## A-REV-06. BOM health

1. Walk every placed symbol in the selected scope.
2. Skip:
   - power symbols (references starting `#`);
   - symbols excluded from the BOM;
   - DNP symbols.
3. Collapse multiple units to one reference.
4. Checks:
   - **Value:** an empty value or `~` → `missing_value` (warning).
   - **Footprint:** checked only when the symbol is on the board. An empty or `~` footprint → `missing_footprint` (error).
   - **Part number:** for the parts selected by `require_part_number`, at least one of `part_number_fields` must be present with a non-empty, non-`~` value. Otherwise → `missing_part_number` (warning).
5. Each counter equals the number of distinct references with that finding.

## A-REV-07. DFM audit

1. Parse the saved board.
2. **Outline:** any Edge.Cuts item, whether board-level or inside a footprint. If none → `missing_outline`.
3. **Track widths:**
   - Take the minimum over segments and arcs on copper layers.
   - Any width below the fab minimum → `track_below_fab_minimum`, reporting the count and the minimum width.
4. **Design rule:**
   - Read the project's minimum-track-width design rule from `.kicad_pro`.
   - If it is below the fab minimum → `rule_below_fab_minimum`.
   - If the rule is absent, report nothing.
5. **Sides:** count footprints by side. When both are non-zero → `two_sided_assembly`.
6. **Origin proximity:** every pair of footprint anchors closer than 1.0 mm → `footprint_origins_close`.
   - Use a grid bucket of 1 mm so the check is O(n), not O(n²).
   - Report each pair once, with the references in natural order.

## A-REV-08. Consolidated review and verdict lattice

**Order.**
1. Root validation.
2. Hierarchy coverage.
3. ERC.
4. The four schematic audits in hierarchy scope.
5. If a board is given:
   - board coverage;
   - the DFM audit;
   - DRC (the verification domain's engine, with categories, parity and its "not run" handling).

**Isolation.**
- Each check runs independently.
- A check that raises, or whose output is malformed, is recorded as `failed`, with diagnostic `check_failed`. The remaining checks continue.

**Findings.**
- Every finding is tagged with its check.
- Counts are taken over all findings before filtering or capping.
- Then the severity filter is applied, and findings are sorted error → warning → info, then by check name, then by reference.
- At most `max_findings_per_check` findings are kept per check, and `findings_truncated` is set for any check that was capped.

**Status and lattice.** Blocked outranks fail, which outranks pass:

| condition (first match) | gate | verdict |
|---|---|---|
| status ≠ complete, a check skipped, or the input is not a root | blocked | INCOMPLETE |
| any error | fail | NOT_READY |
| any warning | pass | NEEDS_REVIEW |
| otherwise | pass | READY |

**Retry hint.** When any check failed, `retry` names only those checks.

## A-REV-09. Requirements record validation

**Steps.**
1. Parse strictly. Duplicate keys and unknown keys are refused at every level.
2. Check `format` and `version`.
3. Check types and enums, and that every number is finite.
4. Check that ids are unique within each array, and requirement ids across the record.
5. Check internal references:
   - each `ports[].block` names a block;
   - each `ports[].peer` names a port other than itself;
   - each target of kind `block`, `rail` or `port` exists in the record.
6. Check that no reference belongs to two blocks.
7. Check that each `conclusion.at` is a valid RFC 3339 timestamp.

**Problems.** Each problem is reported as a JSON pointer plus a reason. Every problem is reported in a single pass.

**Canonical form.** UTF-8, 2-space indent, insertion order kept, and a trailing newline. `record_sha256` is computed over the file bytes.

## A-REV-10. Requirements check and subject hashing

**Subject of a requirement.** The set of design facts its targets touch:
- net target: the net's sorted node list;
- component target: reference, value, footprint, DNP flag, and the nets on each of its pins;
- pin target: the pin's net;
- block target: the union of its members' component subjects;
- rail target: the rail net's node list plus each load's component subject;
- port target: its net's node list.

`subject_sha256` is SHA-256 of a canonical JSON of the sorted subject. Cosmetic changes elsewhere in the design therefore do not make a conclusion stale.

**Evaluation per requirement.**
1. Resolve the targets. A missing target gives `dangling_target`. A net name that matches several nets gives `ambiguous_target`. Unique matching considers both the exact name and the name with its sheet path removed.
2. Evaluate the requirement by kind, when OKM can:
   - `connectivity`: met if all net and pin targets share one net.
   - `presence`: met if every component target exists and is not DNP.
   - `limit`: only the quantities listed in the tool entry. The margin is (value − limit) in the direction of the comparator.
   - `note`, and unsupported limits, are not evaluated.
3. Reconcile with any recorded conclusion:
   - If the recorded `subject_sha256` differs from the current hash, the verdict is `stale` and the result includes `stale_conclusion`.
   - Otherwise, the recorded status is used when OKM could not evaluate the requirement.
   - When OKM evaluated the requirement and disagrees with the record, OKM's result wins, and a `limit_violated` or connectivity error finding is added.
   - With no conclusion and no evaluation, the result is `unresolved_requirement`.

**Record-wide checks.**
- `missing_peer`: each port with a `peer` must be on the same net as that peer.
- `unbudgeted_rail`: every design supply rail (A-REV-02) needs a `rails` entry.
- Rail budget: for every rail with `capacity_ma`, a sum of load `max_ma` above the capacity → `limit_violated`.
- Ratings: for every component with `ratings.voltage_v`, the highest nominal voltage of any rail on its pins must not exceed the rating → otherwise `limit_violated`.
- `unclassified_pin`: every pin that is unconnected (its net has a single node) and has no no-connect flag needs a disposition.

**Gate.**
- `blocked` if the record is missing or invalid, or the netlist is unavailable.
- Otherwise `fail` if there are any error findings.
- Otherwise `pass`.

---

# Part 10. Inventory-derived additions

Algorithms for the tools added from the KiCad feature inventory. Every formula and format comes from public standards, textbooks or KiCad's own public documentation, named in each section. Prefixes: A-INV-<AREA>, A-GBR, A-CALC.

# Part 10.1. Project and KiCad settings (inventory-derived)

## A-INV-PRJ-01 Project archive and unarchive

**Archive.** Resolve the project (A-PRJ-01). Build the file list from categories, matched by extension and location relative to the project directory, mirroring what KiCad's Project Manager archiver collects:

| Category | Included |
|---|---|
| `design` (always) | `.kicad_pro`, `.kicad_prl`, every `.kicad_sch` reachable from the root sheet(s), `.kicad_pcb`, `.kicad_dru`, `.kicad_wks`, `.kicad_jobset`, `sym-lib-table`, `fp-lib-table`, `design-block-lib-table` |
| `libraries` | project-local `.kicad_sym`, `.kicad_symdir/`, `.pretty/`, `.kicad_blocks/`, `.kicad_dbl`, `.kicad_httplib` referenced through `${KIPRJMOD}` or relative paths |
| `fabrication` | Gerber (`.gbr`, `.g*`), drill (`.drl`, `.xln`), `.gbrjob`, position, IPC-2581, ODB++ archives, IPC-D-356, BOM CSV in the project tree |
| `models` | 3D models (`.step`, `.stp`, `.stpz`, `.wrl`, `.wrz`) referenced by board footprints and inside the project tree |
| `documents` | `.pdf`, `.md`, `.txt`, `.html` in the project tree |

Always excluded: `.okm/`, `.git/`, `.history/`, `*-backups/`, lock files, the output zip itself. References that resolve outside the project tree are not copied; they are reported in `missing_references` with `outside_project: true`, because an archive must be self-contained only for files the project owns. Entries are stored with forward-slash relative names, sorted, with fixed timestamps only when `deterministic` is requested by the test harness; otherwise file modification times are kept. The zip is written to a temporary sibling and renamed (A-X-02).

**Unarchive.** Before extracting anything, scan the central directory:
- reject entries whose normalised name is absolute, has a drive letter, contains `..`, or contains NUL;
- reject symlink, device and directory-traversal entries (external attributes);
- sum uncompressed sizes; refuse when the total exceeds 4 GiB or 50× the archive size (`zip_bomb_suspected`);
- compute every target path under `extract_to` and check allowed roots; any existing target without `overwrite` → `conflict` listing all of them; any target KiCad holds → `not_permitted` (`file_open_in_kicad`).
Then extract to a staging directory and publish through the multi-file journal (A-X-03). The project descriptor of the first `.kicad_pro` found at the top level is returned.

## A-INV-PRJ-02 Text variable and expression evaluation

**Variables.** Resolution order for `${NAME}`, matching KiCad's documented precedence: overrides (like `-D`) → variant variables (`VARIANT`, `VARIANT_DESC`, KiCad 10) → context-specific variables (symbol fields `${REFERENCE}`, `${VALUE}`, any field name; sheet variables `${SHEETNAME}`, `${SHEETPATH}`, `${#}` page number, `${##}` page count; board variables `${LAYER}` where applicable) → project text variables (`.kicad_pro` `text_variables`) → system variables (`${PROJECTNAME}`, `${CURRENT_DATE}`, `${FILENAME}`, title-block fields `${TITLE}`, `${REVISION}`, `${COMPANY}`, `${COMMENT1}`…`${COMMENT9}`, `${ISSUE_DATE}`) → environment-style path variables. Cross references `${REF:FIELD}` look up the placed symbol `REF` anywhere in the hierarchy (first instance in sheet order when multi-instance), then its field `FIELD` (case-insensitive, as KiCad matches field names). KiCad 10 VCS variables are computed with local `git` (`rev-parse`, `log -1`) when the project is in a repository.

Expansion is recursive up to depth 10. A name that does not resolve is left verbatim and listed in `unresolved`. Escaped forms (`\${`) are left as text without the backslash, as KiCad displays them.

**Expressions (KiCad 10).** After variable expansion, every `@{…}` span (balanced braces, quote-aware) is parsed by a small recursive-descent parser with no access to Python evaluation: numbers (with optional unit suffixes mm, mil, in), strings in double quotes, `+ - * / %` and `^`, comparisons, `&&`, `||`, `!`, parentheses, and a fixed function table. The function names, arities and semantics are taken from the text-expression section of the KiCad 10 Schematic Editor manual and recorded in the adapter table; a function not in the table is an `expression_errors` entry and the span is left verbatim. Errors (division by zero, type mismatch, unknown function) never abort the call. Numeric results are formatted with KiCad's display rule (shortest round-trip, no trailing zeros). For KiCad 9 projects, expressions are not evaluated (the feature does not exist there) and a warning is returned.

## A-INV-PRJ-03 Saving and instantiating templates

**Save.** The template folder is `<template_dir>/<name>/`. Copy the selected files (A-INV-PRJ-01 `design` and `libraries` sets by default) keeping relative paths and the source project's stem. Write `meta/info.html` as a minimal HTML document whose `<title>` is the template title and whose body is the sanitised `description_html` (remove `script`, `iframe`, `object`, `embed`, any `on*` attribute and `javascript:` URLs; parsed with the standard library HTML parser). Copy `meta/icon.png` after checking the PNG signature. Publish as one transaction.

**Instantiate (`create_project.template`).** Locate the template by name in the system template dir (KiCad's stock data `template/` folder) and then the user template dir, or use the given path. The template's project stem is the stem of its single `.kicad_pro` (more than one → `invalid_argument`). Copy every file except `meta/`; a file whose stem equals the template stem is renamed to the new project name, keeping its extension; others keep their names. Inside the copied `.kicad_pro`, update `meta.filename`. Inside schematic files, rewrite symbol and sheet instance project names from the template stem to the new name (the A-PRJ-03 rename rule) so annotation survives. Files keep their format version.

## A-INV-PRJ-04 Project-settings sections and settings import

The adapter holds a per-version table mapping each section (and each import category) to JSON pointers in `.kicad_pro` and, for board-stored categories, to board `setup`/`layers`/`general` tokens. For example: `text_variables` → `/text_variables`; `bus_aliases` → `/schematic/bus_aliases`; `schematic_formatting` → keys under `/schematic/drawing`; `net_classes` → `/net_settings/classes` and `/net_settings/netclass_patterns`; `design_rules` → `/board/design_settings/rules`; `predefined_sizes` → `/board/design_settings/track_widths`, `via_dimensions`, `diff_pair_dimensions`; `severities` → `/erc/rule_severities`, `/board/design_settings/rule_severities`. Pointers are verified against KiCad-written fixtures for 9 and 10 before release (round-trip tests).

**Typed views.** Read: take the JSON subtree; convert length fields from KiCad's stored units (mm for most `.kicad_pro` values; mils for some schematic drawing defaults, per the table) to mm. Write: validate against the section schema, convert back, and replace only the addressed keys; preserve key order and unknown keys.

**Import.** Load source and target; for each category, compute the target value: copy the source subtree, re-expressed for the target version (drop keys the target version does not have, with a warning; refuse categories that need 10 when the target is 9). Special cases:
- `board_layers`: copper count and enabled layers; refuse if it would disable a target layer that has items.
- `stackup`: copied as a whole; refuse when the copper layer count differs unless `board_layers` is imported too.
- `net_classes`: `replace` replaces classes and patterns; `merge` adds/overwrites by name and keeps others; the `Default` class is always present.
- `custom_rules`: the source `.kicad_dru` text replaces the target's after a parse check (A-VER-10).
The plan revision hashes the target files' revisions and the computed values. Apply writes all touched files in one journal transaction.

## A-INV-PRJ-05 Embedded files

KiCad 9+ stores embedded files in an `embedded_files` block of the schematic, board, symbol or footprint: each entry has a name, a type, a checksum and the content compressed and base64-encoded, and is referenced elsewhere as `kicad-embed://<name>`. The exact token layout and compression are taken from KiCad-written fixtures and kept in the adapter table (the dev-docs format pages do not document it; inventory gap note).

- **add:** read the file, compute SHA-256, compress and encode in the version's form, append the entry (name collision → `conflict`).
- **extract:** decode, decompress, verify the checksum (mismatch → `invalid_argument`, `reason: checksum_mismatch`), write to `output`.
- **remove:** delete the entry; references to it are listed in `warnings` (`dangling_embed_reference`) and left unchanged.
- **embed_referenced:** collect references by kind (footprint 3D model paths, text item fonts by name resolved through the OS font list, drawing sheet path); resolve each with path variables; embed each resolvable file once; when `rewrite_references`, replace the reference with the `kicad-embed://` URI. Unresolvable references are reported, not errors.
- Open boards on KiCad 10 use IPC Get/Add/SetEmbeddedFiles in one commit, then read back.

## A-INV-PRJ-06 Git and local history

All git calls use the `git` executable with an explicit argument vector, `-C <project dir>`, `GIT_TERMINAL_PROMPT=0`, no shell, and a timeout. Arguments that begin with `-` are refused for user-supplied refs.

- **status/log/diff:** `status --porcelain=v2 --branch`, `log --format=…` with a record separator, `diff --name-status`; KiCad files in the diff get a `semantic_summary` from A-INV-PRJ-07 (blob via `git show`).
- **commit:** stage only the given project-relative files (default: all tracked and untracked files under the project directory except ignored, `.okm/` and lock files), then `commit -m` with author when given. Nothing staged → `changed: false`.
- **switch/restore:** first collect the files that would change (`diff --name-only <commit>`); any of them held by KiCad → `not_permitted`. Restore writes the blobs of the chosen commit through the multi-file journal, so it is atomic and recoverable; it does not move the branch.
- **Remote actions:** refused unless `OKM_ENABLE_GIT_REMOTE=1`, then still need `confirm: true`. URLs must be `https` or `ssh` without user-info credentials; git's own credential helpers are used. stderr is returned with anything that looks like a token or URL credential redacted.
- **Local history (KiCad 10):** the repository at `<project>/.history` (KiCad-managed). Only read commands and restore are allowed; restore copies files from the history repository's commit into the project working files through the journal. OKM never writes into `.history`.

## A-INV-PRJ-07 Semantic diff of KiCad files

Parse both sides with the S-expression parser (JSON for `.kicad_pro`). Normalise as the harness does (DECISIONS): drop or canonicalise UUIDs, timestamps and generator stamps; round coordinates to the tolerance; sort unordered collections. Then match objects by a stable identity per type, falling back in order:

| Type | Identity |
|---|---|
| placed symbol | reference + unit (per sheet instance) |
| footprint | reference |
| pin / pad | owner identity + number |
| wire, bus, track | unordered endpoint pair + layer |
| arc | endpoints + midpoint |
| via | position + layer span |
| label | kind + text + position |
| zone | name, else net + layer + outline hash |
| graphic | kind + layer + geometry hash |
| sheet | sheet file + name |
| settings key | JSON pointer |

Unmatched on side a = removed, on side b = added; matched with differing normalised attributes = changed, listing each differing field. When identities collide (two unnamed zones with identical outlines), report them pairwise by order and add warning `ambiguous_identity`. A file pair with different format versions first maps tokens through the version table; pure format changes are summarised once as `format_upgrade`. With `include_netlist`, export both netlists with kicad-cli from temporary copies (git blobs are materialised with their sibling sheets from the same commit) and compare net membership sets.

## A-INV-PRJ-08 Explicit file upgrade

1. Read the input's format version and generator; read the installed kicad-cli's target version from the version table for its major.
2. Dry run: report versions, `needs_upgrade` (input < target or `force`), and the command.
3. Apply: copy the input (and, for schematics, every sheet it references, since `sch upgrade` rewrites the hierarchy) into a private temp directory; run `kicad-cli <kind> upgrade [--force]` there; check the exit code and that the result parses and carries the target version.
4. Publish to `output` (no-replace unless `overwrite`) or, with `in_place` and `confirm_in_place`, replace the input files through the journal. Library conversions (legacy or third-party formats) produce a new KiCad-format library at `output` and never replace the source.

## A-INV-CFG-01 KiCad settings files

**Resolution** as in config.md K2. **JSON files:** parse; locate `key_path` by dotted segments (a segment that is an integer indexes arrays); set or delete; write with 2-space indentation, keeping key order and appending new keys at the end of their object, then atomic rename. **`user.hotkeys`:** lines `action<TAB>key`; setting replaces the line for that action or appends; `null` removes it; import merges another file line by line, last writer wins, and reports keys bound to more than one action across the merged table and KiCad's default bindings for the version (from the adapter's hotkey table). **`kicad_advanced`:** `Key=Value` lines; unknown keys allowed (KiCad ignores them) with a warning. **Running check:** list processes whose executable belongs to a KiCad installation of the same major version (OQ-30 psutil), or an IPC endpoint answering with that version; either → refuse. **`.kicad_prl`:** same JSON rules; refused while KiCad has the project open (IPC open documents or the project lock file).

# Part 10.2. Schematic (inventory-derived)

Sources are KiCad's public documentation (the Schematic Editor and Drawing Sheet Editor manuals, and the dev-docs file-format pages) and the ngspice User's Manual. Token spellings that the dev-docs do not yet document come from the version adapter table and are pinned by round-trip tests.

## A-INV-SCH-01 Text items and text boxes

**Approach.** A text item is a top-level `text` node: string, `at` (x, y, angle), and an `effects` block (font face, size, thickness, bold, italic, colour, justification, hyperlink). A text box is a `text_box` node with start/end corners, margins, stroke and fill plus the same `effects`.
1. Create: build the node with a new UUID; append it after the last graphic item of the sheet (KiCad's own ordering is by kind; the harness ignores order).
2. Edit: change only the requested sub-nodes; unknown sub-nodes stay in place.
3. Rotation is stored in the `at` angle in tenths-free degrees; text boxes rotate their frame by 90° steps (corners recomputed so start is top-left).
4. Hyperlinks: `href` is stored in `effects`; internal page links use `#<page>`.
5. Markup and text variables are stored verbatim; OKM never expands them on write.
**Constraints.** Never touch connectivity; the readback must show the same text bytes (escapes per the file version).
**Expected result.** kicad-cli loads and plots the sheet; the item appears in `list_schematic_texts`.

## A-INV-SCH-02 Shapes, images and schematic rule areas

**Shapes.** `polyline` (`pts` list), `circle` (centre, radius), `arc` (start, mid, end), `bezier` (four `pts`), each with `stroke` (width, type, colour) and `fill` (type, colour). A closed polyline repeats its first point. Arc input points must not be collinear (cross product magnitude > 1e-9 mm²).
**Rule areas.** A rule area is a closed polygon node of the rule-area kind with attribute flags (`exclude_from_sim`, `in_bom`, `on_board`, `dnp`). Reporting: directive labels whose anchor lies on the polygon border within 0.0001 mm are the area's directives; `contained_references` are symbols whose origin lies inside (even-odd point-in-polygon).
**Images.** Decode the input with Pillow, optionally convert to greyscale, re-encode as PNG, base64-encode in 76-character lines (as KiCad writes), and store with `at` and `scale`. Size in mm = pixels / DPI × 25.4 × scale; `width` input solves for `scale`.
**Expected result.** Geometry read back within 0.001 mm; images round-trip byte-identical in their decoded pixels.

## A-INV-SCH-03 Footprint assignment: suggestions, `.equ` and `.cmp`

**Candidate set.** All footprints from the resolver (A-LIB-02), optionally one library.
**Filters (KiCad's four).**
1. `footprint_filters`: the symbol's `ki_fp_filters` patterns (`*` and `?` wildcards, case-insensitive) match the footprint name, or `Lib:Name` when the pattern has a colon.
2. `pin_count`: the footprint's distinct pad numbers (excluding empty and NPTH numbers) equal the symbol's distinct pin numbers.
3. `library`: footprint library nickname equals the given or the symbol library's nickname.
4. `equ_files`: equivalence lines.
**Scoring.** `equ_match` 100, `filter_match` 40, `pad_count_match` 30, `library_match` 10, summed; ties broken by name. Return the top `limit`.
**`.equ` format.** Text; `#` starts a comment; each line is `'<value>' '<Library:Footprint>'` (single-quoted fields separated by whitespace). The value matches the symbol's Value field case-insensitively.
**`.cmp` format.** Header line `Cmp-Mod V01 …`, then blocks `BeginCmp` … `EndCmp` with lines `TimeStamp = <path>;`, `Reference = <ref>;`, `ValeurCmp = <value>;`, `IdModule = <Lib:Footprint>;`; `EndListe` ends the file. Matching: by symbol path (TimeStamp) first, then by reference.
**Apply.** Write the Footprint field on every unit of each reference (A-SCH-01), across files with the journal (A-SCH-02).

## A-INV-SCH-04 Schematic tables

**Model.** A table node holds column widths, row heights, border/separator settings and a flat list of cells in row-major order; each cell is a text box with optional `span` (cols, rows). Covered cells of a merge are kept as empty cells with zero span, as KiCad does.
**Create/edit.** Validate rectangular `cells`, compute cell boxes from the origin and the width/height lists, apply merges (rejecting overlaps by marking a grid), then write.
**CSV export.** Row-major text, RFC 4180 quoting, merged ranges exported as the top-left cell's text with empty covered cells.

## A-INV-SCH-05 Simulation run with ngspice

**Netlist.** Run `kicad-cli sch export netlist --format spice` (with `--variant` when given) on the root schematic into a temporary directory. The netlist contains models, includes and directives from schematic text.
**Control block.** Append, before `.end`:
1. the analysis command (`.op`, `.dc`, `.ac`, `.tran`, `.pz`, `.noise`, `.sp`; FFT as `.tran` plus a `fft` command in `.control`);
2. `.options` for `save` choices and `compatmode` (`set ngbehavior=<mode>` in `.control`, as the ngspice manual describes);
3. a `.control` block: `run`, then `wrdata` of the probe vectors into a text file, then `quit`.
Probe names map to ngspice vectors: `V(net)` → `v(<netlist node name>)` (KiCad sanitises net names; the map is read from the netlist comments), `I(R1)` → `i(vr1)` style current probes as ngspice names device currents (`@r1[i]` for passives with `save`), `P(R1)` → `@r1[p]`.
**Execution.** `ngspice -b -o ngspice.log circuit.cir` with the configured timeout; non-zero exit or "no convergence" in the log → `external_tool_failed`.
**Sweep.** For each sweep value, rewrite the swept component's value in the netlist (the element line) and run again; E-series values come from A-CALC-04's IEC 60063 tables limited to `[min, max]`.
**Measurements.** On the (x, y) vectors: min, max, average (trapezoidal integral / span), RMS (sqrt of the trapezoidal integral of y² / span), peak-to-peak, integral (trapezoidal), value_at (linear interpolation), Fourier (DFT of the steady-state window, magnitude at the fundamental and harmonics). Window `from`/`to` defaults to the whole run.
**Outputs.** Decimate to `max_points` by min/max bucketing (keeps peaks) for JSON; write full CSV; optional matplotlib PNG.
**Reference.** ngspice User's Manual (analysis statements, `.control` scripting, `wrdata`, `compatmode`).

## A-INV-SCH-06 Schematic groups

**Model.** A KiCad 10 group node has a UUID, optional name, locked flag, optional design-block library link and a member UUID list (members may be groups).
**Rules.** One group per item; nesting must stay acyclic (depth-first check); members must be on the same sheet; symbol references expand to every placed unit's UUID on the sheet. Removing members updates the list; an empty group is deleted. `lock` sets the flag; OKM movers consult it (a moved item inside a locked group, directly or through nesting, → `plan_blocked` `locked_group`).
**Version gate.** Any write on a format version below the first KiCad 10 schematic version → `unsupported_capability` `fmt_groups_sch`.

## A-INV-SCH-07 Align and distribute

1. Compute each item's bounding box (symbols: body envelope per A-SCH-58; labels and text: text box of A-SCH-60; sheets: box).
2. Alignment target: the extreme (min left/top, max right/bottom, mean of centres for centre modes) or the first item's value with `anchor: first`.
3. Distribute along the other axis: sort by centre; `centers` spaces centres evenly between the first and last; `gaps` makes the empty space between consecutive boxes equal.
4. Convert box moves to origin moves, snap symbol origins to 1.27 mm (keeping the alignment of the first item exact), then apply as a group move with wiring drag (A-SCH-14) and net-safety (A-SCH-09).

## A-INV-SCH-08 Swaps: positions, pin labels, unit labels, pins, units

- **positions:** exchange origins (symbols) or anchors (others) of a and b; run A-SCH-14 for both with drag; net-safety without override.
- **pin_labels:** find the label/power item attached to each pin (directly at the pin, or at the far end of a single stub wire); remove both; re-attach each at the other pin using A-SCH-11 for stub direction and orientation.
- **unit_labels:** pair the pins of unit a and unit b by their position index in the library unit definition (same index = same role for interchangeable units), then run pin-label swaps for every pair, atomically.
- **pins:** detach every wire end and label at pin a's and pin b's connection points and re-attach them at the other's point (wires get a new orthogonal segment from the old end to the new point when needed, using A-SCH-13). Library definitions are not changed. Allowed when both pins have the same electrical type and the symbol marks them swappable, or when `allow_unconstrained` and the project's allow-unconstrained setting are both true.
- **units:** swap the `unit` numbers of the two placed instances (and their `instances` entries), keeping positions; allowed when the library marks units interchangeable, else as above.
- **Net effects.** Compute connectivity before and after (A-SCH-53 on the planned result) and report every pin whose net changed.

## A-INV-SCH-09 Repeat and increment

1. Parse the trailing integer of the text with `^(.*?)(-?\d+)(\D*)$`; increment it by `increment × k` for copy k (k = 1…count), keeping zero padding width.
2. Copy the item with offset (k·dx, k·dy) and a new UUID; symbols get unannotated references.
3. Snap per C.4 for the item kind; run the batch net-safety check once on the full plan.
4. `in_place`: rewrite the item's own text with k = 1.

## A-INV-SCH-10 Search and replace with net safety

**Search.** Walk each sheet (and each instance path for references, which differ per path) and test the selected text sources with the compiled pattern (`re.escape` unless `regex`; `\b` wrappers for `whole_word`; `re.IGNORECASE` unless `match_case`). `nets` match against net names from A-SCH-53. `include_text` serialises the matched node with the same writer as the file (indentation stripped).
**Replace.** Build the plan of (item, field, before, after) with `re.sub`. Apply plan-revision rules (README). Before writing, recompute connectivity on the planned files: renamed labels that join two different-name groups → `plan_blocked` `net_merge`; renamed references re-checked for uniqueness per instance path. Multi-file journal.

## A-INV-SCH-11 Copying items between sheets

1. Collect the selection; add wires whose both ends lie inside a region selection; add the `lib_symbols` definitions used.
2. Translate by (dx, dy); snap symbol origins; give every item a new UUID and keep a map.
3. Annotation: `keep` → check collisions in every target instance path; `reset` → `<prefix>?`; `increment` → lowest free numbers per prefix across the project (A-SCH-16 reservation).
4. Symbols get one `instances` entry per target instance path (A-SCH-06). Definitions missing in the target's cache are copied; a differing definition with the same `lib_id` is a conflict.
5. Net-safety (A-SCH-09) on the target; junction maintenance (A-SCH-10).

## A-INV-SCH-12 Restyle

Select items by UUID or by kind (and region, reference, field filters). For each item apply the style keys it has (wires/buses/shapes/rectangles/sheets: stroke; text-bearing items: `effects.font`; junctions: diameter). Keys that do not apply go to `skipped`. Values replace sub-nodes in place; unknown sub-nodes stay.

## A-INV-SCH-13 Multiple top-level sheets

KiCad 10 lets a project list several root sheets. OKM reads the list from the project file (key per the version table), each entry naming a sheet file and display name; when the key is absent the root is the `.kicad_sch` with the project's stem (A-SCH-54). Add creates the file when needed (KiCad 10 format, new root UUID) and appends an entry; remove deletes the entry (and the file on request, only if no sheet box references it); reorder rewrites the list. Instance paths of symbols on a top-level sheet start at that sheet's own UUID, so annotation and netlisting treat each as a root (A-SCH-54 extended to a list of roots).

## A-INV-SCH-14 Variant registry edits

The project file holds the variant registry (name, description); symbols and sheets hold per-variant clauses (A-SCH-71).
- **rename:** rewrite the registry entry and every clause's variant name in every schematic of the hierarchy (journal).
- **copy:** duplicate the registry entry and, in every clause list, duplicate the source variant's clause under the new name.
- **delete:** remove the registry entry and every clause for the variant.
- **describe:** set the registry description.
- **set_current:** project target writes the project's current-variant key; live target sends `SetCurrentVariant` over IPC to the identified board (A-PCB-01) and reads it back with `GetCurrentVariant`.

## A-INV-SCH-15 Design blocks

**Library layout.** A design-block library is a directory `<nick>.kicad_blocks`; each block is a sub-directory `<name>.kicad_block` holding `<name>.kicad_sch`, optionally `<name>.kicad_pcb` (KiCad 10), and a JSON metadata file (description, keywords, default fields). Libraries are listed in `design-block-lib-table` (same S-expression table format as the symbol and footprint tables, A-LIB-02).
**Save.** Build a self-contained schematic from the selection (as A-INV-SCH-11 with `annotation: keep`, a fresh root UUID, and the used `lib_symbols`). For the board half, copy the footprints whose symbol paths belong to the selection, plus tracks, vias and zones whose nets are internal to the selection, into a new board file with the source stackup.
**Place.** Inline: A-INV-SCH-11 from the block file. Sheet: copy the block schematic to a new child file and add a sheet box (A-SCH-68), then let instance entries follow the child's paths. Linked: wrap the placed items in a group with the library link (A-INV-SCH-06).
**Apply layout.** Match placed footprints to block footprints by the symbol path inside the block, compute the rigid transform that maps the block's reference footprint to its placed counterpart, transform every other matched footprint, and copy routing with net mapping (A-RTE-11).
**Update instances.** For each linked group, diff the group's contents against the block by in-block symbol path; replace changed items, add new ones, remove missing ones; keep references for matched symbols when asked.

## A-INV-SCH-16 Simulation model fields

KiCad stores simulation models in symbol fields: `Sim.Device` (device kind), `Sim.Type` (sub-type), `Sim.Pins` (space-separated `symbol_pin=model_pin` pairs), `Sim.Params` (space-separated `name=value` pairs), `Sim.Library` (model file), `Sim.Name` (model or subcircuit name), and IBIS-specific pin/model fields; the exclude-from-simulation state is the symbol attribute. "Inferred" means no `Sim.*` fields: KiCad infers R, L, C from the Value field. OKM writes the fields hidden on every unit and, for library models, scans the model file (`.model`, `.subckt` header lines, IBIS `[Component]`, `[Model]` sections) to validate names and port counts. Token and field names are pinned against kicad-cli spice netlists on 9 and 10.

## A-INV-SCH-17 Drawing-sheet item model and repeat semantics

**File.** `.kicad_wks` is an S-expression file: `(kicad_wks (version …) (generator …) (setup …) item…)`. Setup holds default text size, line widths and page margins. Items: `line`, `rect` (start, end), `tbtext` (text, position, font, justify, rotation, max length/height), `polygon` (position, rotation, point lists), `bitmap` (position, scale, embedded PNG data).
**Coordinates.** Each point carries a corner keyword (`ltcorner`, `lbcorner`, `rtcorner`, `rbcorner`; default `rbcorner`); the point is an offset from that page corner (inside the margins), positive towards the page interior.
**Repeat.** `repeat n` with `incrx`, `incry` draws n copies, copy k offset by k·(incrx, incry); for text, `incrlabel` increments a trailing number or letter by k·incrlabel. Copies that fall outside the page area are not drawn.
**Page option.** `page1only` (first page only) or `notonpage1` (all but the first).
**Keywords.** `${…}` text is resolved at plot time from the title block, sheet and project variables; OKM reports the keywords used and warns about unknown names.
**Preview.** Write a temporary blank schematic of the chosen paper that references the sheet and has the given title block, then plot it with `kicad-cli sch export svg`.

## A-INV-SCH-18 Annotation options

Extends A-SCH-16.
- **Order.** `x`: sort placed units per sheet instance by (x, y) of the symbol origin; `y`: by (y, x).
- **Numbering.** `first_free`: lowest free number ≥ `start_number` per prefix across the project. `sheet_x100`/`sheet_x1000`: for a sheet instance with page number p (integer part; non-numeric pages use their position in depth-first order), numbers start at p × 100 + 1 (or × 1000) and take the lowest free number in that block; overflow past the block → `unresolved` with reason `sheet_block_full`.
- **Reuse.** By default every number used anywhere in the project stays reserved. `allow_reuse`: numbers held only by symbols being re-annotated in this run are freed first.
- **Clear.** Set the Reference field and every `instances` reference in the scope to `<prefix>?` (power symbols only with `include_power`), keeping units.

# Part 10.3. PCB (inventory-derived)

Prose algorithms for the inventory-derived PCB tools. Geometry uses pyclipper (MIT) for polygon booleans and offsets; integer coordinates are KiCad nanometres (mm × 1e6), so clipping is exact on the board grid. Sources are KiCad's public documentation (docs.kicad.org PCB Editor manual, dev-docs file-format pages) and standard computational-geometry texts (de Berg et al., *Computational Geometry: Algorithms and Applications*; Vatti, "A generic solution to polygon clipping", CACM 1992).

## A-INV-PCB-01 Shape transforms (`transform_board_shapes`)

**Inputs to polygons.** Each item becomes either a polyline chain (open lines/arcs) or a closed region. Closed regions: polygons, rectangles (rounded corners as arcs), circles, and chains of lines/arcs whose ends meet within 1 nm. Arcs are kept as arcs for corner operations; for booleans and offsets they are flattened with the chord error `arc_approximation.max_error` from board setup (default 0.005 mm), the same tolerance KiCad uses for zone fills.

**Corner operations.**
- *Fillet* (radius r) at a corner between two straight segments with interior angle θ: the tangent distance is d = r / tan(θ/2). If d exceeds the shorter adjacent segment length, r is clamped to the largest radius that fits (warning `fillet_radius_clamped` with the corner position). The segments are shortened by d and an arc of radius r is inserted; arc start, mid and end are written exactly.
- *Chamfer* (distance c): both segments shortened by c, a straight segment joins the new ends; clamped like fillets.
- *Dogbone* (radius r) for routed inside corners: a circle of radius r is placed on the bisector at distance r from the corner, outside the material, and the corner is replaced by the arc of that circle that removes the inside corner. Only concave (reflex, seen from the board) corners are changed.
- *Extend to meet*: two lines are extended to their intersection point; parallel lines are an error.

**Booleans.** `merge` = union, `subtract` = first minus union of others, `intersect` = intersection of all, each with the non-zero fill rule on the integer polygons; results with holes are kept as polygons with holes (KiCad polygons support holes). Results are written as new polygon shapes on the first item's layer with the first item's stroke; originals are deleted unless `keep_originals`.

**Simplify** uses Ramer–Douglas–Peucker with tolerance ε on each ring, never reducing a ring below 3 vertices. **Offset** uses round-joined polygon offsetting (pyclipper `JT_ROUND`, arc tolerance = `max_error`). **Heal** joins open chain ends whose distance is ≤ `distance`: ends are paired greedily by increasing distance, each pair is joined by moving both ends to their midpoint; the result must form closed chains or the gap list is reported.

**Convert.** To `zone`/`rule_area`: the closed region becomes the zone outline (holes become zone holes); zone defaults come from `add_zone`. To `lines`: each ring becomes line and arc segments. To `tracks`: each open or closed chain becomes copper tracks/arcs on a copper layer with the given net and the net class width. To `arc`: three selected points or a line pair with a common end define the arc.

**Zone operations.** `add_cutout` adds a hole ring to a zone outline (the hole must lie inside the outline). `merge_zones` requires same net, same layer set and overlapping outlines; the union becomes the first zone's outline and the others are deleted. `duplicate_to_layer` copies a zone with a new UUID onto another copper layer (net kept). `add_similar_zone` creates a new zone with the source's settings and a new outline.

**Validation.** Every result ring must be simple (no self-intersections; checked with a sweep-line test) and have area > 0; otherwise `plan_blocked` (`result_self_intersecting`). Locked items are refused (P9).

## A-INV-PCB-02 Graphics import from DXF and SVG (`import_graphics`)

**DXF.** Read with ezdxf. Units: `$INSUNITS` when `dxf_units: auto` (1 = inch, 2 = foot, 4 = mm, 5 = cm, 6 = m, 0/unknown → mm with a warning). Entities: LINE → line; ARC → arc (DXF arcs are counter-clockwise in a Y-up frame; KiCad's frame is Y-down, so Y is negated and the arc orientation reversed); CIRCLE → circle; LWPOLYLINE/POLYLINE → segments, with bulge values converted to arcs (included angle = 4·atan(bulge)); ELLIPSE and SPLINE → flattened polylines within `max_error` (reported in `skipped` as approximated); INSERT (blocks) expanded with their transforms; TEXT, MTEXT, HATCH, DIMENSION, IMAGE are skipped and listed. Only entities on `dxf_layers` (when given) are imported.

**SVG.** Shared parser with `import_svg_logo` (A-PCB-12): paths, basic shapes and transforms; curves flattened within `max_error`; `<text>` skipped.

**Placement and scale.** Coordinates are converted to mm, multiplied by `scale`, Y negated (DXF only; SVG is already Y-down), then translated so that the source origin lands on `origin` (`placement: origin`) or the bounding box's top-left lands on `origin` (`fit_at`).

**Output kinds.** `as: lines` writes each primitive with `line_width`. `as: polygons` chains primitives into closed rings (end-matching within 1 µm), writes filled polygons, and leaves open chains as lines. Targets: board graphics (the layer), schematic polylines/arcs/circles (stroke `line_width`), footprint graphics (layer in footprint coordinates relative to the footprint anchor at `origin`).

## A-INV-PCB-03 Board statistics without `pcb export stats` (KiCad 9 engine)

Counts and measures follow the definitions in KiCad's Board Statistics dialog documentation:
- *Footprints* by side (layer of the footprint) and mounting attribute (`smd`, `through_hole`, neither = unspecified); `exclude_footprints_without_pads` drops footprints with zero pads.
- *Pads* by type (smd, through-hole plated, NPTH, connector). *Vias* by type from the via's type token.
- *Board area*: the area of the outline region built from Edge.Cuts (A-EXP-16 extent construction, then polygon area with holes from inner closed rings); `subtract_holes_from_board` also subtracts drilled hole areas (pads and vias) inside the outline.
- *Copper area per layer*: union of filled zone polygons, track and arc outlines (capsules), pad copper shapes and via annular rings on that layer; `subtract_holes_from_copper` subtracts drilled holes. The union uses pyclipper; area by the shoelace formula on the integer polygons.
- *Drill table*: grouped by (diameter rounded to 1 µm, shape round/oval, plated), with layer pair for vias and counts.
- *Minima*: smallest track width, via diameter and drill among items present.
The KiCad 10 engine parses `kicad-cli pcb export stats --format json` into the same output schema; fields kicad-cli does not provide are computed as above and listed in `sources` as `derived`.

## A-INV-PCB-04 Board-setup section model

Each section in `get_board_setup`/`set_board_setup` maps to fixed locations, kept in the adapter's version table:
- `.kicad_pcb` `setup` block: `mask_paste` (pad-to-mask clearance, minimum web, mask-to-copper clearance, paste clearance and ratio, mask bridges), `via_tenting` (KiCad 9/10 tenting tokens), `zone_hatch_offsets` (10), `plot_settings` (the `pcbplotparams` block), `finish` and dielectric constraints (stackup header tokens), `teardrop_defaults` where the file holds them.
- `.kicad_pcb` header: `page` (paper), `title_block`.
- `.kicad_pro` `board.design_settings`: `text_defaults` (per layer class), `dimension_defaults`, `arc_approximation` (max error, fillets outside zones, minimum thermal spokes), `teardrop_defaults` when the project file holds them on that version.
A partial `values` object is merged key by key into the current section. Writing never moves a key between files. When one call's section spans both files (none currently does), the tool would require a journal; the schema prevents it by assigning each section to one file. KiCad 10-only keys are rejected on 9-format files before any write.

## A-INV-PCB-05 Layer enable/disable and stackup rows (`set_board_layers`, `add_layer`)

1. Build the target layer set: copper layers F.Cu, In1…In(n−2), B.Cu for `copper_count` n; plus requested optional layers; minus disabled ones.
2. For each removed layer, count items on it (tracks, arcs, vias whose span starts or ends there, zones with that layer, graphics, text, footprint children). Non-zero counts block unless `delete_items`.
3. Stackup: when copper layers are added, insert for each new inner copper layer one copper row (thickness 0.035 mm) and one dielectric row (core/prepreg alternating, thickness 0.1 mm, εr 4.5, loss tangent 0.02), placed so the stackup order matches the copper order; when removed, delete the copper row and the dielectric row directly below it. Rows the user edited are never rewritten. The planned total thickness is reported; OKM does not rescale existing dielectrics.
4. Layer ids come from the file version's table (A-PCB-06); identity in all inputs and outputs is the canonical name. User names and types are written in the layer table; `jumper` type only on inner copper layers in 10-format files.

## A-INV-PCB-06 Generated tables

- *Stackup table*: columns Layer, Type, Material, Thickness (mm), εr, Loss tangent, Colour; one row per stackup row in order, followed by a total-thickness row. Values from the board's stackup block.
- *Board characteristics*: rows Copper layer count, Board thickness, Min track width / clearance (from `get_design_rules` and net classes), Min hole size, Copper finish, Castellated pads, Plated board edge, Impedance control, Board size (outline bbox), formatted in `units`.
- *Drill table*: from A-INV-PCB-03's drill table; columns Diameter, Shape, Plated, Count, Layers; sorted by diameter. Slot sizes shown as width × length.
Cell text is plain; the table is placed at `origin` with column widths from text extents (A-INV-PCB-11) plus 1 mm padding. Regenerating the same content on an unchanged board produces identical cells (deterministic).

## A-INV-PCB-07 Geographical reannotation and back-annotation

**Sort keys.** For each footprint in scope, take its position (anchor, or its reference text position when `sort_by: reference_text_position`) and round x and y to the nearest multiple of `grid`. For direction `top_to_bottom_left_to_right` the key is (y, x): rows top to bottom, then left to right; the other seven directions permute and negate the two keys accordingly. Back-side footprints are viewed from the back: x is mirrored for left/right directions, as KiCad's dialog does.

**Numbering.** Group footprints by reference prefix (letters before the first digit, after removing side prefixes when `remove_prefixes`). Within each prefix, assign numbers in sort order starting at `front_start` on the front and `back_start` (or after the highest front number) on the back. Excluded footprints (locked with `exclude_locked`, prefixes in `exclude_prefixes`, out of scope) keep their references, and their numbers are skipped by the counter to avoid collisions.

**Applying renames.** Renames are a permutation; to avoid transient duplicates the plan is applied in one step (file rewrite or one commit), never sequentially. Each footprint's symbol path identifies the schematic symbol instance; the schematic is updated per sheet instance path in the symbol's `instances` block (A-SCH-06), all units together. The board and schematic writes form one journal transaction (A-X-03).

**Back-annotation of swaps and renames (`backannotate_footprints scope: all`).** References, values, fields and attributes are copied from the footprint to every unit of its linked symbol instance. Net renames: find the schematic net (via the kicad-cli netlist) that contains the footprint's pads; if exactly one label (local, global or hierarchical) names that net, rename it; otherwise report `multiple_driving_labels`. Pin swaps: for two pads of one footprint whose nets are exchanged relative to the schematic, find the items attached to each symbol pin (a label at the pin or at the end of a stub); if both pins end in labels, exchange the label texts; otherwise report `swap_needs_manual_rewire`.

## A-INV-PCB-08 Pad and padstack model

A pad is modelled as: type, hole (shape, size, offset, plating), and a padstack. The padstack mode is `normal` (one copper shape on all copper layers), `front_inner_back` (three shapes: F.Cu, every inner layer, B.Cu) or `custom` (one shape per copper layer). Each copper shape has shape kind, size, offset, rotation, roundrect ratio, chamfer ratio and corners, trapezoid delta, or custom primitives with an anchor shape. Per-layer copper presence is then reduced by `unconnected_layer_removal`: a layer keeps its copper when the pad is on that layer's start/end (outer) layers or a track, arc, zone fill or via of the same net touches the pad on that layer. Polygon output: each shape is converted to a polygon in board coordinates (rotation then translation), round parts flattened at `max_error`. Validation: plated holes must be smaller than every copper shape that surrounds them; SMD pads have no hole; NPTH pads have no net.

## A-INV-PCB-09 Bulk deletion and copying of board items

**Deletion.** Select by kind, then filter by layers, nets, region (item bounding box fully inside) and footprint side; locked items are excluded unless `include_locked`. Zone fills (`zone_fills`) delete only the filled polygons, not the zones. The deletion set is computed on the snapshot and written as one change.

**Copy.** Serialise the selection to S-expressions (file route) or via the selection-to-string command (live). Apply transforms in order: rotate about the reference point, then translate by `offset` (or `place_at − reference_point`). Assign a fresh UUID to every object and every nested object (pads, footprint children, zone fill segments are dropped and the zone marked unfilled). Map net names through `net_map`; nets absent from the target are created (KiCad 9 net table entries). Reference policy: `keep`, `reset` (prefix + `?`), or `increment` (next free number per prefix on the target board). Net-merge check: after mapping, a copied copper item that overlaps existing copper of a different net on the same layer (polygon intersection with clearance 0) blocks the plan.

## A-INV-PCB-10 Board search and hit test

Text search compares against reference, value, every footprint field, free text, text-box text, net names, pad numbers, group and zone names, case-folded unless `match_case`. Hit test: every item whose shape on the given layer (or any layer when absent) lies within `radius` of the point; distance is 0 inside the shape, else the Euclidean distance to its outline. Ties are ordered by KiCad's selection priority: pads, vias, tracks/arcs, footprint text, graphics, zones, footprints. The live path asks KiCad's hit-test command for each candidate and keeps those it confirms.

## A-INV-PCB-11 Text extents without KiCad (approximation)

For KiCad's stroke font: glyph advance ≈ 0.9 × size for upper-case and digits, 0.75 × size for lower-case, 0.5 × size for space and narrow punctuation (`i l . , : ; ! |`), plus the stroke thickness at each end; height = size (cap height) plus thickness; italic adds tan(12°) × size to the width. These ratios are measured once from KiCad's own `ipc_text_extents` replies on a calibration string during development and stored as a table; the result is always flagged `approximate`. TrueType fonts are not approximated.

# Part 10.4. Placement (inventory-derived)

## A-INV-PLC-01 Layout replication: matching by sheet path, then topology (`replicate_layout`)

**Channels.** A channel is a set of footprints: those whose symbol path starts with a sheet instance path (`{sheet}`), those inside a placement rule area (`{rule_area}`; footprint anchor inside the outline), or an explicit reference list. Default targets for a sheet source are every other instance of the same child sheet file (from the root schematic's hierarchy, A-SCH-54).

**Step 1 — sheet path.** For a source footprint with symbol path `/<source instance>/<symbol uuid>`, the counterpart in a target channel is the footprint with symbol path `/<target instance>/<same symbol uuid>`. This is exact for reused sheets, because KiCad keeps the symbol UUID and varies only the instance part of the path.

**Step 2 — topology** (for footprints left unmatched, or with `match: topology`). Build for each footprint a signature: (footprint library id, pad count, sorted multiset of (pad number, degree of its net inside the channel)). Candidates must have equal signatures. Then refine iteratively in the style of the Weisfeiler–Lehman colour refinement used for graph isomorphism testing: a footprint's colour is its signature plus the multiset of colours of footprints sharing a net with it through the same pad numbers, repeated until stable (at most the channel size iterations). Footprints whose final colour is unique on both sides are matched; ties are broken by relative position to already matched footprints (nearest after aligning on the anchor pair); remaining ties stay unmatched and are reported.

**Net map.** For each matched pair and each pad number, the source pad's net maps to the target pad's net. A source net mapped to two different target nets is a conflict (`unmapped_net`); copper on that net is not copied. Nets wholly outside the channel (e.g. GND) map to themselves when both sides agree.

**Transform.** The anchor pair (default: the source footprint with the lowest reference and its counterpart) defines a rigid transform: rotation Δθ = θ_target − θ_source, and translation so the source anchor maps onto the target anchor; a side difference adds a mirror about the anchor's X axis. Each matched target footprint gets the transformed position, rotation and side of its source; copied copper and graphics are transformed the same way and receive new UUIDs and mapped nets (net mapping rule shared with A-RTE-11).

**Plan contents.** Moves (skipping locked targets unless allowed), items to add, existing target-channel copper to replace (copper on target nets inside the target's region when `routing` is copied), and items to remove when `other_items: remove`. Before and after scores use `score_placement`. The plan is deterministic: sorting by reference and UUID everywhere.

## A-INV-PLC-02 Placement rule area generation (`generate_placement_rule_areas`)

For each source (sheet instance, component class or group): collect placed footprints (exclude footprints whose anchor is outside the board outline's bounding box by more than 100 mm, reported as `unplaced`). For each footprint take its courtyard polygon (front, else back; else the pads' bounding box grown by 0.25 mm) in board coordinates. `bbox`: the axis-aligned box of all polygons grown by `margin`. `convex_hull`: the convex hull (Andrew's monotone chain) of all polygon vertices, offset outward by `margin` with round joins (pyclipper). The rule area is written on the requested copper layers with keep-out flags all off, placement enabled, placement source type and source name set, and name from `name_pattern`. Existing areas created for the same source and type are replaced when `replace_existing` (matched by placement source, not geometry), so re-running on an unchanged board is a no-op. Overlaps between generated areas are computed by polygon intersection and reported, not resolved.

# Part 10.5. Routing (inventory-derived)

These support the inventory-derived tools in `routing.md`. Sources are KiCad's public documentation (PCB Editor manual: track cleanup, teardrops, length tuning, net inspector, zones, vias), standard computational geometry, and published transmission-line texts (cited where used). No MCP server was a source.

## A-INV-RTE-01 Track and via cleanup
**Input:** the board's tracks, arcs, vias, pads and zones (live serialisation or file), the selected checks and nets.
**Approach.**
1. Build the copper connectivity graph (A-INV-RTE-03) without zones for the `dangling_tracks` and `redundant_vias` checks, with stored zone fills for `shorts`.
2. `zero_length`: a segment whose end points coincide within 1 nm, or an arc whose three points do.
3. `track_in_pad`: a segment whose whole outline (capsule of its width) lies inside the outline of one pad of the same net on that layer.
4. `dangling_tracks`: a track end that touches no other copper item of the net (pad, via, track end or interior, zone fill). Remove such tracks, rebuild touched nodes, and repeat until no new dangling end appears (bounded by the track count). A track whose both ends touch something is never dangling, even if it is part of an isolated island.
5. `redundant_vias`: (a) two or more vias of the same net whose centres coincide within 1 nm and whose spans overlap: keep the one with the largest span, then the larger diameter, then the lower UUID; (b) a via whose copper connections all lie on a single layer (counting pads, tracks and fills) and that is not marked free: it carries no layer change and is redundant.
6. `merge_collinear`: walk chains of straight segments of one net, width and layer whose shared end point has exactly two items attached (the two segments). Two segments merge when their directions are parallel within 1e-6 rad and they point the same way along the chain. The chain becomes one segment from its first to its last point.
7. `shorts`: any track or arc whose copper contacts copper of another net (A-RTE-02 contact test). Report the track and both nets. Apply deletes the track; when both nets' copper would still touch through other items, those items are also reported (but only listed tracks are deleted).
**Constraints.** Locked items are reported with `action: keep_locked` unless `include_locked`. The plan is deterministic: findings are ordered by check, then net, then UUID; the plan revision hashes the board revision plus the ordered findings.
**Expected results.** Applying twice is a no-op the second time (`changed: false`). DRC's unconnected-item count never rises because of a cleanup that does not include `shorts`.

## A-INV-RTE-02 Track fillet, chamfer, break and merge
**Fillet.** For two straight segments sharing an end point P with unit directions u (pointing away from P along the first) and v (along the second) and interior angle θ = arccos(u·v), the tangent distance from P to each tangency point is d = r / tan(θ/2). Refuse (skip with `segment_too_short`) when d exceeds either segment's length less a 1 µm margin; skip with `angle_too_small` when θ < 1° or > 179° (nearly straight). Tangency points T1 = P + d·u, T2 = P + d·v. The arc's midpoint lies on the bisector at distance r / sin(θ/2) − r from P towards the arc centre side: M = P + (r/sin(θ/2) − r)·(u+v)/|u+v|. The segments are shortened to T1 and T2 and an arc track (T1, M, T2) is added with the same net, layer and width.
**Chamfer.** Same T1, T2 with d = `distance`; a straight segment T1–T2 replaces the corner.
**Break.** Project `point` onto the segment (or arc); it must lie within 0.001 mm of the item and at least 1 µm from either end. Split into two items sharing the projected point; arcs are split by computing new midpoints on each sub-arc (centre and radius from the original three points).
**Merge.** As A-INV-RTE-01 step 6, restricted to the listed UUIDs, which must form one chain.
**Constraints.** Only same-width, same-layer pairs; the new copper passes A-RTE-02 (other-net contact). The result keeps connectivity: every item end that touched something before still touches the same items, or the shortened end now touches the new arc or segment.

## A-INV-RTE-03 Copper connectivity graph
**Nodes:** pads (per copper layer they are present on, using padstack presence), tracks, arcs, vias (on every layer in their span, honouring unconnected-layer removal where the file says the ring is absent), and zone fill islands (each filled polygon of each layer is one node).
**Edges:** two nodes on a shared copper layer are connected when their copper outlines touch or overlap: segment/arc outlines are capsules of half-width; pads use their shape polygon (rounded rectangles and custom shapes flattened to ≤ 0.001 mm chord error); vias are circles of their diameter on the layer; fill islands are polygons with holes. A spatial index (uniform grid or R-tree over bounding boxes) limits pair tests.
**Query.** Breadth-first search from the start node; `kinds` filters only the output, not the traversal. When `through_zones` is false fill-island nodes are not traversed. Nodes of a different net reached through contact are collected in `other_nets_touched` (a short). `fills_stale` is true when any traversed zone has no stored fill or its stored fill predates a later change detectable in the file (KiCad stores no fill timestamp, so OKM treats a zone as stale only when it has no fill polygons).
**Expected results.** On the live KiCad 10 path `GetConnectedItems` is used instead; tests compare both on the same board and require identical UUID sets for boards without zones; with zones, differences are allowed only for fills that KiCad recomputes.

## A-INV-RTE-04 Meander (tuning pattern) generation
**Input:** one straight segment (single), two parallel segments (differential pair), or the shorter member's segment (skew); the target; spacing s, amplitude bounds [a_min, a_max]; corner style and radius ratio; single-sided flag; the other-net copper nearby.
**Length to add.** ΔL = L_target − L_current, where L_current is the net's routed length from A-INV-RTE-05 (for skew: the length difference between members; for delay targets: Δdelay / delay_per_mm of the layer from the tuning profile). ΔL ≤ 0 → status `too_long` (KiCad cannot shorten by meandering) and nothing is written.
**Shape.** Along the segment of length ℓ, place n "trombone" loops of pitch 2s (each loop: up, across s, down, across s). A loop of amplitude a with sharp corners adds 2a to the path. With rounded corners of radius ρ = ratio·s/2, each of the loop's four 90° corners shortens the path by (2 − π/2)·ρ, so ΔL_loop = 2a − 4(2 − π/2)ρ. A 45° chamfer of setback c shortens each corner by (2 − √2)·c instead. Choose n = floor((ℓ − 2·lead) / (2s)) with lead = s (straight lead-in and lead-out), then solve the equal-loop amplitude a = (ΔL/n + 4(2 − π/2)ρ) / 2; if a > a_max, report `too_short` with the reachable length; if a < a_min, reduce n until a ≥ a_min or n = 1. A final partial loop absorbs the residual so the length is met within the tolerance.
**Single-sided.** Loops go to one side only; double-sided alternates sides, halving the needed amplitude for the same ΔL.
**Differential pair.** The meander is computed for the pair's centreline with the pair gap g; each member is offset by ±(w+g)/2 from the centreline (parallel offset curves, corners concentric so the gap is constant). The inner member's corners use radius ρ − (w+g)/2 (minimum 0), outer ρ + (w+g)/2. Lengths of both members are recomputed; the pair target refers to the average unless the target is skew.
**Skew.** Only the shorter member is meandered, with small bumps of amplitude ≥ a_min, to make |L_P − L_N| ≤ tolerance.
**Clearance.** Each loop's swept capsule (amplitude + w/2 + net clearance from the effective net class) must not overlap other-net copper or Edge.Cuts; otherwise the amplitude of that loop is reduced (warning `clearance_limited`) or the loop dropped; when the target can no longer be reached → `plan_blocked` (`no_room`).
**Output in the file.** The generated tracks and arcs are grouped under a tuning-pattern generator object whose parameters (target, spacing, amplitudes, corner style, side) are stored with the version-table token form, so KiCad can regenerate the pattern; see A-INV-RTE-08 for token handling.
**Expected results.** Achieved length within tolerance; generated copper connects exactly to the original segment end points; DRC shows no new clearance violations.

## A-INV-RTE-05 Net length and delay
**Track length:** sum over tracks of segment length; arcs use r·Δθ from the three points.
**Via length:** for each via on the path, the stackup distance between the outermost copper layers actually used by the net's copper on that via (not the full span), from the board's stackup thicknesses (copper and dielectric). Without a stackup, use the board thickness for through vias and an equal split per layer otherwise (warning `stackup_assumed`).
**Pad-to-die:** the pad's die length (and die delay on KiCad 10) for each pad of the net (for `from_to`, only the two end pads).
**Total:** track + via + die (when included). Routed length counts every copper item of the net (the Net Inspector convention), not one path; `from_to` instead finds the shortest copper path between the two pads in the A-INV-RTE-03 graph (edge weight = item length traversed; for a track entered at one end and left at the other, its full length) and sums along it.
**Delay:** per layer, delay_per_mm from the net class's tuning profile (10); otherwise from εeff of the layer's geometry computed with A-CALC-03 (microstrip on outer layers, stripline on inner) as t_pd = √εeff / c (c = 299.792458 mm/ns), and via delay from the profile or barrel length × √εr / c. Each value states its `delay_source`.
**Expected results.** Matches KiCad's Net Inspector values within 0.001 mm on the fixture where the inspector data was recorded.

## A-INV-RTE-06 Copper thieving pattern
1. Region R = given polygon or the board outline (A-EXP-16 outline loop), intersected per layer with the complement of: every other copper item's outline grown by `clearance` (pads, tracks, vias, zone fills, graphic copper), Edge.Cuts grown by `edge_clearance`, rule areas that forbid copper or zones on that layer (when `respect_rule_areas`), and NPTH holes grown by `clearance`.
2. Lattice: rows at y = y0 + k·p, columns at x = x0 + j·p (+p/2 on odd rows when `stagger`), anchored at the region's bounding box corner rounded to the pitch so the pattern is stable between runs.
3. Dots and squares: keep each element whose full shape (circle of diameter `element_size`, or square of side `element_size`) lies inside R. Crosshatch: build a grid of lines of width `element_size` at pitch p in both axes, clip with R (polygon boolean, pyclipper), and drop slivers narrower than the line width.
4. Count before creating; refuse above `max_elements`. Report copper-area fraction of the layer before and after (copper area from pads, tracks, fills and the new elements over the outline area).
**Expected results.** No element is closer than `clearance` to other copper or `edge_clearance` to the edge (verified by DRC, which treats the elements as unconnected copper).

## A-INV-RTE-07 Teardrop bulk scoping
Targets are the union of: pads (when `pads`), restricted to SMD pads when `smd_pads` is set and to round/rectangular shapes per `round_shapes`/`rect_shapes`; vias (when `vias`); track-to-track junctions (when `track_to_track`: points where a narrower track meets a wider one of the same net). Then filter by `nets`, `netclasses`, `references` (pads only). Locked items are skipped unless `include_locked`. Only items that have at least one track attached are listed (a teardrop needs a track). `add` sets the item's teardrop enable flag and, when `params` is given, its per-item parameters; `remove` clears the flag and leaves stored parameters. Teardrop copper is produced by KiCad at fill time, so the tool only edits settings; the plan's `after` column is the flag state.

## A-INV-RTE-08 Via and pad machining, protection and generator token model
KiCad's published board-format pages do not document KiCad 10 tokens for via protection (IPC-4761 features: tenting, covering, plugging, filling, capping), backdrill, counterbore/countersink post-machining, tuning-pattern generators or tuning profiles. OKM therefore:
1. Keeps one **feature table** in the version adapter: for each feature, the file-format version range that has it, the token path, field names, units and enum spellings, and the IPC property names. The table entries are derived from boards written by KiCad 10 itself (fixtures generated in the KiCad GUI by the fixture author and saved under Apache-2.0), never from other servers.
2. Writes a feature only when the file's version is in range; otherwise `unsupported_capability` naming `fmt_<feature>` and `required_version`.
3. On read, maps tokens to the tool's JSON fields; unknown sub-tokens under a known block are preserved verbatim on rewrite and reported in `warnings` (`unknown_token_preserved`).
4. Round-trip tests: create the feature with OKM on a KiCad 10 fixture, run `kicad-cli pcb upgrade --force` to a copy, and require the parsed feature values to be identical; also `kicad-cli pcb export drill --generate-report` must list backdrills.
**Validation rules (public engineering constraints).** Backdrill diameter > finished drill; the must-cut layer lies inside the via's span and on the drilled side; countersink angle in (0°, 180°); counterbore depth < board thickness; microvias span adjacent layers with one outer (KiCad's documented microvia rule).

## A-INV-RTE-09 Zone property edit and per-layer overrides
1. Resolve the zone by UUID; refuse rule areas.
2. Validate every field independently, then the combinations: `below_area` needs `min_island_area`; `hatch` parameters require gap > 0 and width > 0; `corner_radius` ≥ 0; override keys ⊆ `layers`; when `layers` changes, overrides for removed layers are dropped with a warning.
3. Outline replacement: validate as A-RTE-08 (simple polygon); keep cut-outs whose polygons lie strictly inside the new outline.
4. File path: rewrite the zone block in place, preserve unknown tokens, drop stored fills (stale) and report `zone_unfilled`. Live path: one IPC update of the zone item with the settings types; then optional refill.
**Expected results.** A refill by KiCad after the edit honours the new settings (checked by DRC and by comparing fill area changes in scenarios).

## A-INV-RTE-10 Tuning profile storage and computation
Profiles are stored in the project file's board settings (KiCad 10 location from the version table). `upsert` replaces the profile of that name; layers and via delays are validated against the board's copper layers. With `compute_from_stackup`:
- `delay`: for each layer row with a width (and gap for differential), compute εeff with A-CALC-03 (outer layers: microstrip or coupled microstrip over the adjacent dielectric; inner layers: symmetric or offset stripline between the two nearest planes, using the stackup thicknesses and εr), then delay_ps_per_mm = 1e3·√εeff / c with c in mm/ns.
- `width_and_delay`: synthesise width (single) or width with the given gap (differential, solving for Zdiff) to meet `target_impedance` using the synthesis mode of A-CALC-03 (bisection on width in 0.05–5 mm, tolerance 0.1 Ω), then compute delay as above.
- Via delays: barrel length between the two layers from the stackup × √εr(average of crossed dielectrics) / c.
Each computed value is marked `computed: true` with the model name; a warning notes closed-form accuracy.

## A-INV-RTE-11 Component-class assignment rules
Classes and rules are stored in the project file's component-class section (KiCad 10 key names from the version table). Evaluation for the `matches` report: for each footprint, a rule matches when its key matches the pattern (wildcards `*`/`?`, case-sensitive as KiCad's net-class patterns, OQ-59); `side` compares the footprint's layer side; `rotation` compares the normalised rotation within ±0.01°; `field` compares the named field's text; `sheet` compares the footprint's sheet path (from the `sheetfile`/`sheetname` properties KiCad writes); `expression` is parsed with the custom-rules parser and, when it uses only functions OKM evaluates (the subset of A-INV-VER-01), evaluated; otherwise the class's matches for that footprint are reported as `unknown`. `match: all` needs every rule to match, `any` at least one.

## A-INV-RTE-12 Board net rename, merge and delete
1. Collect every item carrying the net: pads, tracks, arcs, vias, zones, copper graphics (and on KiCad 9 the net table entry). Copper graphics follow the net on `rename` and `merge`; on `delete` they stay, with no net.
2. `rename`: refuse when the new name exists (`conflict`). Rewrite names (KiCad 10: item net names; KiCad 9: net table name, items keep their code). Net-class patterns that matched the old name are listed but not edited.
3. `merge`: rewrite all items to the target net; on KiCad 9 rewrite codes to the target's code and drop the old table entry.
4. `delete`: without `delete_copper`, refuse if any non-pad copper carries the net; otherwise delete those items and set pads to no net; on KiCad 9 remove the table entry.
5. Zones whose net changes lose their fill (warning `zone_unfilled`); `refill_zones` fills them again.
6. Live (KiCad 10, board open in KiCad): one commit. Tracks, arcs, vias, zones and graphics go through `UpdateItems` with the new net name; KiCad creates a net when an item names it. KiCad refuses a pad sent alone (`ISC_INVALID_TYPE`), so each footprint with a pad on the net is sent whole with its pads' new nets in the same request (footprints the API cannot carry are refused as for other footprint edits). Read back: every changed item carries the new net, and no item carries the old name. A live board with a net table (KiCad 9) is refused (`not_permitted`, `file_open_in_kicad`): the API cannot change the table.
7. If a schematic is found for the board (A-PRJ-01), `schematic_mismatch` is true for any action, since the next `update_pcb_from_schematic` or DRC parity check will disagree.

# Part 10.6. Verification (inventory-derived)

## A-INV-VER-01 Best-effort constraint resolution (`check_clearance explain_rules`)

Goal: say which setting determines the copper clearance between two items, without claiming more certainty than a re-implementation can have. KiCad's DRC remains the authority.

1. **Candidates.** Collect: the board minimum clearance (`board.design_settings.rules.min_clearance`); the clearance of each item's net class (for several classes on one net, the effective aggregate per the class priority order in `.kicad_pro`); footprint- and pad-level clearance overrides on either item; zone clearance when one item is a zone; and every custom rule with a `clearance` constraint (A-INV-VER-03 parser).
2. **Rule applicability.** For each custom rule evaluate `layer` (does the measured layer match?) and `condition` with a three-valued evaluator (true / false / unknown), trying both item orders (KiCad tests A/B both ways). Supported terms: item properties KiCad's custom-rules documentation lists that OKM can read from the file (`NetName`, `NetClass`, `Type`, `Layer`, `Reference`, `Pad_Type`, `Hole_Size`, `Width`, `isPlated()`, `existsOnLayer()`, `memberOfSheet()`, `hasComponentClass()` (10), `getField()`), string and numeric comparisons, `&&`, `||`, `!`, and simple wildcards. Functions that need KiCad's geometry or connectivity (`intersectsArea`, `insideCourtyard`, `enclosedByArea`, `fromTo`, `isCoupledDiffPair`, …) evaluate to unknown and the rule goes into `unevaluated` with `needs_kicad_geometry`; unknown function names give `unsupported_function`.
3. **Precedence.** Following KiCad's documented order: among custom rules that apply, the last one in the file wins; a custom rule that applies overrides net class and board values; overrides on pads/footprints take the maximum with the net-class value as KiCad documents for local clearance overrides; the board minimum is a floor.
4. **Result.** `required_clearance` = the winning value when every candidate's applicability is known; otherwise the maximum over the winning known value and every unknown candidate (conservative), with `complete: false`.

## A-INV-VER-02 ERC/DRC exclusion entries

KiCad stores exclusions in `.kicad_pro` as serialised violation identities: the rule key, then the identities of the involved items (UUIDs) and, for some versions, the position, joined with a separator, plus (in newer versions) a comment stored alongside. The exact per-version syntax (separator, field order, whether positions are included, whether entries are strings or `[string, comment]` pairs) is recorded in the adapter table from KiCad-written fixtures for 9 and 10; OQ-60 remains to verify it.

- **Identity from a violation.** Use the rule key and the item UUIDs exactly as `run_erc`/`run_drc` returned them (in report order); include the position in the version's unit and format when the version stores one (KiCad uses internal units; convert from mm with the version's scale, rounding to the nearest internal unit). For ERC, positions are taken from the corrected coordinates (A-VER-02) converted back to KiCad's storage form.
- **Add** appends the entry if no existing entry has the same identity (comparison ignores the comment); **remove** deletes matching entries; **update_comment** rewrites the comment of the matching entry. Unrecognised existing entries are preserved untouched.
- **Verification.** After writing, the scenario oracles re-run kicad-cli; the tool itself does not run ERC/DRC.

## A-INV-VER-03 Custom-rules parser, serialiser and validation

**Tokeniser:** quote-aware (double quotes with backslash escapes), `#` comments to end of line, parentheses, atoms; every token carries line and column. **Parser:** top-level `(version N)` and `(rule "<name>" …)` forms; inside a rule, `(layer …)`, `(condition "…")`, `(severity …)` and any number of `(constraint <type> (min <v>) (opt <v>) (max <v>))` or `(constraint disallow <kinds…>)` / `(constraint zone_connection <mode>)` / `(constraint assertion "…")`. Values keep their unit suffix (`mm`, `mil`, `in`, `ps`, `deg`, or none); the structured view converts lengths to mm and times to ps. Unknown sub-forms are kept as raw text and reported. A syntax error produces `syntax_errors` and stops structured parsing at that rule, while the spans of earlier rules stay usable.

**Condition check:** balanced quotes and parentheses inside the condition string; function names checked against the version table (functions documented for KiCad's custom-rules language); unknown names produce a warning, not an error, because KiCad adds functions between releases.

**Serialiser:** a structured rule is written as
`(rule "<name>"` newline, two-space-indented `(layer "<layer>")`, `(condition "<expr with \" and \\ escaped>")`, `(severity <s>)`, one `(constraint …)` per line with values printed in mm (or ps/deg) using the shortest exact decimal and an explicit unit, then `)`. Insertion, replacement and deletion work on spans exactly as A-VER-10. Managed blocks (`okm_layer_*` rules, the voltage-clearance block) are recognised by name prefix and markers and protected unless `include_managed`.

**Validation with KiCad:** copy the board and the candidate `.kicad_dru` into a private directory; run `kicad-cli pcb drc` with JSON output; KiCad reports rule-file parse problems as messages/violations of a rules category in its report or on stderr; any such message → `kicad_rejected`. A clean run means KiCad accepted the syntax, not that the rules are sensible. Timeout per the verification domain.

## A-INV-VER-04 PCB and footprint file lint and repair

**Structure:** the A-VER-15 string-aware scan, with root `kicad_pcb` (board) or `footprint` (footprint; legacy `module` accepted for reading). **Semantic checks** (only when the structure is sound):
- `duplicate_uuids`: every `uuid`/`tstamp` value across items; second and later occurrences reported.
- `dangling_net_references`: KiCad 9 boards — item net codes absent from the net table; KiCad 10 — pads, tracks, vias, zones whose net name is empty but whose net code token remains, or zones naming a net no copper item has (warning).
- `footprint_lib_links`: footprints with an empty or malformed `lib_id`/footprint name (warning; KiCad's "update from library" cannot work).
- `zero_size_pads`: pad size 0 in either axis.
- `unknown_layers`: layer names not in the file's layer table (boards) or the version's canonical layer list (footprints).
- `unclosed_outline`: Edge.Cuts segments whose endpoints do not chain into closed loops within 1 µm (same chaining as A-EXP-16).
- `orphan_group_members`: group member UUIDs that match no item.
- `invalid_padstack`: custom padstack modes missing required layers; hole larger than the pad on plated pads (warning).
- `duplicate_pad_numbers`: within one footprint, same number on non-jumper pads with different nets (warning; legitimate for some parts).

**Repair** applies only safe, deterministic changes to an in-memory copy: regenerate duplicate UUIDs (version-4, recorded old→new; group membership updated to follow the item that kept its position in file order), remove dangling net references (set to no net), drop orphan group members, normalise layer aliases to canonical names; `drop_zero_size_pads` only when requested. The copy is written to `repair_output` atomically and re-scanned; the result reports applied and skipped repairs. The input file is never written.

## A-INV-VER-05 Check settings and rule tables

Per KiCad version, the adapter holds: the ERC rule ids with default severities and descriptions; the DRC rule ids with defaults; the 12 pin electrical types in KiCad's order; and the default pin-conflict matrix. The tables are generated during development by running the target kicad-cli on fixtures that trigger each check and by reading KiCad's documented ERC/DRC check lists, then frozen in the repository (no runtime scraping). `.kicad_pro` stores severities as `{rule_id: "error"|"warning"|"ignore"}` and the pin map as a 12×12 integer matrix (0 = ok, 1 = warning, 2 = error); `set_check_settings` writes both cells of a symmetric pair. A rule id missing from the table for the project's version is `invalid_argument`, or `unsupported_capability` when it exists only in a newer version.

# Part 10.7. Libraries (inventory-derived)

Sources are public standards and textbooks, cited by name. No MCP server is a source.

## A-INV-LIB-01 IPC-7351B land-pattern computation (`generate_footprint`)

**Source.** IPC-7351B, *Generic Requirements for Surface Mount Design and Land Pattern Standard*, section 3 (land pattern calculation) and its fillet goal tables; IPC-7351B BGA land tables; through-hole land rules from IPC-2221B (annular ring and hole-to-lead clearance).

**Tolerance model (SMD, two-sided and four-sided leaded parts, chips).** For each pair of opposing terminals:
- Inputs from `package`: lead span L (min, max; toe to toe), terminal length T (min, max), terminal width W (min, max). Derived: S (heel to heel) min = L_min − 2·T_max, S max = L_max − 2·T_min.
- Tolerances: C_L = L_max − L_min, C_S = S_max − S_min, C_W = W_max − W_min. F = `fabrication_tolerance`, P = `placement_tolerance`.
- Fillet goals J_T (toe), J_H (heel), J_S (side) come from the owner-authored table for the package family and density level (`most` = A, `nominal` = B, `least` = C). The table is data transcribed from IPC-7351B, not code; until the owner supplies it, the tool refuses with `invalid_argument` (`reason: fillet_table_missing`).
- Root-sum-square tolerances: T_T = √(C_L² + F² + P²), T_H = √(C_S² + F² + P²), T_S = √(C_W² + F² + P²).
- Outer land extent Z_max = L_min + 2·J_T + T_T; inner gap G_min = S_max − 2·J_H − T_H; land width X_max = W_min + 2·J_S + T_S.
- Pad length (along the lead) = (Z_max − G_min)/2; pad centre at ±(Z_max + G_min)/4 from the body centre; pad width = X_max.
- Round Z up and G down and X up to the round-off grid (0.05 mm by default; 0.01 mm for pitches below 0.5 mm), as IPC-7351B recommends.
- Clamp: G_min must leave at least one pad-to-pad clearance of 0.2 mm between opposing pads and pad width must leave ≥ 0.1 mm between neighbours at the given pitch (`pitch − X_max ≥ 0.1`); when clamped, `warnings[pad_gap_below_min]` reports the original value.

**Kinds.**
- `chip`, `molded`: one pair; L = body length; T = terminal length.
- `sot`, `soic`, `ssop`, `tssop`: two rows; pins split evenly; pin 1 at top-left, counter-clockwise numbering.
- `qfp`, `qfn`, `dfn`: four (QFP/QFN) or two (DFN) rows, separate L in X and Y when the body is not square; QFN/DFN use the no-lead fillet family. Exposed pad: one pad of the given size, numbered pins+1; paste split into an n×m grid whose total area = pad area × `paste_ratio` (default 0.5), windows centred with equal gaps; optional thermal vias as through holes inside the pad.
- `bga`: ball grid rows × columns at `pitch`; land diameter from the owner-authored IPC-7351B BGA table keyed by nominal ball diameter and land type (non-solder-mask-defined by default); row letters A, B, … skipping I, O, Q, S, X, Z, then AA, AB…; `depopulated` positions omitted.
- `dip`, `pin_header`: through holes. Finished hole = max lead diameter + hole allowance (0.25 mm nominal; 0.2 most / 0.3 least density); pad diameter = hole + 2 × annular ring (IPC-2221B minimum annular ring for the class, default class 2: 0.05 mm external, rounded up so pad ≥ hole + 0.5 mm); pad 1 rectangular.
- `fpc`: one row of SMD contacts plus two mechanical pads given in `package.mount_pads`.

## A-INV-LIB-02 QR code encoding (`generate_footprint kind: qr_code`)

**Source.** ISO/IEC 18004:2015, *QR Code bar code symbology specification*.
1. Choose the most compact mode for the whole text (numeric, alphanumeric, byte with UTF-8; no Kanji mode), then the smallest version 1..40 whose data capacity at the requested error-correction level holds it. Over capacity → error giving the capacity.
2. Build the bit stream: mode indicator, character count (width by version range), data, terminator, pad to byte, pad bytes 0xEC/0x11.
3. Split into blocks per the standard's error-correction table; compute Reed–Solomon codewords over GF(256) with primitive polynomial x⁸+x⁴+x³+x²+1; interleave data then EC codewords.
4. Place function patterns (finders, separators, timing, alignment, dark module, version information for v ≥ 7), then data in the standard zig-zag order.
5. Evaluate all eight masks with the four penalty rules and pick the lowest; write format information (BCH(15,5), XOR mask 0x5412).
6. Output: each dark module a square of `module_size`; adjacent dark modules in a row merge into one rectangle; rectangles become filled polygons on the chosen layer, with a 4-module quiet zone kept clear (courtyard drawn around it). A pure-Python encoder is used (for example a permissively licensed library such as `segno`, BSD-3), so no KiCad wizard is needed.

## A-INV-LIB-03 Symbol and footprint checker rules (`check_library_item`)

Rules mirror the categories in KiCad's Symbol Editor and Footprint Editor manuals; thresholds are OKM's and listed here.

**Symbol rules** (per symbol, per unit and body style; derived symbols resolved first):
- `pin_off_grid` (warning): a pin connection point not on a multiple of `grid` (tolerance 1 nm).
- `duplicate_pin_number` (error): two pins with the same number in the same unit and body style, unless the symbol declares those pins a jumper group or `duplicate_pin_numbers_are_jumpers`, or both are hidden `power_in` pins of the same name (KiCad's stacking convention, then warning).
- `overlapping_pins` (warning): two pins whose connection points coincide in the same unit and body style with different numbers.
- `pin_missing_number` (error), `pin_missing_name` (warning when type is not `passive`).
- `invalid_reference_prefix` (error): empty prefix, prefix ending in a digit, or containing `?`, whitespace or `:`.
- `power_symbol_pin_count` (error): a power symbol (global or local) with other than one pin, or whose pin is not `power_in`; `power_symbol_pin_visible` (warning) when that pin is visible.
- `hidden_power_input` (warning): a hidden `power_in` pin on a non-power symbol (implicit net connection).
- `unit_without_pins` (warning), `graphic_outside_units` (warning: graphic on a unit number above the unit count).
- `stacked_pin_overlap` (error): a stacked-pin range overlapping another pin's number.
- `field_missing` (warning): `Reference` or `Value` missing or empty.

**Footprint rules:**
- `courtyard_missing` (error unless `allow_missing_courtyard`), `courtyard_not_closed` (error): F/B.CrtYd shapes do not form closed outlines (endpoint tolerance 1 µm).
- `pads_overlap` (error): copper of two pads with different numbers intersect on a shared layer, unless both belong to a net-tie or jumper group.
- `hole_larger_than_pad` (error): plated hole extends outside the pad copper on any copper layer.
- `npth_with_copper` (warning): NPTH pad with copper larger than its hole.
- `smd_pad_on_inner_layer` (warning).
- `mask_paste_mismatch` (warning): SMD pad without matching mask opening, or paste on a THT pad.
- `duplicate_pad_number` (warning unless the pads share a net tie, jumper group or are an intentional shared number with identical properties).
- `net_tie_pad_missing` (error): net-tie group naming a non-existent pad.
- `missing_fab_reference`, `missing_silk_reference` (warning).
- `pad_off_grid` (info, 0.01 mm).
- `graphic_on_copper_without_pad` (warning).

## A-INV-LIB-04 Generated footprint outlines, names and placeholder model

1. **Courtyard:** union of pad copper and body outline, expanded by `courtyard_excess`, snapped outward to 0.01 mm, drawn as a rectangle (or polygon for parts with mount pads) on F.CrtYd, width 0.05 mm.
2. **Fabrication:** body outline on F.Fab, width 0.1 mm, with a pin-1 chamfer of min(1 mm, 25 % of the shorter side); `${REFERENCE}` text centred, size min(1 mm, body/4).
3. **Silkscreen:** body outline on F.SilkS (0.12 mm) clipped where it would come within 0.2 mm of any pad's mask opening; pin-1 marker as a short line or dot outside the pad field.
4. **Text:** Reference above the courtyard on F.SilkS (1 mm), Value below on F.Fab.
5. **Name:** IPC-7351B-style descriptor built from kind, pitch, pin count and body size, for example `QFN50P400X400X80-17N` (pitch ×100, body ×100, height ×100, pin count, density suffix `M`/`N`/`L`). Callers may override.
6. **Placeholder 3D model:** a VRML 2.0 box of body length × width × height (mm converted to VRML units of 2.54 mm per unit as KiCad expects), centred, grey material; stored beside the library and referenced through `${KIPRJMOD}` when inside a project.

## A-INV-LIB-05 Pin table CSV format

- Header (exact names, any order): `Number, Name, Type, Style, Length, Orientation, X, Y, Unit, BodyStyle, Visible, NameSize, NumberSize, Alternates`. `Orientation` uses the domain angle convention (`0`, `90`, `180`, `270`). `Alternates` is `name:type:style` entries joined by `;`. Units mm; Y up.
- Export: one row per pin per unit and body style, sorted by unit, body style, then natural number order; UTF-8, `\n`; fields quoted when they contain the delimiter, a quote or a newline (RFC 4180 rules).
- Import: rows are matched to existing pins by (Number, Unit, BodyStyle). `merge` updates matched pins and adds new ones; `replace` also deletes unmatched pins. Unknown columns → error; missing optional columns keep existing values; blank `Type`/`Style` keep existing values. Every row is validated before any change.

## A-INV-LIB-06 Stacked-pin notation (KiCad 10)

- A pin number of the form `[a-b]` (inclusive numeric range, a ≤ b, both non-negative integers) or `[x,y,z]` (comma list of numbers or alphanumeric numbers), or a mix `[1-3,7]`, denotes one drawn pin that stands for several pad numbers.
- Expansion for netlisting, comparisons and checks yields the listed numbers in order; ranges over 1000 are refused.
- `edit_library_symbol_pins` writes the bracket form as the pin number only into KiCad 10 files. Collapsing (`stacked: collapse`) merges pins with identical name, position, type and unit into one bracket pin; exploding writes one pin per number at the same position (the KiCad 9-compatible form) and reports `stacked_pins_collapsed`/`exploded` warnings.

## A-INV-LIB-07 Image conversion outputs (`convert_image`)

Tracing is A-LIB-14 steps 1–7 (Pillow decodes the extra formats; GIF first frame; TIFF first page; ink mask as before; `negative` = `invert`). Sizing: with `dpi`, width = pixels / dpi × 25.4 mm; otherwise the given width or height with the aspect ratio kept. Output per kind:
- **symbol:** a new symbol `name` with Reference `#LOGO` (hidden), Value `name` (hidden), `in_bom no`, `on_board no`; graphics in unit 0 body style 0 as filled polylines (fill `outline`), Y flipped to the symbol's +Y-up frame, centred on the origin.
- **footprint:** as A-LIB-14 step 8 on the chosen layer; back layers mirror X. On copper layers polygons have no net.
- **drawing_sheet:** one `polygon` item holding all outlines (drawing-sheet poly-polygon form), positioned at `position` relative to the chosen corner; the drawing-sheet file uses mm with +Y down from the corner per the drawing-sheet format; appended items keep existing items untouched.
- **postscript:** a single-page PostScript level 2 file, page size = image size, one filled path per outline using the even-odd rule (holes stay empty).

## A-INV-LIB-08 PCM repositories, verification and installation

**Source.** KiCad's documented PCM repository format (KiCad's "Plugin and Content Manager" documentation on dev-docs.kicad.org and its JSON schema).
1. **Repository fetch.** GET the repository JSON (name, maintainer, `packages {url, sha256, update_time}`, optional `resources`). Verify the packages file's sha256 against the repository entry before parsing. Validate against the published schema; unknown keys ignored. Cache per URL with the repository's `update_time`; `refresh` bypasses.
2. **Compatibility.** A version is compatible when the running (or given) KiCad version is ≥ `kicad_version` and ≤ `kicad_version_max` (when present), and the platform matches `platforms` (when present). Default choice: newest `stable` compatible version.
3. **Download and verify.** Stream to a temporary file with a size cap (`download_size` × 1.1 or 512 MiB); compute sha256 and compare with the version's `download_sha256`; mismatch aborts and deletes the file.
4. **Extract.** Reject absolute paths, `..` segments, symlinks, device entries, and archives whose total size exceeds `install_size` × 1.1. Extract into a staging dir, then move into KiCad's per-version third-party directory under the package identifier.
5. **Register.** Record installed version, files and pinned state in KiCad's installed-packages file. For library packages with auto-add on, add rows `<prefix><package_identifier-derived name>` to the global symbol, footprint and design-block tables with `${KICAD<n>_3RD_PARTY}`-based URIs.
6. **Uninstall** removes only recorded files and the rows that point into the package directory. Plugins are never executed or imported.

## A-INV-LIB-09 Database and HTTP library definitions

- **`.kicad_dbl`** is JSON (KiCad's database-library documentation): `meta.version`, `name`, `description`, `source {type: "odbc", dsn | connection_string, username, password, timeout_seconds}`, `cache {max_size, max_age}`, `libraries[] {name, table, key, symbols, footprints, fields[] {column, name, visible_on_add, visible_in_chooser, show_name, inherit_properties}, properties {description, footprint_filters, keywords, exclude_from_bom, exclude_from_board, exclude_from_sim}}`. OKM writes only what the caller provides; a credential is written as a `${ENV}` reference where KiCad supports text variables, never as a literal from tool input.
- **`.kicad_httplib`** is JSON: `meta.version`, `name`, `description`, `source {type: "REST_API", api_version, root_url, token, timeout_parts_seconds, timeout_categories_seconds}`; the token is given as an environment-variable reference.
- **Test.** Database: open the connection (pyodbc when installed; SQLite via the standard library when the connection string names a `.sqlite`/`.db` file), run `SELECT COUNT(*)` per configured table with a timeout. HTTP: GET `<root_url>/v1/categories.json` (opt-in), expect a JSON array.
- **Search** (`search_symbols include_external`): database rows are found with a parameterised `SELECT … WHERE <name/description/keywords columns> LIKE ?`, limited; HTTP uses the parts listing for each category and filters locally. Results are mapped to lib ids `<nickname>:<key>`.

## A-INV-LIB-10 Library comparison (`compare_with_library`)

1. Load the placed copy (embedded `lib_symbols` entry for symbols; the placed footprint for footprints) and the library item (resolved per A-LIB-03; derived symbols flattened).
2. Normalise both: footprints are transformed back to library frame (undo position, rotation and flip), nets, UUIDs, instance paths, `path`/`sheetname`/`sheetfile` and placement-only fields removed; symbols compared with lib-id prefixes stripped from unit names. Numbers compared within 1 nm; ordering ignored.
3. Match children by identity: pins by (number, unit, body style); pads by number then position; graphics by kind, layer and geometry (rounded); fields by name; models by path.
4. Report each unmatched item as `added`/`removed` and each matched pair with any differing property as `changed`, with both values.
5. Visual diff (optional): render each side with `kicad-cli sym export svg` / `fp export svg` from temporary single-item libraries, then build a diff SVG overlaying the two in contrasting colours.

# Part 10.8. Export, reports, jobsets (inventory-derived)

Sources are public documents named in each algorithm. Formats KiCad writes but does not document (the `.rpt` and `.cmp` layouts, the jobset JSON) are taken from files that KiCad itself writes into Apache-2.0 fixtures and are pinned by round-trip tests; no MCP server is a source.

## A-INV-EXP-01 Footprint report (`.rpt`) and footprint association (`.cmp`) writers

**Input model.** The saved board parsed by the PCB document model (00-architecture §4.2): footprints with reference, value, library id, position, rotation, side, attributes, and pads with number, type, shape, size, drill, offset, layers and net.

**`.cmp` (footprint associations).** A plain-text file KiCad's PCB editor writes and its footprint assignment tool reads back. Layout: a header line identifying the format and creator, then per footprint, sorted by reference in natural order, a block `BeginCmp`, `TimeStamp = <symbol path>;`, `Reference = <ref>;`, `ValeurCmp = <value>;`, `IdModule = <lib:footprint>;`, `EndCmp`, blank line; finally `EndListe`. Exact keywords and spacing follow a KiCad-written fixture captured per supported version (version table entry `cmp_layout`), because the format is undocumented. Values containing `;` or newlines are written as KiCad does (escaped per fixture). Footprints without a schematic link get an empty path.

**`.rpt` (footprint report).** A text report: header (board file, creation date in ISO-8601 UTC unless `define_vars` fixes it, units), board extents, then per footprint a section with reference, value, footprint id, position, orientation in degrees, side, attributes, and per pad its number, shape, position relative to the board, size, drill (with oval size), orientation, layer set and net. Units per `units`; numbers formatted with 4 decimals (mm) or 5 (in). Section and key names follow the KiCad-written fixture (`rpt_layout`).

**Expected results.** Every footprint and pad on the board appears exactly once; values are read from the file, not recomputed. Determinism: identical board revision and options → byte-identical output.

## A-INV-EXP-02 IDF 3.0 board and library writer

**Source.** "Intermediate Data Format, Mechanical Data Exchange Specification for the Design and Analysis of Printed Wiring Assemblies, Version 3.0, Revision 1" (the IDF 3.0 specification, publicly distributed). Writes a board file (`.emn`) and a library file (`.emp`).

**Board file.** Sections in order:
1. `.HEADER`: file type `BOARD_FILE`, IDF version `3.0`, source system `open-kicad-mcp <version>`, date, board name, units `MM` or `THOU`.
2. `.BOARD_OUTLINE`: owner `ECAD`, board thickness from the stackup total (or the board's thickness setting), then loops. Loop 0 is the outer outline, later loops are cut-outs; each loop is a closed point list taken from the Edge.Cuts outline classifier (A-EXP-16). Arcs are written with IDF's included-angle field (positive counter-clockwise), circles as a two-point loop with 360°.
3. `.DRILLED_HOLES`: one record per via, PTH pad hole and NPTH hole: diameter, x, y, plating `PTH`/`NPTH`, associated part (reference or `BOARD`), hole type (`VIA`, `PIN`, `MTG`, `TOOL` for fiducial-like NPTH), owner `ECAD`. Oval holes are written as their circumscribed round hole with a warning.
4. `.PLACEMENT`: per footprint not excluded from the board: package name (footprint id with `:` replaced by `_`), part number (value), reference, x, y, mounting offset 0, rotation, side `TOP`/`BOTTOM`, status `PLACED` (or `ECAD`-owned).
**Library file.** One `.ELECTRICAL` section per distinct package: geometry name, part number, units, height, and a closed outline loop from the footprint courtyard (else the fab outline, else the pad bounding box, in that order). Height: from the first 3D model's bounding box when the model is STEP/WRL readable without a CAD kernel (WRL bounding box from vertex lists), otherwise `idf_component_height`.
**Constraints.** Coordinates are board coordinates with Y negated (IDF is Y-up), relative to the drill/place origin when the board has one, else to the page origin. Rotation converted to IDF's counter-clockwise degrees. Numbers with 4 decimals in MM, 1 decimal in THOU.
**Expected results.** Outline and holes round-trip through an IDF reader to within 0.001 mm; placement count equals the board's footprint count minus excluded footprints.

## A-INV-EXP-03 HyperLynx (`.hyp`) writer, best effort

**Source.** The publicly available description of the HyperLynx BoardSim `.HYP` file format (keyword reference distributed with HyperLynx documentation and reproduced in open-source format notes). OKM implements the subset needed for signal-integrity import: `{VERSION=…}`, `{BOARD_FILE}`, `{UNITS=METRIC LENGTH}`, `{BOARD … (PERIMETER_SEGMENT …) (PERIMETER_ARC …)}`, `{STACKUP (SIGNAL …) (DIELECTRIC …) (PLANE …)}` from the board stackup (thickness, εr, copper thickness, layer names), `{DEVICES (? REF=… NAME=… L=…)}` per footprint, `{PADSTACK=… (layer, shape, sx, sy, angle)}` per distinct pad/via geometry, and `{NET=<name> (SEG …) (ARC …) (VIA …) (PIN …) (POLYGON …)}` per net.
**Approach.** Units metres as the format's metric mode requires; arcs as `ARC` records; zones (filled polygons from the saved fill, if any; else outlines) as `POLYGON` with `T=POUR`; custom pad shapes approximated by their bounding rectangle (counted in `omitted`). Net names quoted when they contain spaces or braces.
**Validation.** A small OKM reader re-parses the file (balanced braces, known keywords, numeric fields) and the counts are compared with the board. Output is flagged `experimental` until an owner-approved external reader is available (OQ-EXP-INV-02).

## A-INV-EXP-04 Jobset model and editing

**Model.** A `.kicad_jobset` is a JSON document. Observed structure (KiCad 9 and 10, pinned by fixtures written by KiCad): a `meta` object with a format version, a `jobs` array of `{id (UUID), type (string), description, settings (object)}`, and an `outputs` array (destinations) of `{id, type ("folder" or "archive"), description, settings {output_path, archive format}, only (array of job ids; empty means all)}`. The version table (`jobset_schema`) records, per KiCad version, the accepted job `type` strings and each type's settings keys and their KiCad names.
**Editing.** Parse with an order-preserving JSON reader. Every edit is applied to the parsed tree in place; keys OKM does not model (at any level) are kept unchanged and in place. New jobs get settings filled from the version table's defaults, then the caller's values translated from OKM snake_case names (the matching export tool's field names) to KiCad's keys; enums are translated by the same table. An unknown caller key fails before writing. Removing a job also removes its id from every destination's `only` list (reported as a warning). Write with two-space indentation and a trailing newline, as KiCad does, via the atomic writer (A-X-02).
**Ownership.** Before writing, the open-file rule (E11) is checked: KiCad's lock for the project, or an IPC document list naming the project, refuses with `not_permitted`.
**Expected results.** `get` after any sequence of edits returns exactly the jobs and destinations requested; `kicad-cli jobset run` accepts every file OKM writes (oracle in SC-INV-EXP-010).

## A-INV-EXP-05 Jobset run and per-job status

1. Resolve the project and jobset; parse the jobset (A-INV-EXP-04).
2. Pre-flight: every `execute_command` job's command (first argv token, resolved to an absolute path with the same rules as E12) must be on the `jobset_commands` allowlist, else `not_permitted` naming the job. Every destination `output_path` is expanded (project text variables, `${PROJECTNAME}`, `${VARIANT}`, and on 10 `${JOBSET_OUTPUT_WORK_PATH}` treated as a temp dir under the destination) and checked against the allowed roots and the design-file rule.
3. Run `kicad-cli jobset run` with `--file`/project arguments as the probe reports them, `--output <id>` when one destination is requested, `--stop-on-error` when set, and `--define-var` entries. Overall timeout as given.
4. Status per job: on KiCad 10, parse the run log KiCad writes (location from the probe's knowledge of the 10 layout; JSON or text lines with job id and success flag). On 9, derive status from kicad-cli's stdout lines that name each job and from whether each job's declared outputs now exist and are newer than the run start; mark `status_source: inferred`.
5. `files` per destination: files under the destination path (or inside the archive) modified after the run start.
6. Outcome: all jobs ok → success. Some failed → `external_tool_failed` with `outcome.status: partial` and the failed jobs, unless kicad-cli exited 0 and the failures were in jobs marked "ignore errors" (then success with warnings).

## A-INV-EXP-06 Allowlisted generator execution

1. Look up `generator` in the server configuration's `netlist_generators` list (loaded at startup; changes need a restart). Not found → `not_permitted`.
2. Produce the intermediate XML into a staging directory with `kicad-cli sch export netlist --format kicadxml` (plus `--variant` when given).
3. Expand placeholders in the configured argument template only: `%I` → staged XML path, `%O` → staged output base (staging dir + output stem), `%B` → output stem, `%P` → project directory. Caller input never reaches the argument vector except through `output`'s stem, which is validated as a plain file name (no path separators, no leading `-`).
4. Execute: `xslt` in-process with lxml with network access and external entity resolution disabled (`no_network`, `resolve_entities: false`) and the stylesheet's `document()` restricted to the project directory; `python` as `sys.executable -I <path> <args>`; `command` as the configured absolute executable. Environment scrubbed to `PATH`, `HOME`, `LANG`, `TMPDIR` and KiCad's own variables; working directory = project directory; stdin closed; timeout kills the process tree.
5. Outputs: files in staging whose name starts with `%B`; at least one non-empty file required, else `external_tool_failed` (`reason: no_output`). Publish per E2.

## A-INV-EXP-07 Library SVG/PNG export

1. Resolve the library (path or nickname through the tables, A-LIB-02) and list its items; check requested names (suggestions per A-LIB-04 on miss).
2. For a `.kicad_symdir` library with a kicad-cli that cannot read it (probe), assemble a temporary single-file `.kicad_sym` in staging containing the requested symbols and their `extends` parents.
3. Run `kicad-cli sym export svg` / `fp export svg` once per item into staging with the mapped options (E3, E4).
4. For `format: png`, rasterise each SVG with OKM's SVG→PNG renderer at `png_width_px`, white background unless the theme background is transparent.
5. Verify every expected file is non-empty, then publish (E2). Items kicad-cli refuses are reported in `skipped` and do not fail the call unless every item failed.

# Part 10.9. Gerber and drill data (inventory-derived)

Public sources: Ucamco, "The Gerber Layer Format Specification" (current revision, including the X2 attribute chapters and the deprecated-commands appendix); Ucamco, "Gerber Job Format" specification; the Excellon drill format as described in IPC-NC-349 ("Computer Numerical Control Formatting for Drillers and Routers") and in the Excellon CNC programming manuals; KiCad's documentation of its drill output options (decimal format, separate PTH/NPTH files, X2-style file-function comments). Geometry uses pyclipper (MIT) for polygon boolean operations and offsets. No MCP server is a source.

## A-GBR-01 Input discovery and file typing

1. **Set resolution.** Exactly one of `files`, `directory` (non-recursive), `job_file`, `archive`.
   - `archive`: only `.zip`. Each entry is checked before extraction: no absolute paths, no `..` components, no symlinks or device entries, per-file size ≤ 256 MiB and total ≤ 1 GiB uncompressed, at most 1000 entries. Violations → `invalid_argument` (`reason: archive_unsafe`). Extraction goes to a private temp dir, removed on return.
   - `job_file`: parse the JSON job file (A-GBR-01 step 3) and use its `FilesAttributes[].Path` list, resolved relative to the job file.
2. **Typing by content**, not extension (first 64 KiB): a file containing `%FS` and `%MO` or `G04`/`%TF` → Gerber; `%TF` present → `gerber_x2`, else `gerber_x1`. A file starting with `M48` or containing `METRIC`/`INCH` header lines and `T<n>C<d>` tool definitions → `excellon`. Valid JSON with a `Header` object containing `GenerationSoftware` or `FilesAttributes` → `gerber_job`. Otherwise `unknown` (listed, not parsed).
3. **Job file.** Read `Header` (generation software, creation date), `GeneralSpecs` (`Size {X, Y}`, `LayerNumber`, `BoardThickness`, finish), `DesignRules`, `FilesAttributes[{Path, FileFunction, FilePolarity}]` and `MaterialStackup`. Report a summary; use its file functions as the layer function source for listed files (`source: job_file`).
4. **Layer identification** (in priority order): X2 `.FileFunction` attribute in the file (`source: x2`); job file entry; KiCad file-name conventions (`-F_Cu.gbr`, `.gtl`, `.gbl`, `.gts`, `.gto`, `.gtp`, `.gko`/`.gm1`, `-In1_Cu`, `-PTH.drl`, `-NPTH.drl`) and common Protel extensions (`source: filename`); finally content heuristics (a single closed draw loop with a thin aperture → profile) (`source: content`). The KiCad layer guess maps functions: `Copper,L1,Top` → F.Cu, `Copper,Ln,Bot` → B.Cu, `Copper,Lk,Inr` → In(k−1).Cu, `Soldermask,Top` → F.Mask, `Legend,Top` → F.SilkS, `Paste,Top` → F.Paste, `Profile` → Edge.Cuts, and the bottom equivalents.

## A-GBR-02 RS-274X parsing

**Lexing.** The file is a stream of word commands terminated by `*` and extended commands enclosed in `%…%` (possibly several `*`-terminated blocks inside one pair). Whitespace and line breaks between commands are ignored; line numbers are kept per command for `source`/`query_point` results.

**Graphics state** (per the specification's state model): coordinate format (`%FSLAX<i><d>Y<i><d>*%`; leading-zero omission `L`, trailing `T` accepted for X1 legacy files, absolute `A`; incremental `I` accepted with a warning), unit mode (`%MOMM*%`/`%MOIN*%`), current point, current aperture, interpolation mode (`G01` linear, `G02` clockwise, `G03` counter-clockwise circular), quadrant mode (`G75` multi-quadrant; legacy `G74` single-quadrant with a warning), region mode (`G36`/`G37`), polarity (`%LPD*%`/`%LPC*%`), and aperture transformations (`%LM N|X|Y|XY*%`, `%LR<deg>*%`, `%LS<scale>*%`). Coordinates are parsed as fixed-point integers per the format, then converted to mm.

**Apertures.** `%ADD<n><template>,<params>*%` with standard templates `C` (diameter, optional hole), `R` (x, y, optional hole), `O` (obround), `P` (outer diameter, vertices, rotation, optional hole), or a macro name. Aperture macros `%AM<name>*…%` are stored as primitive lists with variable definitions; on instantiation, arithmetic expressions (`+ - x /`, parentheses, `$n` variables, assignments) are evaluated left to right per the specification. Primitives supported: 0 comment, 1 circle, 4 outline, 5 polygon, 7 thermal, 20 vector line, 21 centre line, each with exposure on/off and rotation about the macro origin; deprecated 2/22/6 are accepted with warnings. Block apertures `%ABD<n>*% … %AB*%` capture a sub-stream as an aperture. Step-and-repeat `%SRX<nx>Y<ny>I<dx>J<dy>*% … %SR*%` replicates the enclosed objects.

**Operations.** `D01` interpolate (draw/arc with the current aperture; inside a region, add a contour segment), `D02` move (closes the current contour inside a region), `D03` flash. `D<n>` (n ≥ 10) selects an aperture. `M02` ends the file. Deprecated commands (`G54` aperture select prefix, `G70`/`G71` units, `G90`/`G91`, `%IP`, `%IR`, `%MI`, `%SF`, `%OF`, `%AS`, `%IN`, `%LN`) are honoured where the specification defines their effect and produce a warning.

**X2 attributes.** `%TF.<name>,<values>*%` file attributes (`.FileFunction`, `.FilePolarity`, `.GenerationSoftware`, `.CreationDate`, `.SameCoordinates`, `.ProjectId`); `%TA.<name>*%` aperture attributes (`.AperFunction` such as `SMDPad`, `ViaPad`, `Conductor`, `ComponentPad`, `Profile`, `FiducialPad`); `%TO.<name>*%` object attributes (`.N` net, `.P` refdes and pin, `.C` component; KiCad also writes component characteristics such as `.CFtp`, `.CVal`, `.CRot`, `.CMnt`); `%TD*%` deletes. Each graphical object records the attribute dictionary in force when it was created. Unknown attributes are kept and reported.

**Objects.** The parser emits typed objects: flash (aperture instance at a point with transform and polarity), draw (segment swept by a circular or rectangular aperture), arc (centre, radius, start/end angle, direction), region (one or more contours of segments and arcs, with polarity). Errors that make the remainder unreadable (unknown aperture, malformed format) stop parsing that file with a `parse_errors` entry; recoverable issues are warnings.

## A-GBR-03 Excellon drill parsing

1. **Header** (`M48` … `%` or `M95`): units `METRIC` or `INCH` with optional `LZ`/`TZ` (zeros kept) and number format (`000.000`); `FMAT,2`; tool definitions `T<n>C<diameter>` (also `F`/`S` feeds ignored). KiCad writes comment lines `; #@! TF.FileFunction,Plated,<from>,<to>,PTH` / `NonPlated` and `; #@! TA.AperFunction,…`; these set plated status and hole function. `;TYPE=PLATED`/`;TYPE=NON_PLATED` comments are also recognised.
2. **Body:** `T<n>` selects a tool; coordinate lines `X…Y…` (modal: a missing axis keeps the previous value) produce hits. Coordinates with a decimal point are read directly; without one, zero suppression and the digit format decide the value (leading-zero suppression: digits are right-aligned to the decimal format; trailing-zero suppression: left-aligned). Defaults when the header gives no format: inch 2.4, metric 3.3, as the Excellon convention states.
3. **Slots:** `X…Y…G85X…Y…` is a slot from the first to the second point; routed slots `G00X…Y…` (move), `M15` (tool down), `G01X…Y…` (linear), `M16`/`M17` (tool up) produce a slot per contiguous down-stroke (arcs `G02`/`G03` in routing mode are converted to arc slots).
4. `M30` ends. Results: per tool diameter (mm), hit count, slot count, plated (true/false/null); totals; min/max diameters. Hits are points with diameter; slots are capsules (segment + diameter).

## A-GBR-04 Geometry: polygonisation, extents, area, point queries

- **Polygonisation.** Each object becomes a polygon set in mm: circle flash → polygon with segment count chosen so the chord error ≤ 0.001 mm (minimum 16); rectangle/obround/polygon flashes → exact or arc-approximated outlines; macro flashes → union of exposure-on primitives minus exposure-off primitives, then transformed; draws with a circular aperture → capsule (Minkowski sum of segment and circle; arcs as swept annular sectors); draws with a rectangular aperture (deprecated) → convex hull of the rectangle at both ends; regions → contours with arcs flattened to the same chord error, even-odd within one region as the specification's region rules define. Aperture holes are subtracted from the flash. Step-and-repeat and block apertures are expanded.
- **Polarity.** Objects are combined in file order: dark objects are unioned into the image, clear objects are subtracted (pyclipper, integer coordinates at 1 nm scale).
- **Extents.** `bbox` = bounding box of the dark image (not of coordinates), so clear objects that only remove material do not extend it. For Excellon, bbox of hits including radii.
- **Area.** Sum of the final polygon set's areas (outer minus holes), mm². Computed only on request.
- **Point query.** Objects are indexed in a uniform grid; candidates within `radius` of the point are tested against their polygon (point-in-polygon or distance-to-edge ≤ radius). Result carries the object's attributes and source line.
- **Distance.** Centre distance between two points or object anchors (flash position, segment midpoint, region centroid); edge distance = minimum distance between the two objects' polygons (0 if they overlap).

## A-GBR-05 Gerber set comparison

1. **Pairing.** `auto`: pair files with equal layer function (A-GBR-01 step 4, including side and copper index); remaining files by normalised name (lower-case, extension and board-name prefix removed, `_`/`-`/`.` unified); leftovers are `only_in_a` / `only_in_b`. Excellon files pair by plated status and layer span.
2. **Alignment.** `origin`: none beyond units. `bbox`: translate B by the difference of the minimum corners of the profile layer's bbox (or of the union of all layers when no profile exists). The offset is reported.
3. **Layer comparison.** Polygonise both images (A-GBR-04). XOR = (A − B) ∪ (B − A). With tolerance t > 0, erode the XOR by t/2 and dilate by t/2 (morphological opening) so slivers narrower than t vanish. `identical` when the remaining XOR is empty. Report XOR area, its bbox and the number of connected XOR regions. When `ignore_attributes` is false, compare per-object attribute multisets (net, component, pin) and report additions/removals.
4. **Drill comparison.** Per diameter class (rounded to 0.001 mm), match hits A↔B by nearest neighbour within the tolerance (k-d tree or grid). Unmatched A hits are `removed`, unmatched B hits `added`; an unmatched pair with equal diameter within 1 mm of each other and no closer candidate is reported as `moved`; matched positions whose diameters differ are `diameter_changed`. Slots compare by endpoints.
5. **Diff images.** Rasterise A, B and the XOR at `dpi` (A-GBR-06) using distinct colours.

## A-GBR-06 Rendering

1. Default layer order (bottom to top): profile, bottom paste, bottom silkscreen, bottom mask, bottom copper, inner copper (descending), top copper, top mask, top silkscreen, top paste, drill, other; the caller's `layers` order overrides. Default colours follow a fixed palette per function (documented in the tool's reference table), overridable per layer.
2. Build an SVG document in mm with a viewBox of the (cropped) set bbox, Y flipped so the image is in the usual board orientation (Gerber is Y-up). Each layer is a group with its colour and opacity; dark objects are filled paths (or stroked outlines in sketch mode for the selected object kinds); clear objects are rendered with an SVG mask so they reveal what is below within the same layer (or a ghost colour when `negative_objects: ghost`). Mirror applies a horizontal flip transform to the whole drawing.
3. `dim_inactive`: other layers' opacity multiplied by `factor`. `highlight`: objects whose attributes match are drawn in the highlight colour at full opacity, all others with opacity 0.25.
4. Output: SVG as is; PNG through OKM's SVG→PNG renderer at `dpi` (pixel size = bbox_mm × dpi / 25.4); PDF by translating the same path list into PDF path operators (one page sized to the bbox plus a 5 mm margin) with a small pure-Python PDF writer (no external dependency). Images over 100 megapixels are refused.

## A-GBR-07 Conversion to a KiCad board

1. Resolve the layer map: caller's `layer_map`, else the KiCad layer guess (A-GBR-01); unmapped files skipped. Copper layer count from the job file, else from the mapped copper files (must be even; rounded up).
2. Board setup: new board document in the target version with that copper count; outline from the profile layer: the profile's draws/arcs become Edge.Cuts lines/arcs (zero-width apertures written with KiCad's default edge width 0.05 mm); if there is no profile layer, the bbox of all copper becomes a rectangle and a warning is added.
3. Drill hits indexed by position (A-GBR-03).
4. Copper layers: round flashes coinciding (within 0.005 mm) with a drill hit on every mapped outer copper layer become one through via (diameter = largest flash, drill = hit diameter) when `flashes_as: vias`; other flashes become `pads` (a generated single-pad footprint `GBR_<n>` per distinct aperture, placed at the flash; footprint library id `gerber_import:<aperture>`) or graphic polygons. Draws with circular apertures become tracks (width = aperture diameter; arcs as arc tracks) when `draws_as: tracks`, otherwise graphic lines/arcs. Regions become filled graphic polygons, or zones with the region as both outline and fill when `regions_as: zones`. Clear-polarity objects cannot be represented as copper removal on a board: they are subtracted from same-layer polygons where possible (regions), otherwise counted in `approximations`.
5. Nets: with `use_net_attributes`, objects carrying `.N` get that net; nets are declared as the target version requires (9: net table; 10: names on items). Without attributes, no nets.
6. Non-copper layers: everything becomes graphics on the mapped layer (polygons for flashes and regions, lines/arcs for draws).
7. Remaining drill hits: `drill_unmatched: npth` → NPTH mounting-hole style single-pad footprints; `via` → vias; `skip` → listed.
8. Write the board with fresh UUIDs via the atomic writer; validate by loading with kicad-cli when available.

# Part 10.10. Engineering calculators (inventory-derived)

Algorithms for `01-tools/calculators.md`. All are pure Python and deterministic. Every formula is taken from the public standard or textbook named in its section; none is taken from KiCad's calculator source or from any MCP server. Notation: lengths in the formulas are in the unit stated beside them; tools convert from their mm/µm inputs first. ln is the natural logarithm, log10 the base-10 logarithm. Constants: c = 299 792 458 m/s; μ0 = 4π × 10⁻⁷ H/m; η0 = 376.730 313 668 Ω (free-space wave impedance); 1 mil = 0.0254 mm; 1 circular mil (cmil) = area of a 1 mil diameter circle = π/4 mil² = 5.067 × 10⁻⁴ mm².

K(k) denotes the complete elliptic integral of the first kind with modulus k, and k' = √(1 − k²). It is computed by the arithmetic–geometric mean: K(k) = π / (2·AGM(1, k')), iterated to machine precision (about 6 iterations for double precision). Ratios K(k)/K(k') are formed directly.

## A-CALC-01 Track current and width (IPC-2221B)

**Source.** IPC-2221B, *Generic Standard on Printed Board Design*, §6.2 conductor current-carrying capacity; the equation fitted to its conductor-sizing chart: I = k · ΔT^0.44 · A^0.725, with I in A, ΔT temperature rise in K, A cross-section in mil², k = 0.048 for external conductors and k = 0.024 for internal conductors. Copper resistivity and temperature coefficient per IEC 60028 (ρ20 = 1.7241 × 10⁻⁸ Ω·m, α = 0.00393 K⁻¹).

**Steps.**
1. Thickness t (µm) from `copper_thickness_um` or `copper_oz` × 34.8; t_mil = t / 25.4.
2. `width_for_current`: A = (I / (k · ΔT^0.44))^(1/0.725) mil²; width_mil = A / t_mil; width_mm = width_mil × 0.0254.
3. `current_for_width`: A = (width_mm / 0.0254) × t_mil; I = k · ΔT^0.44 · A^0.725.
4. Conductor temperature T = ambient + ΔT.
5. With a length L (mm): R = ρ20 · (L × 10⁻³) / ((w × 10⁻³) · (t × 10⁻⁶)) · (1 + α (T − 20)) Ω; voltage drop V = I·R; loss P = I²·R.

**Validity.** The chart underlying the fit spans I ≤ 35 A, 10 K ≤ ΔT ≤ 100 K, A ≤ 700 mil². Outside: warning `outside_validity_range`. Thicknesses are not range-limited but the chart was drawn for 0.5–3 oz copper; outside 17–105 µm a warning is added.

**Expected.** 1 A, 10 K rise, 35 µm, external → A = 16.30 mil², width = 0.300 mm; internal → 42.39 mil², 0.781 mm.

## A-CALC-02 Via properties

**Sources.** Barrel resistance and thermal resistance: elementary conductor formulas (R = ρL/A, θ = L/(kA)) with IEC 60028 copper constants. Current estimate: IPC-2221B equation (A-CALC-01) applied to the barrel cross-section. Capacitance, inductance and rise-time degradation: H. Johnson and M. Graham, *High-Speed Digital Design: A Handbook of Black Magic* (Prentice Hall, 1993), §7.

**Definitions.** D = finished hole diameter, tp = plating thickness, L = via length (mm); D1 = pad diameter, D2 = antipad (clearance) diameter; εr board permittivity.

**Steps.**
1. Barrel cross-section A = π · tp · (D + tp) (annulus between diameters D and D + 2tp), mm².
2. Resistance R = ρ20 · L / A (SI units) × (1 + α (T − 20)) with T = ambient + ΔT. Drop V = I·R, power P = I²·R.
3. Thermal resistance θ = L / (k_Cu · A), K/W, with k_Cu = 401 W/(m·K).
4. Current estimate: A_mil² = A / 0.0254²; I_max = 0.048 · ΔT^0.44 · A_mil²^0.725 (external-conductor constant; recorded as `ampacity_model`).
5. Capacitance (Johnson & Graham): C = 1.41 · εr · T_in · D1_in / (D2_in − D1_in) pF, where T_in = L in inches and D1_in, D2_in in inches.
6. Inductance (Johnson & Graham): Lv = 5.08 · h · (ln(4h/d) + 1) nH, with h = L in inches and d = D in inches.
7. Impedance Zv = √(Lv/C). Rise-time degradation (10–90 %) when the via loads a line of impedance Z0 (`source_impedance`): T10-90 = 2.2 · C · Z0 / 2 (C in F → s; reported in ps).

**Validity.** The capacitance formula assumes D2 > D1 and a via through planes; the inductance formula assumes h ≫ d (warning when h < 2d). These are first-order estimates; `assumptions.accuracy: "first_order"`.

**Expected.** D = 0.3, tp = 25 µm, L = 1.6, D1 = 0.6, D2 = 1.0, εr = 4.5: A = 0.025525 mm², R = 1.081 mΩ (20 °C), θ = 156.3 K/W, C = 0.5995 pF, Lv = 1.299 nH, Zv = 46.55 Ω, T10-90 (50 Ω) = 32.97 ps, I_max (10 K) = 1.90 A.

## A-CALC-03 Transmission lines

All models are quasi-static (no dispersion). Synthesis uses bisection (calculators.md K4) on width in [0.001·h, 100·h] (Z0 decreases monotonically with width) or on gap in [0.001·h, 100·h] (Zdiff increases with gap).

### Microstrip (Hammerstad & Jensen)
**Source.** E. Hammerstad and Ø. Jensen, "Accurate Models for Microstrip Computer-Aided Design", IEEE MTT-S International Microwave Symposium Digest, 1980.
- u = w/h. Air impedance: Z01(u) = (η0/2π) · ln(f(u)/u + √(1 + 4/u²)), f(u) = 6 + (2π − 6)·exp(−(30.666/u)^0.7528).
- Effective permittivity: εe(u, εr) = (εr+1)/2 + (εr−1)/2 · (1 + 10/u)^(−a(u)·b(εr)), with a(u) = 1 + (1/49)·ln((u⁴ + (u/52)²)/(u⁴ + 0.432)) + (1/18.7)·ln(1 + (u/18.1)³) and b(εr) = 0.564·((εr − 0.9)/(εr + 3))^0.053.
- Thickness (tn = t/h > 0): Δu1 = (tn/π)·ln(1 + 4e / (tn · coth²(√(6.517u)))); Δur = ½·(1 + sech(√(εr − 1)))·Δu1; u1 = u + Δu1, ur = u + Δur.
- Z0 = Z01(ur) / √εe(ur, εr); εeff = εe(ur, εr) · (Z01(u1)/Z01(ur))².
- Validity: 0.01 ≤ u ≤ 100, 1 ≤ εr ≤ 128 (published accuracy better than 0.2 % for Z01 and εe in that range).

### Coupled microstrip (Kirschning & Jansen)
**Source.** M. Kirschning and R. H. Jansen, "Accurate Wide-Range Design Equations for the Frequency-Dependent Characteristic of Parallel Coupled Microstrip Lines", IEEE Trans. MTT-32, 1984 (static part; corrections 1985).
- u = w/h, g = s/h; Z0, εeff of the single line from Hammerstad & Jensen with t = 0.
- Even mode: v = u·(20 + g²)/(10 + g²) + g·e^(−g); εeff,e = (εr+1)/2 + (εr−1)/2 · (1 + 10/v)^(−ae(v)·be(εr)) with ae = a(v) and be = b(εr) as above.
- Odd mode: ao = 0.7287·(εeff − (εr+1)/2)·(1 − e^(−0.179u)); bo = 0.747εr/(0.15 + εr); co = bo − (bo − 0.207)·e^(−0.414u); do = 0.593 + 0.694·e^(−0.562u); εeff,o = ((εr+1)/2 + ao − εeff)·e^(−co·g^do) + εeff.
- Impedance terms: Q1 = 0.8695·u^0.194; Q2 = 1 + 0.7519g + 0.189g^2.31; Q3 = 0.1975 + (16.6 + (8.4/g)⁶)^(−0.387) + ln(g¹⁰/(1 + (g/3.4)¹⁰))/241; Q4 = (2Q1/Q2) / (e^(−g)·u^Q3 + (2 − e^(−g))·u^(−Q3)); Q5 = 1.794 + 1.14·ln(1 + 0.638/(g + 0.517g^2.43)); Q6 = 0.2305 + ln(g¹⁰/(1 + (g/5.8)¹⁰))/281.3 + ln(1 + 0.598g^1.154)/5.1; Q7 = (10 + 190g²)/(1 + 82.3g³); Q8 = exp(−6.5 − 0.95·ln g − (g/0.15)⁵); Q9 = ln(Q7)·(Q8 + 1/16.5); Q10 = (Q2·Q4 − Q5·exp(ln(u)·Q6·u^(−Q9)))/Q2.
- Z0e = Z0·√(εeff/εeff,e) / (1 − (Z0/η0)·√εeff·Q4); Z0o = Z0·√(εeff/εeff,o) / (1 − (Z0/η0)·√εeff·Q10). Zdiff = 2·Z0o; Zcommon = Z0e/2.
- Finite thickness: OKM applies the single-line thickness correction to w (u → ur) and adds warning `thickness_first_order`.
- Validity: 0.1 ≤ u ≤ 10, 0.1 ≤ g ≤ 10, 1 ≤ εr ≤ 18. Consistency check (test): as g → ∞, Z0e and Z0o tend to the single-line Z0.

### Stripline (Cohn; Wheeler)
**Sources.** S. B. Cohn, "Characteristic Impedance of the Shielded-Strip Transmission Line", IRE Trans. MTT-2, 1954 (zero thickness, exact); H. A. Wheeler, "Transmission-Line Properties of a Strip Line Between Parallel Planes", IEEE Trans. MTT-26, 1978 (finite thickness).
- Strip centred between planes spaced b; εeff = εr.
- t = 0: k = sech(πw/(2b)); Z0 = (η0/(4√εr)) · K(k)/K(k').
- t > 0 (Wheeler): x = t/b; m = 2 / (1 + (2/3)·x/(1 − x)); Δw/(b − t) = (x/(π(1 − x)))·[1 − ½·ln((x/(2 − x))² + (0.0796x/(w/b + 1.1x))^m)]; W' = w/(b − t) + Δw/(b − t); Z0 = (η0/(4π√εr)) · ln{1 + (4/(πW'))·[(8/(πW')) + √((8/(πW'))² + 6.27)]}.
- Consistency: Wheeler with t → 0 agrees with Cohn within 0.1 % (test).
- Validity: t < b; w/(b − t) ≥ 0.05 (warning below).

### Edge-coupled stripline (Cohn)
**Source.** S. B. Cohn, "Shielded Coupled-Strip Transmission Line", IRE Trans. MTT-3, 1955.
- ke = tanh(πw/(2b))·tanh(π(w + s)/(2b)); ko = tanh(πw/(2b))·coth(π(w + s)/(2b)).
- Z0e = (η0/(4√εr))·K(ke')/K(ke); Z0o = (η0/(4√εr))·K(ko')/K(ko); Zdiff = 2·Z0o. Zero thickness; warning `thickness_ignored` when t > 0.

### Coplanar waveguide and grounded CPW (Wen; Ghione & Naldi)
**Sources.** C. P. Wen, "Coplanar Waveguide: A Surface Strip Transmission Line Suitable for Nonreciprocal Gyromagnetic Device Applications", IEEE Trans. MTT-17, 1969; G. Ghione and C. U. Naldi, "Coplanar Waveguides for MMIC Applications: Effect of Upper Shielding, Conductor Backing, Finite-Extent Ground Planes, and Line-to-Line Coupling", IEEE Trans. MTT-35, 1987. Conformal-mapping forms as collected in R. N. Simons, *Coplanar Waveguide Circuits, Components, and Systems* (Wiley, 2001).
- Centre strip w, slots s, substrate height h, infinitely wide grounds, zero thickness.
- CPW: k0 = w/(w + 2s); k1 = sinh(πw/(4h))/sinh(π(w + 2s)/(4h)); εeff = 1 + ((εr − 1)/2)·[K(k1)/K(k1')]·[K(k0')/K(k0)]; Z0 = (30π/√εeff)·K(k0')/K(k0).
- Grounded CPW: k = w/(w + 2s); k3 = tanh(πw/(4h))/tanh(π(w + 2s)/(4h)); q = [K(k3)/K(k3')] / [K(k)/K(k')]; εeff = (1 + εr·q)/(1 + q); Z0 = (60π/√εeff) / (K(k)/K(k') + K(k3)/K(k3')).

### Coax (Pozar)
**Source.** D. M. Pozar, *Microwave Engineering*, 4th ed. (Wiley, 2012), §2.2 and §3.5.
- Z0 = (η0/(2π√εr))·ln(D/d); εeff = εr. Conductor loss αc = Rs·(1/a + 1/b) / (2·η·ln(b/a)) Np/m with a = d/2, b = D/2, η = η0/√εr; dielectric loss αd = (k·tan δ)/2 with k = 2πf√εr/c.

### Twisted pair (Lefferson)
**Source.** P. Lefferson, "Twisted Magnet Wire Transmission Line", IEEE Trans. Parts, Hybrids, and Packaging, PHP-7, 1971.
- Z0 = (η0/(π√εeff))·acosh(D/d), D centre spacing, d conductor diameter; εeff = 1 + q·(εr − 1), q = 0.25 + 0.0004·θ² with θ the twist angle in degrees (θ = 0 → q = 0.25).

### Rectangular waveguide, TE10 (Pozar)
- fc = c/(2a√(εr μr)); propagating when f > fc; Z_TE10 = η/√(1 − (fc/f)²) with η = η0·√(μr/εr); guide wavelength λg = λ/√(1 − (fc/f)²).

### Losses and delay (planar lines)
**Source.** Pozar §3.8 (microstrip loss approximations); E. Hammerstad and F. Bekkadal, *Microstrip Handbook* (ELAB, 1975) for the roughness factor.
- Skin depth δ = √(1/(π f μ0 σ)); Rs = √(π f μ0/σ).
- Conductor loss αc ≈ Rs/(Z0·w) Np/m, multiplied by the roughness factor Kr = 1 + (2/π)·atan(1.4·(Δ/δ)²) (Δ RMS roughness).
- Dielectric loss αd = k0·εr·(εeff − 1)·tan δ / (2√εeff·(εr − 1)) Np/m with k0 = 2πf/c (for εr = 1, αd = 0).
- dB/m = 8.686 × Np/m. Delay = √εeff / c (ps/mm = √εeff / 0.299 792 458). Electrical length = 360°·L·√εeff·f/c.
- For coupled lines the losses are reported per mode using the mode's εeff and impedance.

**Expected.**
- Microstrip w = 0.35, h = 0.2, t = 35 µm, εr = 4.3: Z0 = 50.71 Ω, εeff = 3.116, delay 5.889 ps/mm; t = 0: 53.27 Ω, εeff 3.239.
- Microstrip synthesis 50 Ω, h = 1.6, t = 35 µm, εr = 4.5: w = 2.966 mm.
- Stripline w = 0.2, b = 0.5, εr = 4.3: t = 0 (Cohn) 54.42 Ω; t = 35 µm (Wheeler) 46.77 Ω.
- Coupled microstrip w = s = 0.15, h = 0.1, εr = 4.3, t = 0: Z0e = 63.14 Ω, Z0o = 52.96 Ω, Zdiff = 105.9 Ω.
- Edge-coupled stripline w = 0.15, s = 0.2, b = 0.5, εr = 4.3: Z0e = 69.37 Ω, Z0o = 54.93 Ω, Zdiff = 109.9 Ω.
- CPW w = 1.0, s = 0.2, h = 1.6, εr = 4.5: Z0 = 56.91 Ω, εeff = 2.692; grounded: 53.87 Ω, εeff = 2.808.
- Coax d = 0.9, D = 2.95, εr = 2.25: 47.45 Ω. WR-90 (a = 22.86 mm): fc = 6.557 GHz; Z_TE10 at 10 GHz = 499.0 Ω.

## A-CALC-04 E-series values, combinations, dividers, colour code

**Sources.** IEC 60063:2015, *Preferred number series for resistors and capacitors* (E-series tables; note that E3–E24 values are the published rounded values, not computed 10^(i/n)); IEC 60062:2016, *Marking codes for resistors and capacitors* (colour bands).

**Series values.** Built-in tables of the published base values for E1, E3, E6, E12, E24, E48, E96 and E192 (E3–E24 from the E24 table subset as listed by IEC 60063; E48–E192 three-digit values). Candidate set = base × 10^d for d in `decades`, minus `exclude` (compared with a relative tolerance of 1e-9).

**Nearest.** Value with the smallest |v − target|/target; ties go to the lower value. `lower`/`upper` are the bracketing values.

**Combinations.** Enumerate multisets of 1..`max_parts` candidates:
- 1 part: v.
- 2 parts: series a + b; parallel ab/(a + b).
- 3 parts (`mixed`): a + b∥c, a∥(b + c); plus all-series and all-parallel.
- 4 parts (`mixed`): (a + b)∥(c + d), (a∥b) + (c∥d), a + b + c∥d, a + (b + c)∥d …, every two-level series/parallel tree over four leaves.
Prune with branch-and-bound on the best relative error so far (enumeration over 4 parts of E96 across 7 decades must finish in under 2 s on a 2020-era laptop; otherwise the search space is cut to the 3 decades around the target and a warning `search_narrowed` is added). Rank by |error|, then part count, then topology order series < parallel < mixed, then lexicographic part values.

**Divider.** For every pair (R1 top, R2 bottom) of candidates with `total_min` ≤ R1 + R2 ≤ `total_max`: ratio = R2/(R1 + R2), vout = vin·ratio, error = (vout − target)/target. Rank by |error|, then lower total R1 + R2, then lower R1.

**Colour code (IEC 60062).** Digit colours: black 0, brown 1, red 2, orange 3, yellow 4, green 5, blue 6, violet 7, grey 8, white 9. Multiplier: black 10⁰ … white 10⁹, gold 10⁻¹, silver 10⁻². Tolerance: brown ±1 %, red ±2 %, green ±0.5 %, blue ±0.25 %, violet ±0.1 %, grey ±0.05 %, gold ±5 %, silver ±10 %, none ±20 %. Temperature coefficient (6th band): black 250, brown 100, red 50, orange 15, yellow 25, green 20, blue 10, violet 5, grey 1 ppm/K. 4 bands = 2 digits + multiplier + tolerance; 5 bands = 3 digits + multiplier + tolerance; 6 bands = 5-band + temperature coefficient. Encoding fails with `not_representable` if the target has more significant digits than the band count allows.

**Expected.** E24 nearest 5000 Ω → 5100 Ω (lower 4700 Ω, upper 5100 Ω). 1234 Ω, E24, 2 parts → best 1.3 kΩ ∥ 24 kΩ = 1233.2 Ω (−0.065 %). Divider 5 V → 3.3 V, E24, total 10–20 kΩ → R1 4.7 kΩ, R2 9.1 kΩ, vout 3.2971 V (−0.290 %). 4.7 kΩ ±5 % 4-band → yellow, violet, red, gold.

## A-CALC-05 Regulator feedback divider

**Source.** The adjustable-regulator output equation as given in textbook treatments of linear and switching regulators (e.g. P. Horowitz and W. Hill, *The Art of Electronics*, 3rd ed., Cambridge University Press, 2015, §9.3 and §9.6); the Iadj term models the current out of the adjust pin of three-terminal adjustable regulators.

**Model.** R1 carries Vref (between OUT and ADJ for a three-terminal regulator; between FB and ground for a feedback-pin regulator); R2 is the other resistor.
- `standard`: Vout = Vref·(1 + R2/R1).
- `three_terminal`: Vout = Vref·(1 + R2/R1) + Iadj·R2.

**Solve.**
- `vout`: direct.
- `r2`: R2 = (Vout − Vref) / (Vref/R1 + Iadj).
- `r1`: R1 = Vref·R2 / (Vout − Vref − Iadj·R2); fails `target_unreachable` when the denominator ≤ 0.
- With `series`, the solved resistor is snapped to the nearest series value (A-CALC-04) and Vout recomputed; `error_percent` is relative to the requested Vout.

**Worst case.** Evaluate Vout at all corners of Vref ± tol_ref, R1 ± tol_R, R2 ± tol_R, Iadj ∈ [0, iadj_max] (three_terminal) and report min and max. (Vout is monotonic in each variable, so the 8 or 16 corners give the exact extremes.)

**Expected.** three_terminal, Vref 1.25 V, Iadj 50 µA, R1 240 Ω, R2 720 Ω → Vout = 5.036 V. Solve R2 for 3.3 V with R1 240 Ω → 389.86 Ω; snapped to E24 390 Ω → 3.3008 V. Standard, R1 240, R2 390, Vref 1.25 ±1 %, resistors ±1 % → typ 3.28125 V, min 3.2086 V, max 3.3555 V.

## A-CALC-06 Resistive attenuators and splitter

**Sources.** Pozar, *Microwave Engineering* (matched attenuator design); *Reference Data for Engineers: Radio, Electronics, Computer and Communications*, 9th ed. (Newnes, 2002), chapter on attenuators (unequal-impedance Pi and Tee and minimum loss).

**Definitions.** A = attenuation in dB; K = 10^(A/10) (power ratio); k = 10^(A/20) = √K (voltage ratio); Zin, Zout.

**Matched (Zin = Zout = Z).**
- Pi: R_shunt (R1 = R2) = Z·(k + 1)/(k − 1); R_series (R3) = Z·(k² − 1)/(2k).
- Tee: R_series (R1 = R2) = Z·(k − 1)/(k + 1); R_shunt (R3) = 2Zk/(k² − 1).
- Bridged Tee: two arms R1 = R2 = Z; bridge R3 = Z·(k − 1); shunt R4 = Z/(k − 1).
- Resistive splitter: three resistors of Z/3; attenuation from input to each output = 20·log10(2) = 6.02 dB.

**Unequal (Pi and Tee), with Zin ≥ Zout or the reverse.** Minimum loss Lmin = 20·log10(√r + √(r − 1)) dB with r = max(Zin, Zout)/min(Zin, Zout); A < Lmin → `target_unreachable`.
- Pi: R3 (series) = ((K − 1)/2)·√(Zin·Zout/K); R1 (input shunt) = 1 / ((K + 1)/(Zin·(K − 1)) − 1/R3); R2 (output shunt) = 1 / ((K + 1)/(Zout·(K − 1)) − 1/R3). A shunt that would be negative or infinite (at A = Lmin) is reported as `open` with a warning.
- Tee: R3 (shunt) = 2√(K·Zin·Zout)/(K − 1); R1 = Zin·(K + 1)/(K − 1) − R3; R2 = Zout·(K + 1)/(K − 1) − R3.
- These reduce to the matched forms when Zin = Zout (test).

**Dissipation.** With `input_power_w`, solve the resistor network with a matched source and load (nodal analysis) and report each resistor's power.

**Expected.** 10 dB, 50 Ω: Pi 96.25 / 71.15 / 96.25 Ω; Tee 25.97 / 35.14 / 25.97 Ω; bridged Tee bridge 108.11 Ω, shunt 23.12 Ω. 75 → 50 Ω: Lmin = 5.72 dB; Pi at 10 dB: R1 207.43 Ω, R3 87.14 Ω, R2 77.11 Ω.

## A-CALC-07 Fusing current (Onderdonk)

**Source.** I. M. Onderdonk's fusing-current equation for copper conductors (1928), as published in E. R. Stauffacher, "Short-time Current Carrying Capacity of Copper Wire", *General Electric Review* 31, 1928, and reproduced in standard electrical engineering handbooks.

**Equation.** I = A · √( log10( (Tm − Ta)/(234 + Ta) + 1 ) / (33·t) ), with I in A, A cross-section in circular mils, t time in s, Tm melting temperature and Ta ambient in °C. Solve for time: t = A²·log10((Tm − Ta)/(234 + Ta) + 1) / (33·I²).

**Cross-section.** From `cross_section_mm2` (cmil = mm² / 5.067 × 10⁻⁴), from width × thickness (rectangle area converted to cmil the same way), or from AWG (A-CALC-09: cmil = (d/0.0254 mm)²).

**Validity.** Adiabatic heating (no heat loss), uniform conductor; reasonable for about 10 ms to 10 s. A PCB track is not adiabatic over seconds (heat flows into the laminate), so the result is conservative-low in time and labelled `assumptions.adiabatic: true`; warning outside 0.01–10 s.

**Expected.** AWG 24 (404.04 cmil), 1 s, 25 °C → 59.11 A; 10 s → 18.69 A. Track 0.25 mm × 35 µm (17.27 cmil), 1 s → 2.526 A.

## A-CALC-08 Wavelength, propagation delay and electrical length

**Source.** Elementary wave propagation (Pozar §1–2): v = c/√(εr μr); λ = v/f.
- v = VF·c if `velocity_factor` is given; else c/√(ε μr) with ε = `er_eff` if given else `er`.
- λ = v/f; λ/4; period = 1/f.
- delay per length = 1/v, reported in ps/mm (v converted to mm/ps); delay = L/v; length = delay·v.
- electrical length (degrees) = 360·L·f/v.

**Expected.** 1 GHz in εr = 4: λ = 149.90 mm; delay 6.671 ps/mm. 2.4 GHz free space: λ = 124.91 mm, λ/4 = 31.23 mm. 100 mm at εeff = 3.1164, 1 GHz: 211.99°.

## A-CALC-09 Reference tables

**Electrical spacing (IPC-2221B Table 6-1).** Schema: rows by voltage band (0–15, 16–30, 31–50, 51–100, 101–150, 151–170, 171–250, 251–300, 301–500, > 500 V, DC or AC peak); columns by category: B1 internal conductors; B2 external conductors, uncoated, sea level to 3050 m; B3 external conductors, uncoated, above 3050 m; B4 external conductors with permanent polymer coating (any elevation); A5 external conductors with conformal coating over assembly; A6 external component lead/termination, uncoated; A7 external component lead/termination with conformal coating. Each cell is a minimum spacing in mm; the > 500 V row holds a per-volt increment in mm/V added to the 301–500 V value at 500 V. The numeric values are factual data transcribed by the project owner from IPC-2221B into `okm/calculators/data/ipc2221b_spacing.json` (with edition and table number); OKM does not invent them. Lookup: the band containing |V| (band edges inclusive at the upper end); above 500 V, value_500 + increment × (V − 500).

**Board classes.** Schema: IPC-6011/IPC-6012 performance classes 1 (general electronic products), 2 (dedicated service), 3 (high reliability), each with a description and `key_minima` (for example minimum annular ring external/internal, minimum plating thickness in holes, allowed breakout), plus IPC-2221 producibility levels A/B/C. Values transcribed by the owner from the standards into `board_classes.json`.

**Wire gauge (ASTM B258).** Computed, no transcription: diameter d(n) = 0.127 mm × 92^((36 − n)/39) for gauge n (n = 0 for "0", −1 for "00", −2 for "000", −3 for "0000"); area = π d²/4 mm²; cmil = (d/0.0254)²; resistance per km at 20 °C = ρ20 / area (IEC 60028 copper). AWG 24: d = 0.5106 mm, area 0.2047 mm², 404.0 cmil, 84.21 Ω/km; AWG 0000: 11.684 mm; AWG 36: 0.127 mm.

**Galvanic series.** Schema: `{metal, anodic_index_v}` rows (the anodic index of common engineering metals and finishes, gold = 0.00 V as reference), source MIL-STD-889 (*Dissimilar Metals*) and the anodic index tables commonly published with it; values transcribed by the owner into `galvanic_series.json`. Pair rule: ΔV = |index(a) − index(b)|; compatible when ΔV ≤ limit, with limit 0.15 V (`harsh`: outdoor, high humidity, salt), 0.25 V (`normal`: indoor, uncontrolled humidity) and 0.50 V (`controlled`: temperature and humidity controlled).

**Missing data.** A data file that is absent gives `rows: []` and warning `table_data_missing` (never an error), so the tool ships before the owner's transcription lands.
