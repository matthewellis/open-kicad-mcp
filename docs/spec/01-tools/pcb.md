# PCB tools: board setup, graphics, footprints, schematic-to-board sync

SPDX-License-Identifier: Apache-2.0

> **Inventory-derived additions:** 21 more tools from the KiCad feature inventory (`pcb_board` +19, `pcb_footprints` +2), plus new parameters on existing tools, are specified in the section "Inventory-derived additions" at the end of this file. Counts in the tables below cover the core tools only.

This file covers editing and inspecting a `.kicad_pcb`: the outline, layers, stackup and origins; board-level graphics, text, artwork and mounting holes; placed footprints (placement, attributes, fields, pads, graphics, 3D models); a board render; and synchronisation between the schematic and the board in both directions. Routing objects (tracks, vias, zones, net classes) are in `routing.md`; placement scoring and planners are in `placement.md`. Both of those files follow the PCB domain conventions defined in §P below.

| Toolset | Active | Deferred | Notes |
|---|---|---|---|
| `pcb_board` | 19 | 0 | outline, layers, stackup, origins, board graphics and text, SVG artwork, mounting holes, render |
| `pcb_footprints` | 28 | 0 | footprint placement and editing, pad queries, footprint graphics and models, library refresh, schematic sync and back-annotation |

Clearing the board outline is `delete_board_graphics` with a layer filter.

---

## §P PCB domain conventions

These rules apply to every tool in `pcb.md`, `routing.md` and `placement.md`. Each tool entry states its **board access class** and only describes how it departs from or adds to these rules. Algorithms named here are in `03-algorithms.md` (A-PCB-01 to A-PCB-05).

### P1. Why authority matters

KiCad's PCB editor keeps the board in memory and writes the whole board when the user saves. Two consequences drive everything below:
- A file edit made while KiCad holds the board is invisible in the editor and is overwritten by the user's next save.
- A file read made while KiCad holds the board can miss unsaved editor changes.

For each call the server therefore decides whether the **live board** (KiCad over IPC) or the **saved file** is authoritative, and it never guesses.

### P2. Exact board identity

Before any IPC command that concerns a board, the server asks KiCad for its open documents and matches the requested `board` path against them (A-PCB-01). Paths are compared by canonical filesystem identity (symlinks resolved, relative paths made absolute against the project directory or, failing that, the server's working directory, case-folded only on case-insensitive filesystems). Every later IPC command is addressed to the matched document; the server never sends a document-less command that would act on "whatever board is open".

The identity probe has exactly one of these outcomes:

| Outcome | Meaning |
|---|---|
| `holds_board` | KiCad answered with a complete document list that contains this board. |
| `other_or_none` | KiCad answered with a complete list that does not contain this board (it holds other boards, or a project manager with no PCB editor). The answer names what it does hold. |
| `ambiguous` | KiCad answered, but the list is incomplete, unreadable, or matches more than one document. |
| `unreachable` | No IPC endpoint is configured, nothing listens, access is denied, or the transport failed before KiCad received the request (`ipc_failure.kind` per 02-behaviours: `not_configured`, `no_listener`, `access_denied`, `handshake_failed`, `transport_error`). |
| `rejected` | KiCad received a request and refused it, or its outcome is unknown. |

### P3. "Seen live" memory

The server keeps, for the life of the process, the set of canonical board paths that it has positively observed as `holds_board`. This is the only cross-call state in the PCB domain, and it is a safety latch, not a session: it can only make the server *more* conservative.
- The set is updated **after** each identity probe, so a board identified at the start of a call that then vanishes mid-call is still treated as seen.
- A seen board that later probes as `unreachable` or `other_or_none` is **lost**: its saved file may be older than the work the user just lost in KiCad. The server never edits a lost board's file and never answers an `auto` read from it (P6).
- The latch is cleared only by restarting the server. (Open question for the owner: whether to offer an explicit, logged reset.)

### P4. KiCad's lock file

When KiCad opens a board it creates a sibling lock file (`~<board file name>.lck` in the board's directory; the exact pattern per KiCad version lives in the adapter layer). Before **any** file write to a board the server inspects it:
- present → refuse with `not_permitted`, `reason: file_open_in_kicad` (owner ruling: files KiCad holds are never written on disk);
- cannot be inspected (any error other than "does not exist") → refuse with `not_permitted`, `reason: file_lock_unreadable`;
- absent → continue.

The server never removes or rewrites KiCad's lock file. A stale lock left by a crashed KiCad blocks file edits until the user removes it or reopens and closes the board in KiCad; the error message says so.

### P5. Board access classes and the write gate

Every PCB tool has one class:

| Class | Rule |
|---|---|
| `live_only` | Needs KiCad holding this exact board. No file path at all. |
| `live_preferred` | Live when KiCad holds the board; otherwise a file edit only through the guarded gate below. |
| `file_only` | Edits the saved file only. Refused with `not_permitted` (`reason: file_open_in_kicad`) when the probe says `holds_board` or a lock file exists (P4), and with `unsafe_file_fallback` when the board is lost (P3). |
| `project_file` | Edits `.kicad_pro` / `.kicad_dru` only; never the board. Refused with `not_permitted` (`reason: file_open_in_kicad`) while KiCad has the project open, unless an IPC command covers the change (capability-probed). |
| `n/a` | Read-only tools that follow P6 instead. |

**Guarded write gate** for `live_preferred` mutations (A-PCB-02). Evaluated top to bottom; the first matching row decides:

| Probe result | Additional condition | Decision |
|---|---|---|
| `holds_board` | – | Apply live. `source: "live"`. |
| `other_or_none` | board not in the seen set, lock file absent | Edit the file. `source: "file"`, `fallback_reason: {kind: "board_not_open", message: <KiCad's answer>}`. |
| `unreachable` | board not in the seen set, lock file absent | Edit the file. `source: "file"`, `fallback_reason: {kind: "transport_unreachable", message}`. |
| `other_or_none` or `unreachable` | board in the seen set | Refuse: `unsafe_file_fallback`, `reason: board_previously_observed_live`. |
| any | lock file present / unreadable | Refuse: `not_permitted`, `reason: file_open_in_kicad` / `file_lock_unreadable`, hint to close the board in KiCad (or keep it open so the change goes live). No override (owner ruling, DECISIONS.md "Owner rulings", 2026-12-16). |
| `ambiguous` | – | Refuse: `unsafe_file_fallback`, `reason: open_documents_ambiguous`. |
| `rejected` | – | Refuse with the KiCad error mapped to an error kind; the message states that the file was not touched. Never fall back. |

Every file-path success carries `fallback_reason` and a warning `{code: "file_edit_not_in_editor", message}` telling the user that a KiCad instance opening this board later will see the change, but one that already had it open in another process would not.

`live_only` tools map the probe as follows: `unreachable` → `kicad_unavailable` (with `ipc_failure`); `other_or_none` → `wrong_document` (with `requested` and `open_documents`), or `kicad_unavailable` with `reason: no_pcb_editor` when KiCad serves no board at all; `ambiguous` → `wrong_document` with `reason: open_documents_ambiguous`.

### P6. Reads and `board_source`

Every PCB read tool accepts `board_source` (`auto` default | `live` | `saved`) (A-PCB-03):
- `auto`: live when `holds_board`. Otherwise the saved file, but only with a stated reason: `kicad_unreachable`, `board_not_open_in_kicad`, or `no_pcb_editor`. A lost board (P3) is refused with `unsafe_file_fallback` (`reason: board_previously_observed_live`), and the message suggests `board_source: "saved"`.
- `live`: refuses unless `holds_board` (`kicad_unavailable` or `wrong_document`).
- `saved`: never contacts KiCad.
- Once KiCad has identified the board in this call, a failed live query is an error; it is never replaced by a file answer.

Every read returns `source` (`live` | `saved_file`) and `source_evidence`: `{board_state: "live" | "saved_file", excludes_unsaved_editor_state: bool, reason: <one of the reasons above> | "explicitly_requested" | "explicitly_requested_after_live_observation", detail}`. Where a field has no IPC equivalent (for example a layer's numeric file id), the live answer fills it from the saved file and lists that in `sources` (a map from output section to `live` | `saved_file` | `project_file` | `derived` | `unavailable`).

**Live snapshot.** Tools that need the whole board's content (scoring, planners, DRC-backed checks, renders) obtain it on the live path with KiCad's "serialise document to string" IPC command, which returns the editor's current board including unsaved changes. The snapshot is parsed exactly like a saved file and is never written over the user's board (it may be written to a private temporary file for `kicad-cli`).

### P7. Revisions, atomic file edits and format preservation

File edits follow 02-behaviours §file safety (A-PCB-04):
- Read, plan in memory, write a sibling temporary file, fsync, rename over the target. Immediately before the rename, the file's revision is compared with the one that was read; a difference is `conflict` and nothing is written.
- `expected_revision` (optional on every mutation): compared before planning; a mismatch is `conflict`.
- After the write, the changed objects are re-parsed from the file and reported **as written** (for example the normalised root angle). A failed re-check is `readback_mismatch`.
- The board's format version is never changed. A KiCad 9 board stays KiCad 9: its top-level net table is maintained (new nets get the next free net number), its indentation style is kept, and tokens the adapter does not know are carried through unchanged. New boards are written in the KiCad 10 format.
- No backup copies are written. The owner may add an opt-in backup later (open question in notes).

**Live revision.** On the live path `revision` is the hash of the live snapshot after the commit (00-architecture §6); `expected_revision` given on a live call is compared with a snapshot taken before the commit. Live mutations also return `undo: {steps: 1}` (one KiCad undo step per call unless the entry says otherwise) and `saved: false`: live edits are not written to disk; the caller saves with `save_board` (project domain) or the user saves in KiCad.

### P8. Live mutation protocol and uncertain outcomes

Every live mutation is wrapped in one KiCad commit (begin, create/update/delete, end), so one call is one undo step (A-PCB-05). On any failure before the end of the commit the commit is dropped. If a request was delivered but the reply was lost or undecodable, or a drop failed, the result is `outcome_uncertain` with `board_state: "unknown"` and `retry_safe: false`. The server never retries automatically and never falls back to the file after KiCad has received a request. Long batch operations (schematic sync) get a bounded recovery window (A-PCB-05); if recovery proves the board unchanged (commit dropped and snapshot byte-identical) the error is still `outcome_uncertain` but with `board_state: "unchanged"`, `drop_confirmed: true`.

After each live commit the changed items are read back over IPC and reported from the read-back. A read-back that disagrees with the request is `readback_mismatch` (the commit is not undone automatically; the message tells the user to undo in KiCad if needed).

### P9. Locked items

KiCad's lock flag protects geometry. Any mutation that would **move, rotate, flip, resize, reshape or delete** a locked footprint, locked board graphic or locked footprint child is refused with `plan_blocked` and `reasons: [{code: "locked_item", uuid, reference?, kind}]`. Batch tools refuse the whole batch. Non-geometric edits (value, fields, field visibility, attributes, 3D-model entries, group membership) are allowed on locked footprints. There is no override flag; the user unlocks in KiCad or with `edit_footprint` (`locked: false`).

### P10. Layer validation

Layer names in inputs are KiCad canonical names (`F.Cu`, `In1.Cu`…`In30.Cu`, `B.Cu`, `F.SilkS`, `B.SilkS`, `F.Mask`, `B.Mask`, `F.Paste`, `B.Paste`, `F.Adhes`, `B.Adhes`, `F.CrtYd`, `B.CrtYd`, `F.Fab`, `B.Fab`, `Edge.Cuts`, `Margin`, `Dwgs.User`, `Cmts.User`, `Eco1.User`, `Eco2.User`, `User.1`…`User.45`, `Rescue`). A layer's board user name is also accepted when it matches exactly one enabled layer; the response reports the canonical name. Validation happens before KiCad is contacted (some KiCad 10 builds crashed on invalid layer values over IPC):
- unknown name → `invalid_argument`, `reason: unknown_layer`;
- known but not enabled on this board → `invalid_argument`, `reason: layer_not_enabled`;
- enabled but not allowed for this tool (for example a non-copper layer for a pad side, or `Edge.Cuts` for text) → `invalid_argument`, `reason: layer_not_allowed`.

Numeric layer ids are never accepted in inputs. The id table per file version is in the adapter layer (A-PCB-06).

### P11. Footprint selection

Tools that act on one footprint take `reference` (exact, case-sensitive designator) or `uuid` (KiCad's KIID); exactly one is required. A `reference` shared by several footprints is `ambiguous_target` with `candidates: [{uuid, reference, footprint, x, y, layer}]`; the caller retries with `uuid`. Tools that act on several take `references` (array) and refuse duplicates in the array (`invalid_argument`). Unknown references are `not_found` and, in batch tools, refuse the whole call, listing every missing one (sorted).

### P12. Version gates and representability

- **Flip:** live flipping uses KiCad's native flip command, available from KiCad 10.0.6. Older live KiCad (including all of 9.x) gives `unsupported_capability` (`capability: "flip_items"`, `required_version: "10.0.6"`); the server does not fall back to the file while KiCad holds the board.
- **Whole-footprint rewrites.** KiCad's IPC API updates a footprint by sending the whole footprint back. Before any live update of an existing footprint, the server inspects the footprint in the live snapshot (A-PCB-22) and:
  - refuses with `plan_blocked` (`code: api_unrepresentable_footprint`, `detail`) when the footprint carries data that this KiCad version's API cannot transmit: a pad-to-unit map (`units` block) on KiCad before 10.0.8, a component class, or nested groups;
  - proceeds with a warning (`code: api_rewrite_lossy`, naming the references) when only cosmetic data may change (graphic stroke type "default" written back as "solid", pad fabrication properties such as heatsink marking on versions known to drop them).
- **IPC capability** is probed at runtime (02-behaviours); a command the connected KiCad lacks gives `unsupported_capability` naming it. KiCad 9 IPC is supported where its messages exist; KiCad 11 is best effort.
- **Active layer and other editor state** are only reachable if the connected KiCad exposes them (see `set_active_layer`).

### P13. IPC units

KiCad's IPC API uses signed 64-bit integer nanometres for lengths and degrees for angles. Inputs in mm are multiplied by 1e6 and rounded half away from zero; outputs are divided by 1e6 and reported with up to 6 decimals. Angles are normalised as KiCad reports them. File-path outputs use the same rounding so that live and file answers compare equal within the harness tolerance.

### P14. Shared output fields for PCB mutations

| Field | Meaning |
|---|---|
| `source` | `live` or `file` |
| `fallback_reason` | file path only: `{kind: board_not_open | transport_unreachable, message}` |
| `revision`, `changed` | per README |
| `undo` | live path only: `{steps: 1}` |
| `saved` | live path only: always `false` |
| `warnings` | `[{code, message}]` |

Entries below list only tool-specific output fields; the P14 fields are always present for mutations, and `source` / `source_evidence` / `sources` for reads.

### P15. No session state

OKM keeps no in-memory board between calls and never pins a session to one transport. Every call names its `board` explicitly. Transport is chosen per call by the probe plus the seen-live latch (P2, P3). Each file edit is a complete atomic write, and live edits are never saved implicitly. External changes are caught by `expected_revision` and the pre-rename revision check (P7). No backups are written by default. A tool either has a real live implementation (most tools here) or is in the `file_only` class.

---

## Toolset `pcb_board`

### `set_board_outline`
- **Toolset:** `pcb_board` · **Access:** write-live · **Board access class:** `live_preferred`
- **Annotations:** readOnlyHint false, destructiveHint true, idempotentHint true, openWorldHint false
- **Purpose:** Make the board outline exactly the given shape, replacing the existing outline. Use `add_board_outline` to add cut-outs or extra shapes.
- **Input:**

  | Field | Type | Req | Default | Notes (units) |
  |---|---|---|---|---|
  | `board` | string | yes | | `.kicad_pcb` path |
  | `shape` | enum `rectangle` \| `rounded_rectangle` \| `circle` \| `polygon` | no | `rectangle` | |
  | `x`, `y` | number | no | 0, 0 | rectangle types: top-left corner; circle: centre (mm) |
  | `width`, `height` | number > 0 | rectangle types | | mm |
  | `corner_radius` | number ≥ 0 | rounded_rectangle | | mm; must be ≤ half the shorter side; 0 gives a plain rectangle |
  | `radius` | number > 0 | circle | | mm |
  | `points` | array of `{x, y}` | polygon | | ≥ 3 distinct vertices, mm; do not repeat the first vertex; must be a simple polygon |
  | `line_width` | number > 0 | no | 0.05 | Edge.Cuts stroke, mm |
  | `clear_all_edge_cuts` | bool | no | false | also delete every other top-level Edge.Cuts item (cut-outs, stray pieces) |
  | `expected_revision` | string | no | | P7 |

- **Output:** `shape`, `bbox {x_min, y_min, x_max, y_max, width, height}`, `created [{uuid, kind}]` (kinds `line`, `arc`, `circle`, `poly`), `removed [{uuid, kind}]`, plus P14 fields.
- **Side effects:** In one commit or one file write: deletes the existing outline items, then draws the new shape on Edge.Cuts with fresh UUIDs (A-PCB-07). The existing outline is identified by A-PCB-08: if top-level Edge.Cuts items form exactly one closed loop and nothing else, that loop is removed. If they include anything else (a second closed loop such as a cut-out, an open chain, text), the call is refused unless `clear_all_edge_cuts: true`, in which case every top-level Edge.Cuts item is removed. Edge.Cuts items owned by footprints are never touched. An empty Edge.Cuts layer is simply drawn on.
- **Errors:** `invalid_argument` (missing size for the shape, non-positive size, size that rounds to 0 nm, `corner_radius` too large, fewer than 3 polygon points, repeated or self-intersecting polygon, zero-area polygon); `plan_blocked` (`code: edge_cuts_not_single_outline` listing the extra item kinds and UUIDs; `code: locked_item` for any locked item that would be removed); write-gate errors (P5); `conflict` (revision).
- **KiCad versions:** 10 baseline; 9 same (file path writes 9-format tokens); rectangles are drawn as four lines (not a single rect shape) so that the outline classifier and older tools see a uniform representation.
- **Aliases:** `set_board_size`, `replace_board_outline`
- **Notes:** The outline is replaced atomically (one commit or one write). Any single closed loop counts as "the outline". Cut-outs are never deleted silently; the call is refused instead. An over-large corner radius is refused, not clamped. Edges use 0.05 mm strokes (KiCad's default edge width).
- **Scenarios:** SC-PCB-011, SC-PCB-012, SC-PCB-019

### `add_board_outline`
- **Toolset:** `pcb_board` · **Access:** write-live · **Board access class:** `live_preferred`
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Draw an additional closed shape on Edge.Cuts (a cut-out, slot, or a first outline), without removing anything.
- **Input:** `board`, `shape`, `x`, `y`, `width`, `height`, `corner_radius`, `radius`, `points`, `line_width`, `expected_revision`, all exactly as in `set_board_outline` (no `clear_all_edge_cuts`). `shape` is required here.
- **Output:** `shape`, `bbox`, `created [{uuid, kind}]`, `line_count`, `arc_count`, plus P14 fields.
- **Side effects:** Appends the items (A-PCB-07). A rounded rectangle is four shortened lines plus four 90° arcs (start, mid, end). Live and file paths produce identical geometry.
- **Errors:** as `set_board_outline` except `edge_cuts_not_single_outline` and `locked_item` cannot occur.
- **KiCad versions:** as `set_board_outline`.
- **Aliases:** none
- **Notes:** Rectangles take a corner plus size. Every shape is implemented on both the live and file paths. An over-large radius is refused (`invalid_argument`), not clamped.
- **Scenarios:** SC-PCB-013, SC-PCB-014

### `get_board_info`
- **Toolset:** `pcb_board` · **Access:** read · **Board access class:** `n/a`
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** One summary of a board: title block, page, layers, counts and outline size.
- **Input:** `board` (string, req); `board_source` (enum, default `auto`).
- **Output:**
  - `file`, `format_version` (file's version token), `generator_version`
  - `title`, `date`, `revision_text`, `company`, `comments[]` (title-block comments 1–9, `null` when absent)
  - `paper` (name; `"A4"` when the file has none), `paper_size_mm {width, height}` (custom "User" size only, else `null`), `portrait` (bool)
  - `layer_count` (enabled layers), `copper_layer_count`
  - `net_count`: distinct named nets, excluding the unconnected net (on KiCad 10 files, which have no net table, counted from every net name used on pads, tracks, vias and zones)
  - `footprint_count`, `track_count`, `via_count`, `zone_count`
  - `outline_bbox {x_min, y_min, x_max, y_max, width, height}` from Edge.Cuts, or `null` when there is no outline; `outline_shape` (`rectangular` | `unproven` | `missing`, A-PCB-08)
  - `board_thickness` (mm, from the stackup or general section, else `null`)
  - P6 fields. The page settings and format version always come from the file (`sources` says so); IPC exposes no page settings.
- **Side effects:** none.
- **Errors:** `not_found` (board file missing); `invalid_argument` (file unparseable as a board); P6 refusals.
- **KiCad versions:** 9 boards report `net_count` from the net table (excluding net 0); 10 from used names.
- **Aliases:** none
- **Notes:** One payload for both paths and no DRC status (use `run_drc`).
- **Scenarios:** SC-PCB-018

### `get_board_extents`
- **Toolset:** `pcb_board` · **Access:** read · **Board access class:** `n/a`
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Bounding boxes of the board outline and of the board's content.
- **Input:** `board` (string, req); `board_source` (default `auto`).
- **Output:**
  - `outline`: `{x_min, y_min, x_max, y_max, width, height, center {x, y}}` of top-level Edge.Cuts items (arcs and circles by their true extent, strokes excluded), or `null` when there is no outline.
  - `content`: the same box over every board item (footprints by their pads and graphics, tracks, vias, zones, board graphics), excluding footprint text; `null` on an empty board.
  - `empty` (bool): no items at all.
  - `unmeasured[]`: item classes that could not be measured (file path: kinds the parser cannot bound; live path: classes KiCad would not enumerate).
  - P6 fields.
- **Side effects:** none.
- **Errors:** as `get_board_info`.
- **KiCad versions:** no differences.
- **Aliases:** none
- **Notes:** Both the content box and the Edge.Cuts box are returned. An empty board returns `null` boxes and `empty: true`.
- **Scenarios:** SC-PCB-019

### `get_layer_list`
- **Toolset:** `pcb_board` · **Access:** read · **Board access class:** `n/a`
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** The board's enabled layers with names, types and user names.
- **Input:** `board` (string, req); `board_source` (default `auto`).
- **Output:** `count`, `copper_layer_count`, `layers[]` in board order, each `{name (canonical), display_name (user name if set, else canonical), user_name (or null), id (numeric id in this file's version), type (signal | power | mixed | jumper | user | front | back | …, as KiCad stores it), copper (bool)}`, P6 fields. `id`, `type` and `user_name` always come from the saved file (no IPC equivalent) and are `null` with a note when the file cannot be read.
- **Side effects:** none.
- **Errors:** P6 refusals; `not_found`.
- **KiCad versions:** ids follow the file's version (A-PCB-06).
- **Aliases:** none
- **Scenarios:** SC-PCB-003, SC-PCB-006, SC-PCB-007, SC-PCB-020

### `add_layer`
- **Toolset:** `pcb_board` · **Access:** write-live · **Board access class:** `live_preferred`
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Enable a layer on a board: an inner copper layer (raising the copper count) or a user/technical layer, optionally with a user name and type.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `layer` | string | yes | | canonical name: `In<n>.Cu` (1–30), `User.<n>` (1–45), or a technical layer the board lacks |
  | `user_name` | string | no | | stored only if it differs from the canonical name; must be unique among the board's layer names |
  | `type` | enum `signal` \| `power` \| `mixed` \| `jumper` | no | `signal` | copper layers only |
  | `expected_revision` | string | no | | |

- **Output:** `added_layers [{name, id, type, user_name}]` (all layers enabled by this call), `copper_layer_count`, `already_enabled` (bool), `stackup_rows_added` (int), plus P14 fields.
- **Side effects:** Live through KiCad's API when KiCad holds the board, otherwise a file write (A-PCB-06). See *Open in KiCad* below. Inner copper: the copper count is raised to the smallest even count that includes the requested layer, enabling every inner layer below it with KiCad's canonical names (KiCad needs an even copper count); never lowered. If the board has a stackup section, a copper row for each new copper layer and one dielectric row per new pair are inserted with KiCad's default values, and a warning `stackup_defaults_inserted` says the user must set real values in Board Setup or with `set_stackup_layer`. If the layer is already enabled, only `user_name`/`type` are updated (no-op if equal).
- **Errors:** `invalid_argument` (`reason: non_canonical_layer` with a hint to pass a canonical layer and `user_name`; out-of-range ordinal; `type` given for a non-copper layer; duplicate user name); `unsupported_capability` (`capability: ipc_board_layers`, `reason: board_open_in_kicad`: the board is open and the call needs what the API cannot do); `unsafe_file_fallback` (lost or locked board).
- **Open in KiCad:** the layers are set with `SetEnabledLayers` (KiCad 9.0.5+), which adds layers only with KiCad's names and the `signal` type, writes no stackup rows and cannot be undone. So a live call is refused when it gives `user_name`, a `type` other than `signal`, or adds copper to a board with a stackup section. A live change that adds layers warns `layer_change_not_undoable`; it is checked by reading back the enabled layer names.
- **KiCad versions:** layer ids come from the file version's table (KiCad 9 and 10: F.Cu 0, B.Cu 2, In<n>.Cu 2n+2; user layers per KiCad's table). Writing to a board older than KiCad 9 is `unsupported_capability`.
- **Aliases:** none
- **Notes:** Layer ids follow KiCad's id table, and copper layers are enabled in pairs. The requested type is stored. No position argument is needed because F.Cu and B.Cu always exist.
- **Scenarios:** SC-PCB-021

### `set_active_layer`
- **Toolset:** `pcb_board` · **Access:** write-live · **Board access class:** `live_only`
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Change the PCB editor's active layer. This is editor state, never stored in the file.
- **Input:** `board` (string, req); `layer` (string, req; canonical or unique user name, must be enabled).
- **Output:** `layer` (canonical), `display_name`, `previous_layer` (if KiCad reports it).
- **Side effects:** Live editor state only; no commit, no undo step; the board file is never written (writing an active-layer token into a KiCad 10 board corrupts it).
- **Errors:** `unsupported_capability` (`capability: "set_active_layer"`) when the connected KiCad exposes no active-layer command; P10 layer errors; `kicad_unavailable`, `wrong_document`.
- **KiCad versions:** capability-probed; user-layer names only where KiCad accepts them.
- **Aliases:** none
- **Notes:** The layer is set when the capability exists; otherwise the call is refused. The file is never touched.
- **Scenarios:** SC-PCB-022

### `get_board_stackup`
- **Toolset:** `pcb_board` · **Access:** read · **Board access class:** `n/a`
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Read the physical stackup and optionally compare it with a fabricator's expected stackup.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `board_source` | enum | no | `auto` | live uses KiCad's stackup query; saved parses the setup section |
  | `expected` | object | no | | only given fields are compared |
  | `expected.board_thickness` | number | no | | mm |
  | `expected.copper_layer_count` | int ≥ 1 | no | | |
  | `expected.finish` | string | no | | case-insensitive |
  | `expected.impedance_controlled` | bool | no | | |
  | `expected.layers[]` | array | no | | each row: `index` (int ≥ 0, stackup row order) and/or `layer` (canonical name, user name, or dielectric label such as `dielectric 1`); if both, they must name the same row. Optional `type` (`copper`/`dielectric`/`soldermask`/`solderpaste`/`silkscreen`), `thickness` (mm; dielectric: total of sub-layers), `material` (case-insensitive; dielectric: every sub-layer), `epsilon_r`, `loss_tangent` (≥ 0) |
  | `thickness_tolerance` | number ≥ 0 | no | 0.001 | mm |
  | `epsilon_tolerance` | number ≥ 0 | no | 0.01 | absolute, for εr |
  | `loss_tangent_tolerance` | number ≥ 0 | no | 0.0001 | absolute |

- **Output:** `copper_layer_count`, `board_thickness` (computed from the rows; `general_thickness` as stored in the file if present), `finish`, `impedance_controlled`, `edge_connector`, `edge_plating`, `layers[]` in stackup order, each `{index, name (canonical or dielectric label), user_name, type, dielectric_type (`core`/`prepreg` when the file says, else null), enabled, thickness, thickness_locked, material, epsilon_r, loss_tangent, sublayers[] (dielectric only, when more than one)}`, `findings[]` each `{index, name, field, kind: missing | mismatch | not_reported | not_found, expected, actual, delta}`, `finding_count`, `ok` (no `mismatch`/`not_found` findings), `hint` (stackup is edited in Board Setup, with `set_stackup_layer` or with `set_board_stackup`), P6 fields.
- **Side effects:** none.
- **Errors:** `not_found` (no stackup section on the saved path; the live path reports KiCad's default stackup); `invalid_argument` (an expected row with neither `index` nor `layer`, `index` and `layer` disagreeing, a name matching several rows, negative tolerance); P6 refusals.
- **KiCad versions:** KiCad's default finish "None" is indistinguishable from an explicit choice of none; reported as is.
- **Aliases:** `get_stackup`
- **Notes:** Both the live board and the saved file are supported through `board_source`. `missing` findings (unspecified fab values) are reported, and rows are matched by index with tolerances.
- **Scenarios:** SC-PCB-023

### `set_stackup_layer`
- **Toolset:** `pcb_board` · **Access:** write-file · **Board access class:** `file_only`
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Edit one stackup row of a closed board: thickness, and for dielectrics material, εr and loss tangent.
- **Input:** `board` (req); `index` (int ≥ 0) and/or `layer` (canonical, user name, or dielectric label); at least one, and they must agree; `sublayer` (int ≥ 0, default 0, dielectric sub-ply); `thickness` (> 0, mm); `epsilon_r` (> 0, dielectric only); `loss_tangent` (≥ 0, dielectric only); `material` (non-empty, dielectric only); `create_stackup` (bool, default false: when the board has no stackup section, first write the one KiCad 10 uses for a board without one, then apply the value fields; alone it only creates); `expected_revision`. At least one value field is required unless `create_stackup`.
- **Output:** `layer` (the updated row in the `get_board_stackup` row format), `general_thickness` (new value or unchanged), plus P14 fields.
- **Side effects:** Rewrites only the chosen row's tokens (A-PCB-13), keeping order, indentation and any `locked` marker. Missing material/εr/loss tokens are inserted after the sub-layer's thickness. When thickness changed and every copper and dielectric row has a thickness, the general board thickness is set to the new sum.
- **Errors:** `invalid_argument` (no value field, dielectric-only field on another row type, non-positive thickness or εr, negative loss tangent, sub-layer out of range); `not_found` (row, or no stackup section without `create_stackup`); `ambiguous_target` (name matches several rows); `conflict` (`board_open_in_kicad`, revision); `unsafe_file_fallback`.
- **KiCad versions:** KiCad's stackup is not writable over IPC in 9/10; if a later version adds it, this tool may become `live_preferred` (capability-probed).
- **Aliases:** none
- **Scenarios:** SC-PCB-024

### `set_board_stackup`
- **Toolset:** `pcb_board` · **Access:** write-file · **Board access class:** `file_only`
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Set the whole physical stackup of a closed board in one planned call: copper weights, every dielectric, solder mask thickness, finish, impedance control and edge options, checked against a board thickness.
- **Input:** planned edit (`dry_run`, default true; `expected_plan_revision` to apply).

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `copper_oz` | object key → oz > 0 | no | | 1 oz = 0.035 mm. Keys: a copper layer (canonical or user name), or `outer`, `inner`, `all`; a named layer beats `outer`/`inner`, which beat `all` |
  | `copper_thickness` | object key → mm > 0 | no | | keyed like `copper_oz`; a key in both is `invalid_argument` |
  | `dielectrics[]` | array | no | | exactly one entry per dielectric, top to bottom; `{}` keeps a row. Each: `type` (`core`/`prepreg`), `thickness` (mm, or `"remainder"`), `material`, `epsilon_r` (> 0), `loss_tangent` (≥ 0), or `plies[]` (1–10 of `{thickness, material?, epsilon_r?, loss_tangent?}`) which replaces the row's sub-layers; a value a new ply leaves out comes from the row's first old ply |
  | `soldermask_thickness` | mm > 0 | no | | both masks |
  | `finish` | string | no | | stored as given, e.g. `ENIG`, `HAL lead-free`, `None` |
  | `impedance_controlled` | bool | no | | |
  | `edge_connector` | enum `no`/`yes`/`bevelled` | no | | |
  | `edge_plating` | bool | no | | |
  | `board_thickness` | mm > 0 | no | | the rows (masks included) must add up to it within 0.001 mm, or one dielectric with `thickness: "remainder"` takes what the others leave |

- **Output:** `plan {stackup_created, changes[{index, name, field, before, after}], board_thickness_before, board_thickness_after}` (section fields have null `index` and `name`), `layers[]` (the stackup after the change, or as planned on a dry run, in the `get_board_stackup` row format), `finish`, `impedance_controlled`, `edge_connector`, `edge_plating`, `board_thickness`, plus planned-edit and P14 fields.
- **Side effects:** One atomic board write. Rows are changed in place: tokens not named are kept, `locked` markers stay on rows whose plies are kept, and a dielectric's `plies` with a new count rewrites only its ply tokens. New section tokens go in KiCad's order. The general board thickness is set to the sum of the rows. A board with no stackup first gets KiCad's default one (as `set_stackup_layer`'s `create_stackup`), with warning `stackup_created`.
- **Errors:** `invalid_argument` (`no_value`, `not_a_copper_layer`, `no_such_layers`, `given_twice`, `wrong_count`, `remainder_needs_board_thickness`, `several_remainders`, `plies_and_values`, `several_plies` for a scalar thickness on a row with several plies, `no_soldermask`); `plan_blocked` (`thickness_mismatch` with the rows' sum, `no_room_for_remainder`); `not_permitted` (`file_open_in_kicad`); `conflict` (revision, plan revision).
- **KiCad versions:** 9 and 10 by file. KiCad's stackup is not writable over IPC in 9 or 10 (`UpdateBoardStackup` unhandled on 10.0.9); 11: re-probe.
- **Aliases:** none
- **Scenarios:** SC-PCB-068

### `set_board_origin`
- **Toolset:** `pcb_board` · **Access:** write-live · **Board access class:** `live_preferred`
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Set the drill/place (auxiliary) origin and/or the grid origin.
- **Input:** `board` (req); `type` (enum `drill` \| `grid` \| `both`, default `drill`); `x`, `y` (number, req, mm); `expected_revision`.
- **Output:** `drill_origin {x, y}`, `grid_origin {x, y}` (both read back), plus P14 fields.
- **Side effects:** Live: KiCad's board-origin command (capability-probed). File: rewrites the setup section's aux-axis and grid origin entries.
- **Errors:** `invalid_argument`; `unsupported_capability` when KiCad holds the board but has no origin command (no file fallback while it holds it); write-gate errors.
- **KiCad versions:** live path needs the origin IPC command (present in recent 9.x and 10; probed).
- **Aliases:** none
- **Notes:** Both the live and file paths are supported. The auxiliary origin is named `drill` here (KiCad's UI name).
- **Scenarios:** SC-PCB-025

### `get_board_origin`
- **Toolset:** `pcb_board` · **Access:** read · **Board access class:** `n/a`
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Read the drill/place origin and the grid origin.
- **Input:** `board` (req); `board_source` (default `auto`).
- **Output:** `drill_origin {x, y}`, `grid_origin {x, y}` (0,0 when absent from the file), P6 fields.
- **Errors:** P6 refusals; `not_found`.
- **Aliases:** none
- **Scenarios:** SC-PCB-025

### `list_board_graphics`
- **Toolset:** `pcb_board` · **Access:** read · **Board access class:** `n/a`
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** List top-level board graphics (not footprint children): lines, arcs, rectangles, circles, polygons, Béziers, text, text boxes, dimensions.
- **Input:** `board` (req); `layer` (string, opt; P10); `types` (array of `line|rect|arc|circle|poly|curve|text|textbox|dimension`, opt); `uuids` (string[], opt); `board_source` (default `auto`).
- **Output:** `count`, `graphics[]` each `{uuid, type, layer, locked, width (stroke mm), fill (bool), start {x,y}, end {x,y}, mid {x,y} (arcs), center {x,y} (circles), radius, points[] (poly/curve), text, position {x,y}, rotation, size, glyph_width (text glyph width), bbox {x_min, y_min, x_max, y_max}}`; fields absent where they do not apply. P6 fields.
- **Errors:** `invalid_argument` (unknown type, layer errors); P6 refusals.
- **Aliases:** `list_graphics`
- **Notes:** Items are reported with the stable type names used by `delete_board_graphics`, not internal class names or enum numbers.
- **Scenarios:** SC-PCB-016

### `update_board_graphic`
- **Toolset:** `pcb_board` · **Access:** write-live · **Board access class:** `live_preferred`
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Change properties of one top-level board graphic by UUID.
- **Input:** `board` (req); `uuid` (req); optional `layer`, `width` (mm, > 0), `fill` (bool), `start`, `end`, `mid`, `center` ({x,y} mm), `radius`, `points[]`, `position`, `rotation`, `text`, `size` (text glyph height mm; without `glyph_width` the width becomes the same, as before), `glyph_width` (text glyph width mm, spec addition), `mirrored` (bool, text and text boxes, spec addition: KiCad's `(justify … mirror)`; text on a back layer must be mirrored or DRC reports `nonmirrored_text_on_back_layer`, and changing `layer` leaves it as it was), `justify` (`left` \| `center` \| `right`, text and text boxes, spec addition; the same values `list_board_graphics` reports); `expected_revision`.
- **Output:** `graphic` (the item after the edit, in the `list_board_graphics` format), `changed_fields[]`, plus P14 fields.
- **Side effects:** One commit or one file write.
- **Errors:** `not_found` (no top-level graphic with that UUID; footprint children are not searched, use `edit_placed_footprint_graphic`); `invalid_argument` (`reason: property_not_applicable`, naming each property the item type cannot take, e.g. `text` on a line; nothing is changed); P10; `plan_blocked` (`locked_item` for geometric changes); write-gate errors.
- **Aliases:** `update_graphic`
- **Notes:** Properties the item cannot take are refused and named, never silently ignored.
- **Scenarios:** SC-PCB-016

### `delete_board_graphics`
- **Toolset:** `pcb_board` · **Access:** write-live · **Board access class:** `live_preferred`
- **Annotations:** readOnlyHint false, destructiveHint true, idempotentHint true, openWorldHint false
- **Purpose:** Delete top-level board graphics matching a filter. Clearing Edge.Cuts is `layer: "Edge.Cuts"`.
- **Input:** `board` (req); `uuids` (string[], opt); `layer` (opt); `types` (array as in `list_board_graphics`, opt); at least one of the three is required; `dry_run` (bool, default false); `expected_revision`.
- **Output:** `matched` (count), `deleted` (0 on dry run), `dry_run`, `graphics[]` (each `{uuid, type, layer, x, y}` of the item's origin), `missing_uuids[]` (requested UUIDs that matched nothing), plus P14 fields when not a dry run.
- **Side effects:** Removes every item matching **all** given filters, in one commit or one file write. Never touches footprints or their children, zones, tracks, vias, groups or reference images.
- **Errors:** `invalid_argument` (`field: filter` when no filter; unknown type listing valid ones; layer errors); `not_found` when `uuids` is the only filter and none matched; `plan_blocked` (`locked_item`: any locked match refuses the whole call); write-gate errors; live path: if KiCad reports a matched item with no id, the call stops with `readback_mismatch`.
- **KiCad versions:** none.
- **Aliases:** `delete_graphics`, `delete_graphic`, `clear_board_outline`
- **Notes:** Clearing the board outline is a layer filter on `Edge.Cuts`. A repeat delete of the same UUID returns `not_found` only when UUIDs were the sole filter. `dry_run` defaults to false: every real deletion reports the deleted items and is one undo step live; on the file path callers wanting review should dry-run first.
- **Scenarios:** SC-PCB-015

### `add_board_text`
- **Toolset:** `pcb_board` · **Access:** write-live · **Board access class:** `live_preferred`
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Add a free text item to the board.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `text` | string | yes | | non-empty; may contain KiCad text variables |
  | `x`, `y` | number | yes | | anchor, mm |
  | `layer` | string | no | `F.SilkS` | any enabled non-`Edge.Cuts` layer (P10) |
  | `size` | number > 0 | no | 1.0 | glyph height, mm; also the width unless `glyph_width` is given |
  | `glyph_width` | number > 0 | no | `size` | glyph width, mm (spec addition), for glyphs narrower or wider than they are tall; KiCad's `(size height width)` |
  | `thickness` | number > 0 | no | `size`·0.15, bold `size`·0.2 | stroke, mm |
  | `rotation` | number | no | 0 | degrees |
  | `bold`, `italic` | bool | no | false | |
  | `mirror` | enum `auto` \| `true` \| `false` | no | `auto` | `auto` mirrors on back-side layers (`B.*`), as KiCad does when placing text there |
  | `justify` | enum `left` \| `center` \| `right` | no | `center` | |
  | `expected_revision` | string | no | | |

- **Output:** `uuid`, `text`, `x`, `y`, `layer`, `size`, `glyph_width`, `thickness`, `rotation`, `bold`, `italic`, `mirrored`, `justify` (read back), plus P14 fields.
- **Side effects:** One commit or file write.
- **Errors:** `invalid_argument` (empty text, layer errors, non-positive size).
- **KiCad versions:** none.
- **Aliases:** none
- **Notes:** Style is two booleans (`bold`, `italic`). Thickness and mirror are honoured on both paths. Mirroring defaults to KiCad's own behaviour for back layers.
- **Scenarios:** SC-PCB-001, SC-PCB-010, SC-PCB-026

### `import_svg_logo`
- **Toolset:** `pcb_board` · **Access:** write-live · **Board access class:** `live_preferred`
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Convert an SVG's shapes into board polygons (logos, artwork) on a silkscreen, copper, mask or user layer.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `svg` | string | yes | | path to the SVG (allowed roots apply) |
  | `width` | number > 0 | yes | | target width of the artwork's bounding box, mm; aspect ratio kept |
  | `x`, `y` | number | no | 0, 0 | top-left of the artwork, mm |
  | `layer` | string | no | `F.SilkS` | enabled silkscreen, copper, mask, Fab or user layer (P10) |
  | `filled` | bool | no | true | false draws outlines only |
  | `stroke_width` | number ≥ 0 | no | 0 | outline stroke, mm; must be > 0 when `filled` is false |
  | `expected_revision` | string | no | | |

- **Output:** `polygon_count`, `hole_count` (holes preserved by fracturing), `strokes_not_drawn` (stroke-only SVG elements skipped when `filled`), `skipped_elements` (hidden, text, unsupported), `size {width, height}` (mm), `layer`, `uuids[]`, plus P14 fields.
- **Side effects:** Adds one closed board polygon per filled region (A-PCB-12), in one commit or file write. Curves are flattened; regions with holes are honoured using the SVG fill rule.
- **Errors:** `not_found` (SVG missing); `invalid_argument` (`reason: svg_parse_error`, `svg_zero_size`, `no_drawable_shapes`, `no_valid_polygons_after_scaling`; layer errors; `stroke_width` 0 with `filled: false`).
- **KiCad versions:** none.
- **Aliases:** none
- **Notes:** The SVG fill rule is honoured, so letter counters stay open. The layer is validated and failures return structured errors.
- **Scenarios:** SC-PCB-027

### `add_mounting_hole`
- **Toolset:** `pcb_board` · **Access:** write-live · **Board access class:** `live_preferred`
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Place a mounting-hole footprint (unplated by default).
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `x`, `y` | number | yes | | mm |
  | `drill` | number > 0 | no | 3.2 | mm |
  | `plated` | bool | no | false | |
  | `pad_diameter` | number | no | plated: `drill`+1.0; unplated: `drill` | copper/mask diameter, mm; must be ≥ `drill` |
  | `geometry` | enum `auto` \| `library` \| `generated` | no | `auto` | see side effects |
  | `footprint` | string | no | | explicit `Library:Footprint` to place instead (then `drill`, `plated`, `pad_diameter` are ignored) |
  | `reference` | string | no | next free `H<n>` | |
  | `expected_revision` | string | no | | |

- **Output:** `reference`, `uuid`, `x`, `y`, `drill`, `plated`, `pad_diameter`, `footprint` (library id written, or `null` for an unlinked generated footprint), `geometry` (`library` | `generated`), `geometry_note`, plus P14 fields.
- **Side effects:** (A-PCB-11) `library`: maps an unplated drill with default pad diameter to KiCad's stock MountingHole footprint for that drill and places it like `place_footprint`. `generated`: builds a footprint with one circular pad (NPTH or PTH) at the anchor, Reference above and Value below, attributes exclude-from-BOM and exclude-from-position-files, and no library link. `auto`: `library` when the drill has a stock footprint, the library resolves, `plated` is false and `pad_diameter` is default; otherwise `generated`.
- **Errors:** `invalid_argument` (`pad_diameter` < `drill`; `geometry: library` with a drill that has no stock footprint, listing the supported drills); `not_found` (`geometry: library` or `footprint` given but the library does not resolve); `conflict` (`reason: reference_exists`).
- **KiCad versions:** the stock name table is KiCad 10's MountingHole library; checked against the installed library at runtime.
- **Aliases:** none
- **Notes:** Stock library footprints and generated footprints are both supported, chosen automatically. A board cut-out is never drawn. Generated footprints carry no library link, so DRC does not flag a library mismatch.
- **Scenarios:** SC-PCB-017

### `render_board`
- **Toolset:** `pcb_board` · **Access:** read · **Board access class:** `n/a`
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** A picture of the board for visual checks: a 2D plot of chosen layers or a 3D render from the top or bottom.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `view` | enum `2d` \| `3d_top` \| `3d_bottom` | no | `2d` | |
  | `layers` | string[] | no | `F.Cu, B.Cu, F.SilkS, B.SilkS, Edge.Cuts` | `2d` only; at least one (P10) |
  | `format` | enum `png` \| `svg` \| `jpg` | no | `png` | `svg` only for `2d` |
  | `width`, `height` | int | no | 1600, 1200 | pixel box, clamped to 100–4000; the image fits inside it with its aspect ratio kept |
  | `output` | string | no | | write to this file instead of returning inline; must not exist |
  | `board_source` | enum | no | `auto` | live renders a live snapshot (P6) |

- **Output:** inline: one MCP image content item (`image/png` or `image/jpeg`) or, for `svg`, the SVG text; plus `structuredContent` `{view, format, width, height (actual pixels), layers, output (path or null), source, source_evidence, warnings}`.
- **Side effects:** Runs `kicad-cli` (A-PCB-19) on the saved board or a private temporary snapshot; temporary files are removed. With `output`, writes that file.
- **Errors:** `external_tool_failed` (kicad-cli missing, failed, timed out, or produced no output; the message explains how to configure kicad-cli); `invalid_argument` (`svg` with a 3D view, layer errors); `conflict` (`output` exists); P6 refusals.
- **KiCad versions:** `2d` uses `kicad-cli pcb export svg`; 3D views use `kicad-cli pcb render` (KiCad 9+). KiCad 9+ requires a non-empty layer list for SVG export.
- **Aliases:** `get_board_2d_view`
- **Notes:** Both a 2D plot and a 3D view are offered. The default is the 2D plot (layer-selectable, closer to the tool name), and the aspect ratio is kept. Rasterising SVG uses an Apache-compatible renderer; if none is available the SVG is returned with a warning `raster_unavailable`.
- **Scenarios:** SC-PCB-052

---

## Toolset `pcb_footprints`

### `place_footprint`
- **Toolset:** `pcb_footprints` · **Access:** write-live · **Board access class:** `live_preferred`
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Place a library footprint on the board.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `footprint` | string | yes | | `Library:Footprint`, or a bare footprint name (resolved only if exactly one library has it) |
  | `reference` | string | yes | | must not already exist on the board |
  | `value` | string | no | library value | |
  | `x`, `y` | number | yes | | anchor, mm |
  | `rotation` | number | no | 0 | degrees |
  | `layer` | enum `F.Cu` \| `B.Cu` | no | `F.Cu` | back side = placed on the front, then flipped exactly as `flip_footprint` |
  | `locked` | bool | no | false | |
  | `allow_duplicate_reference` | bool | no | false | place it even when the board has a footprint with this reference, as KiCad allows for board-only parts (warning `duplicate_reference`); other tools then address it by `uuid` |
  | `expected_revision` | string | no | | |

- **Output:** `reference`, `uuid`, `footprint` (resolved `Library:Footprint`), `value`, `x`, `y`, `rotation`, `layer`, `pad_count` (all read back), plus P14 fields.
- **Side effects:** (A-PCB-10) Resolves the footprint through the project's footprint library table (beside the board), then the global table; reads the `.kicad_mod`; carries over pads, graphics, fields and their positions, 3D models and attributes; gives every object a fresh UUID. Live: one create (and, for `B.Cu`, KiCad's flip) in one commit. File: one write, with rotation applied as in A-PCB-09. The footprint has no schematic link (use `update_pcb_from_schematic` for linked parts).
- **Errors:** `not_found` (library or footprint; includes up to five suggestions from a case-insensitive substring search); `ambiguous_target` (bare name in several libraries; `candidates` list the ids); `conflict` (`reason: reference_exists`, unless `allow_duplicate_reference`); `invalid_argument` (layer not F.Cu/B.Cu; unreadable library file); `unsupported_capability` (`B.Cu` live on KiCad < 10.0.6); `plan_blocked` (`B.Cu` on the file path when the mirror rules refuse the footprint, A-PCB-09); write-gate errors.
- **KiCad versions:** library footprints newer than the board's file version are down-converted only where lossless; otherwise `unsupported_capability` naming the token.
- **Aliases:** `place_component`
- **Notes:** Back-side placement uses the real flip, and the stored rotation is read back. Duplicate references are refused. KiCad is never reverted and placeholders are never created. A bare footprint name that matches more than one library is an ambiguity error. The recorded library id cannot be overridden, which keeps boards consistent.
- **Scenarios:** SC-PCB-004, SC-PCB-028, SC-PCB-029, SC-PCB-030, SC-PCB-031, SC-PCB-065

### `move_footprint`
- **Toolset:** `pcb_footprints` · **Access:** write-live · **Board access class:** `live_preferred`
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Move one footprint to an absolute position, optionally setting its rotation.
- **Input:** `board` (req); `reference` or `uuid` (P11); `x`, `y` (number, req, mm); `rotation` (number, opt, absolute degrees); `expected_revision`.
- **Output:** `reference`, `uuid`, `x`, `y`, `rotation`, `layer` (read back), plus P14 fields.
- **Side effects:** Live: one footprint update in one commit (P12 representability check first). File: rewrites the footprint's position; when `rotation` is absent the existing angle text is kept byte-for-byte; footprint-owned zones (stored in board coordinates) are translated with it (A-PCB-09). Attached tracks are not dragged.
- **Errors:** `not_found`; `ambiguous_target`; `plan_blocked` (`locked_item`; `api_unrepresentable_footprint`); `unsafe_file_fallback`; `conflict`; `readback_mismatch`.
- **Aliases:** `move_component`
- **Notes:** Move never changes the side; flips go through `flip_footprint` or `set_footprint_placements`. Unrepresentable IPC footprint rewrites are refused (P12).
- **Scenarios:** SC-PCB-003, SC-PCB-008, SC-PCB-032, SC-PCB-066, SC-PCB-067

### `rotate_footprint`
- **Toolset:** `pcb_footprints` · **Access:** write-live · **Board access class:** `live_preferred`
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Set one footprint's absolute rotation about its anchor.
- **Input:** `board` (req); `reference` or `uuid`; `rotation` (number, req, degrees, absolute); `expected_revision`.
- **Output:** `reference`, `uuid`, `rotation` (as stored: normalised to (−180, 180]), `x`, `y`, plus P14 fields.
- **Side effects:** Live: one update. File (A-PCB-09): root angle written normalised; the change in angle is added to every pad, field and text angle (child angles not normalised); text that would read upside down is turned by 180° as KiCad does; footprint-owned zones are rotated about the anchor.
- **Errors:** as `move_footprint`.
- **Aliases:** `rotate_component`
- **Notes:** `rotation` is required and always absolute.
- **Scenarios:** SC-PCB-032

### `flip_footprint`
- **Toolset:** `pcb_footprints` · **Access:** write-live · **Board access class:** `live_preferred`
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Put a footprint on the front or back side, mirrored about its own anchor.
- **Input:** `board` (req); `reference` or `uuid`; `layer` (enum `F.Cu` \| `B.Cu`, req); `expected_revision`.
- **Output:** `reference`, `uuid`, `previous_layer`, `layer`, `already_on_layer` (bool), `x`, `y`, `rotation`, `models[]` (3D-model entries after the flip: `{path, offset, rotation, scale}`), plus P14 fields (`changed: false` when already on the side).
- **Side effects:** Live: KiCad's native flip command (same as the editor's flip), one undo step; the anchor position is unchanged. File: mirror transform (A-PCB-09): root angle negated and normalised, every child's local Y negated, pad angles negated, text angles become 180° − angle with mirror toggled, arcs keep start/mid/end with Y negated and start/end swapped, front/back layer pairs swapped (including wildcard and per-pad lists), inner copper mapped to its mirror (`In<k>.Cu` ↔ `In<N−1−k>.Cu` for N inner layers).
- **Errors:** `unsupported_capability` (live KiCad < 10.0.6, `required_version: "10.0.6"`; no file fallback); `plan_blocked` on the file path when: the footprint uses inner copper the board lacks; the footprint has private layers; any geometry the mirror rules cannot transform exactly; `locked_item`; P11 errors; write-gate errors.
- **KiCad versions:** KiCad 9 live: always `unsupported_capability`.
- **Aliases:** `flip_component`
- **Notes:** Leaving a non-trivial 3D model offset untouched would misplace the model, so those flips are refused on the file path. Zero-offset models are left untouched.
- **Scenarios:** SC-PCB-034

### `set_footprint_placements`
- **Toolset:** `pcb_footprints` · **Access:** write-live · **Board access class:** `live_preferred`
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Set position, rotation and side of several footprints at once, all or nothing.
- **Input:** `board` (req); `items` (array, req, ≥ 1), each `{reference | uuid, x, y, rotation? (absolute degrees; default keep), layer? (F.Cu|B.Cu; default keep)}`; `dry_run` (bool, default false: validate and report the plan only); `expected_revision`.
- **Output:** `count`, `items[]` (each `{reference, uuid, x, y, rotation, layer, flipped}` as written or, on dry run, as planned), `dry_run`, plus P14 fields. Atomicity: `atomic`.
- **Side effects:** Live: one commit for the whole batch (flips use KiCad's flip inside the same commit). File: exactly one revision-checked write.
- **Errors:** `invalid_argument` (bad entry, with `field: items[<i>].<name>`; a footprint listed twice); `not_found` (every unknown reference listed; nothing written); `plan_blocked` (any locked footprint; any unrepresentable footprint; any file-path flip the mirror rules refuse); `unsupported_capability` (a flip live on KiCad < 10.0.6); write-gate errors.
- **Aliases:** `set_component_placements`, `batch_move_components`
- **Notes:** Kept as a separate batch tool because it is atomic. It applies live in one commit while KiCad holds the board. There is no option to leave edits unsaved in memory, since the server keeps no session.
- **Scenarios:** SC-PCB-008, SC-PCB-033

### `delete_footprint`
- **Toolset:** `pcb_footprints` · **Access:** write-live · **Board access class:** `live_preferred`
- **Annotations:** readOnlyHint false, destructiveHint true, idempotentHint false, openWorldHint false
- **Purpose:** Remove one footprint (and its pads, fields and graphics) from the board.
- **Input:** `board` (req); `reference` or `uuid`; `expected_revision`.
- **Output:** `deleted {reference, uuid, footprint, x, y, rotation, layer, symbol_path}` (pre-image), plus P14 fields.
- **Side effects:** One commit or file write. Tracks, vias and zones connected to its pads are left in place (they become unconnected copper that DRC will report). Group membership entries pointing at it are removed.
- **Errors:** `not_found` (also on a second delete); `ambiguous_target`; `plan_blocked` (`locked_item`); write-gate errors.
- **Aliases:** `delete_component`
- **Notes:** Both the live and file paths are supported via the gate.
- **Scenarios:** SC-PCB-035

### `edit_footprint`
- **Toolset:** `pcb_footprints` · **Access:** write-live · **Board access class:** `live_preferred`
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Change a placed footprint's reference, value, other fields or lock flag. (Swapping the footprint itself is `replace_footprint`; mounting attributes are `set_footprint_attributes`.)
- **Input:** `board` (req); `reference` or `uuid`; `new_reference` (string, opt; must be unique on the board); `value` (string, opt); `fields` (object, opt: field name → string to set or add, or `null` to remove; `Reference`, `Value` and `Footprint` cannot be set here); `locked` (bool, opt); `expected_revision`. At least one change is required.
- **Output:** `reference` (new), `uuid`, `value`, `footprint`, `fields {name: value}`, `locked`, `changed_fields[]`, plus P14 fields.
- **Side effects:** One commit or file write. A new field is created hidden on the Fab layer of the footprint's side, at the anchor. Renaming does not touch the schematic; the next `update_pcb_from_schematic` may rename it back unless the schematic is changed too (the response warns `reference_differs_from_schematic` when the footprint has a schematic link).
- **Errors:** `invalid_argument` (no change; empty `new_reference`; reserved field name); `conflict` (`reference_exists`); `plan_blocked` (`api_unrepresentable_footprint`); P11; write-gate errors.
- **Aliases:** `edit_component`
- **Notes:** The footprint swap is a separate tool. New references are checked for uniqueness. General fields and the lock flag can be edited.
- **Scenarios:** SC-PCB-036

### `set_footprint_attributes`
- **Toolset:** `pcb_footprints` · **Access:** write-live · **Board access class:** `live_preferred`
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Set mounting type and inclusion flags on one or more footprints.
- **Input:** `board` (req); `reference`, `uuid` or `references[]` (exactly one form); `mounting_type` (enum `smd` \| `through_hole` \| `unspecified`, opt); `exclude_from_pos_files`, `exclude_from_bom`, `board_only` (KiCad's "not in schematic"), `dnp`, `allow_missing_courtyard` (bools, opt); `expected_revision`. At least one attribute is required; omitted ones are unchanged.
- **Output:** `items[]` each `{reference, uuid, mounting_type, exclude_from_pos_files, exclude_from_bom, board_only, dnp, allow_missing_courtyard, changed}` (read back), plus P14 fields. Atomicity: `atomic`.
- **Side effects:** One commit or file write. `smd` and `through_hole` are mutually exclusive in KiCad; `unspecified` clears both.
- **Errors:** `invalid_argument`; `not_found` (all listed); `plan_blocked` (`api_unrepresentable_footprint`); write-gate errors.
- **Aliases:** `set_footprint_type`
- **Notes:** A failed live update never falls back to the file, which the next save could overwrite.
- **Scenarios:** SC-PCB-038

### `find_footprint`
- **Toolset:** `pcb_footprints` · **Access:** read · **Board access class:** `n/a`
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Find placed footprints by reference, value or library id.
- **Input:** `board` (req); `reference` (opt); `value` (opt); `footprint` (opt, library id or name); at least one criterion; `match` (enum `exact` \| `contains` \| `glob`, default `exact`; case-sensitive for `exact`, case-insensitive otherwise); `board_source` (default `auto`).
- **Output:** `match_count`, `matches[]` each `{reference, uuid, value, footprint, x, y, rotation, layer, locked}`, P6 fields. All criteria must match (AND).
- **Errors:** `invalid_argument` (no criteria); P6 refusals. No matches is a success with `match_count: 0`.
- **Aliases:** `find_component`
- **Notes:** Matching defaults to exact, so `R1` does not match `R10`. Substring and glob matching are explicit options.
- **Scenarios:** SC-PCB-040

### `list_footprints`
- **Toolset:** `pcb_footprints` · **Access:** read · **Board access class:** `n/a`
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** List every footprint, optionally filtered by side or region.
- **Input:** `board` (req); `layer` (`F.Cu`/`B.Cu`, opt); `region` (`{x1, y1, x2, y2}` mm, opt; corners in any order, inclusive; keeps footprints whose anchor is inside); `match_pad_centers` (bool, default false: with `region`, also keep a footprint if any pad centre is inside); `include_pads` (bool, default false); `board_source` (default `auto`).
- **Output:** `count`, `footprints[]` each `{reference, uuid, value, footprint, x, y, rotation, layer, locked, dnp, board_only, symbol_path (or null), bbox {x_min, y_min, x_max, y_max}, pads? [{number, net, x, y}] (natural order: 2 before 10)}`, sorted by reference in natural order. P6 fields.
- **Errors:** `invalid_argument` (malformed region, layer errors); P6 refusals.
- **Aliases:** `get_component_list`
- **Notes:** Both paths follow P6.
- **Scenarios:** SC-PCB-035, SC-PCB-041

### `get_footprint_properties`
- **Toolset:** `pcb_footprints` · **Access:** read · **Board access class:** `n/a`
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Full details of one placed footprint.
- **Input:** `board` (req); `reference` or `uuid`; `board_source` (default `auto`).
- **Output:** `reference`, `uuid`, `value`, `footprint`, `description`, `x`, `y`, `rotation`, `layer`, `locked`, `attributes {mounting_type, exclude_from_pos_files, exclude_from_bom, board_only, dnp, allow_missing_courtyard}`, `fields [{name, value, visible, layer, x, y, rotation}]`, `symbol_path`, `sheet_name`, `sheet_file`, `group` (`{uuid, name}` or null), `pad_count`, `model_count`, `bbox` (whole footprint), `courtyard_bbox` (front courtyard, else back, else null), P6 fields.
- **Errors:** `not_found`; `ambiguous_target`; P6 refusals.
- **Aliases:** `get_component_properties`
- **Notes:** One payload with the same fields for live and file. The live bbox comes from the live snapshot.
- **Scenarios:** SC-PCB-043

### `get_footprint_geometry`
- **Toolset:** `pcb_footprints` · **Access:** read · **Board access class:** `n/a`
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Separate board-space bounding boxes per geometry domain, for placement reasoning.
- **Input:** `board` (req); `reference`, `uuid` or `references[]` (opt; none = all footprints); `board_source` (default `auto`).
- **Output:** `count`, `geometries[]` each `{reference, uuid, value, footprint, x, y, rotation, layer, raw_bbox, body_bbox, body_source (fab | pads | raw), pads_bbox, courtyard_bbox, keepout_bbox, fab_bbox, silk_bbox, text_bbox}`; each box `{x_min, y_min, x_max, y_max, width, height}` or `null` (A-PCB-14). P6 fields.
- **Errors:** `not_found` (any requested reference); P6 refusals.
- **Aliases:** `get_component_geometry`
- **Scenarios:** SC-PCB-043

### `get_footprint_pads`
- **Toolset:** `pcb_footprints` · **Access:** read · **Board access class:** `n/a`
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Pad geometry and nets for one footprint, several, or the whole board.
- **Input:** `board` (req); `reference`, `uuid` or `references[]` (opt; none = all footprints); `board_source` (default `auto`).
- **Output:** `pad_count`, `pads[]` each `{reference, footprint_uuid, uuid, number, x, y (board space), rotation (effective), pad_type (smd | through_hole | npth | connector), shape (circle | rect | oval | trapezoid | roundrect | chamfered_rect | custom), size {x, y}, drill (null, or {x, y} for slots and round drills), layers[], copper_layers[] (per-layer copper shape and size where the padstack varies), net (name; "" when no net; null when the saved net entry is unreadable, which callers must treat as an error), bbox}`, `footprint_position {x, y}` when one footprint was requested. Pads sorted by reference then natural pad number. P6 fields.
- **Errors:** `not_found` (each unknown reference listed); `ambiguous_target`; P6 refusals.
- **KiCad versions:** net codes are not reported (KiCad 10 deprecated them over IPC and removed the net table from files).
- **Aliases:** `get_component_pads`, `get_pads`
- **Notes:** One call can query pads of several footprints.
- **Scenarios:** SC-PCB-042, SC-PCB-067

### `get_pad`
- **Toolset:** `pcb_footprints` · **Access:** read · **Board access class:** `n/a`
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** One pad by footprint and pad number (for routing).
- **Input:** `board` (req); `reference` or `uuid`; `pad` (string, req, e.g. `"1"`, `"A1"`); `board_source` (default `auto`).
- **Output:** `pad` (the first pad with that number, in the `get_footprint_pads` pad format), `same_number_count` (how many pads share the number, e.g. thermal pads), `pads[]` (all of them when more than one), P6 fields.
- **Errors:** `not_found` (footprint; or pad, listing the footprint's pad numbers); P6 refusals.
- **Aliases:** `get_pad_position`
- **Scenarios:** SC-PCB-042

### `get_net_pads`
- **Toolset:** `pcb_footprints` · **Access:** read · **Board access class:** `n/a`
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Every pad on a given net.
- **Input:** `board` (req); `net` (string, req, exact name); `board_source` (default `auto`).
- **Output:** `net`, `pad_count`, `pads[]` (the `get_footprint_pads` pad format), P6 fields. A net with no pads is a success with `pad_count: 0` and a warning `net_has_no_pads` when the name is not used anywhere on the board.
- **Errors:** `invalid_argument` (empty net); P6 refusals.
- **Aliases:** none
- **Notes:** Only net names are accepted; KiCad 10 has no stable net codes.
- **Scenarios:** SC-PCB-042

### `place_footprint_array`
- **Toolset:** `pcb_footprints` · **Access:** write-live · **Board access class:** `live_preferred`
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Place copies of one library footprint in a grid or on a circle.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `footprint` | string | yes | | as `place_footprint` |
  | `pattern` | enum `grid` \| `circular` | no | `grid` | |
  | `x`, `y` | number | yes | | grid: first element (row 0, column 0); circular: centre, mm |
  | `columns`, `rows` | int ≥ 1 | grid | `columns` req, `rows` 1 | |
  | `column_spacing`, `row_spacing` | number | grid | `column_spacing` req (≠ 0 when columns > 1), `row_spacing` 0 | mm; negative allowed |
  | `count` | int ≥ 1 | circular | | |
  | `radius` | number > 0 | circular | | mm |
  | `start_angle`, `angle_step` | number | no | 0, 360/`count` | degrees |
  | `rotate_with_angle` | bool | no | true | circular: each element's rotation = its angle + `rotation` |
  | `rotation` | number | no | 0 | degrees |
  | `layer` | enum `F.Cu` \| `B.Cu` | no | `F.Cu` | |
  | `reference_prefix` | string | no | `U` | |
  | `reference_start` | int ≥ 0 | no | lowest number such that every generated reference is free | |
  | `value` | string | no | library value | |
  | `expected_revision` | string | no | | |

- **Output:** `placed_count`, `footprints[]` each `{reference, uuid, x, y, rotation}`, plus P14 fields. Atomicity: `atomic`.
- **Side effects:** (A-PCB-21) Grid element (row r, column c) at (x + c·column_spacing, y + r·row_spacing), numbered row-major from `reference_start`. Circular element i at centre + radius·(cos, −sin)(start_angle + i·angle_step) (counter-clockwise on screen with +Y down). All elements in one commit or one file write.
- **Errors:** `invalid_argument`; `conflict` (`reference_exists`, listing every clash; nothing placed); `not_found` (footprint); `unsupported_capability` (`B.Cu` live < 10.0.6); write-gate errors.
- **Aliases:** `place_component_array`
- **Notes:** All-or-nothing, written immediately. The circular pattern is exposed.
- **Scenarios:** SC-PCB-044

### `align_footprints`
- **Toolset:** `pcb_footprints` · **Access:** write-live · **Board access class:** `live_preferred`
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Line footprints up on a common X or Y, optionally distributing them along the other axis.
- **Input:** `board` (req); `references` (string[], req, ≥ 2); `axis` (enum `x` \| `y`, req: the coordinate made equal; `y` = a horizontal row); `value` (number, opt, mm; default: the mean of the anchors, or `align_to`'s coordinate); `align_to` (reference, opt; mutually exclusive with `value`); `distribution` (enum `none` \| `equal` \| `spacing`, default `none`); `spacing` (number, mm; required for `spacing`); `expected_revision`.
- **Output:** `aligned_count`, `footprints[]` each `{reference, uuid, x, y}` (sorted along the distribution axis), plus P14 fields. Atomicity: `atomic`.
- **Side effects:** (A-PCB-21) Sets each anchor's `axis` coordinate. `equal` keeps the two extreme parts and spaces the inner ones evenly; `spacing` places parts at a fixed pitch from the first (in current order along the other axis). One commit or file write. Rotations unchanged.
- **Errors:** `invalid_argument` (< 2 references, `value` and `align_to` both given, missing `spacing`); `not_found`; `plan_blocked` (`locked_item`, any one refuses the call); write-gate errors.
- **Aliases:** `align_components`
- **Notes:** Alignment to a given coordinate and to the mean are both supported. Edge alignment is not offered; callers pass `value`.
- **Scenarios:** SC-PCB-045

### `duplicate_footprint`
- **Toolset:** `pcb_footprints` · **Access:** write-live · **Board access class:** `live_preferred`
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Copy a placed footprint one or more times.
- **Input:** `board` (req); `reference` or `uuid` (source); `count` (int ≥ 1, default 1); position: either `x`, `y` (absolute, only with `count` 1) or `offset {x, y}` (copy i at source + i·offset); exactly one form; `new_reference` (opt; name of the first copy; later copies and the default take the lowest free number with the source's letter prefix); `rotation` (opt, absolute degrees for every copy; default the source's); `expected_revision`.
- **Output:** `source`, `footprints[]` each `{reference, uuid, x, y, rotation, layer}`, plus P14 fields. Atomicity: `atomic`.
- **Side effects:** Copies keep the source's library id, value, fields, attributes, side, models and pad nets, get fresh UUIDs for the footprint and every child, and have **no schematic link**. A warning `copies_not_in_schematic` says a later sync with `delete_unused_footprints` would remove them. One commit or file write.
- **Errors:** `invalid_argument` (both or neither position forms; `x`/`y` with `count` > 1); `conflict` (`reference_exists` for `new_reference`); `not_found`; write-gate errors.
- **Aliases:** `duplicate_component`
- **Scenarios:** SC-PCB-046

### `replace_footprint`
- **Toolset:** `pcb_footprints` · **Access:** write-live · **Board access class:** `live_preferred`
- **Annotations:** readOnlyHint false, destructiveHint true, idempotentHint true, openWorldHint false
- **Purpose:** Exchange a placed footprint for a different library footprint (KiCad's "Change Footprint"), keeping its identity and placement.
- **Input:** `board` (req); `reference` or `uuid`; `footprint` (string, req; `Library:Footprint`, or a bare name resolved first in the current footprint's library, then uniquely across libraries); `value` (string, opt, new value); `allow_routed_pad_changes` (bool, default false); `dry_run` (bool, default false); `expected_revision`.
- **Output:** `reference`, `uuid` (and `uuid_changed` when KiCad did not accept the old KIID), `old_footprint`, `footprint`, `pad_map [{number, net, status: kept | new_unconnected | removed}]`, `routed_pad_issues []`, `dry_run`, plus P14 fields.
- **Side effects:** (A-PCB-15) Loads the new footprint and copies over: reference, value (or the new one), every user field with its placement, schematic link, attributes, lock flag, side (re-flipped to the back if needed), position and rotation. Pad nets are carried by pad number; new pads without a counterpart get no net. The old footprint is removed. Live: delete plus create in one commit. Tracks attached to removed or moved pads are left as they are.
- **Errors:** `not_found`; `ambiguous_target`; `plan_blocked` (`routed_pad_removed`, `routed_pad_moved`, `routed_pad_layers_lost` when a pad carrying a routed net disappears, moves or loses copper layers, unless `allow_routed_pad_changes`; `locked_item`); `unsupported_capability` (back-side footprint live < 10.0.6); write-gate errors.
- **Aliases:** `replace_component`
- **Notes:** Routed pads are checked, with the same refusals used for sync replacements. Bare footprint names are resolved as described.
- **Scenarios:** SC-PCB-037

### `group_footprints`
- **Toolset:** `pcb_footprints` · **Access:** write-live · **Board access class:** `live_preferred`
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Create a named KiCad group containing the given footprints.
- **Input:** `board` (req); `references` (string[], req, ≥ 1; duplicates collapsed, order kept); `name` (string, req, non-blank); `expected_revision`.
- **Output:** `group {uuid, name}`, `references[]`, plus P14 fields.
- **Side effects:** One commit or file write. A footprint can belong to only one group.
- **Errors:** `not_found` (`missing[]`); `conflict` (`reason: already_grouped`, naming each footprint and its group by name or UUID); `unsupported_capability` (KiCad holds the board but its API cannot create groups; no file fallback while it holds it); write-gate errors.
- **KiCad versions:** live group creation is capability-probed.
- **Aliases:** `group_components`
- **Scenarios:** SC-PCB-039

### `set_footprint_field_visibility`
- **Toolset:** `pcb_footprints` · **Access:** write-live · **Board access class:** `live_preferred`
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Show or hide a field (Reference, Value or any named field) on many footprints at once.
- **Input:** `board` (req); `field` (string, default `Reference`; `reference` and `value` accepted case-insensitively for the two built-in fields); `visible` (bool, default true); `references` (string[], opt; omitted = every footprint); `expected_revision`.
- **Output:** `field`, `visible`, `scope` (`all` or the list), `changed[]`, `changed_count`, `already[]`, `already_count`, `missing_field[]` (footprints without that field; skipped), `verified` (read-back confirmed), plus P14 fields. Atomicity: `atomic`.
- **Side effects:** One commit or file write.
- **Errors:** `not_found` (any unknown reference refuses the whole call); `plan_blocked` (`api_unrepresentable_footprint`); write-gate errors.
- **Aliases:** none
- **Notes:** Any field name is accepted, and the gate chooses the path.
- **Scenarios:** SC-PCB-047

### `set_footprint_field_position`
- **Toolset:** `pcb_footprints` · **Access:** write-live · **Board access class:** `live_preferred`
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Move or restyle one footprint field's text, or one of the footprint's own texts, without moving the footprint.
- **Input:** `board` (req); `reference` or `uuid`; exactly one of `field` (string; `Reference`, `Value` or a field name; `reference`/`ref`/`value`/`val` accepted case-insensitively), `user_text` (string, spec addition: the footprint's own text item, `fp_text user`, with this exact text; it must be the only one) or `user_text_uuid` (string, spec addition: that item by UUID, as `list_placed_footprint_graphics` lists it); `x`, `y` (number, opt, absolute board mm; both or neither); `rotation` (opt, absolute degrees); `layer` (opt; P10, must be a layer valid for footprint text); `visible` (bool, opt); `size` (opt, mm); `mirror` (bool, opt, spec addition: the text's mirror flag, `justify mirror`); `expected_revision`. At least one change.
- **Output:** `reference`, `field` (the field's name, or the user text's text), `user_text_uuid` (null for a field), `x`, `y`, `rotation`, `layer`, `visible`, `size`, `mirrored` (read back), plus P14 fields.
- **Side effects:** One commit or file write. Only the named footprint changes: a user text edited here differs from the library's on that instance alone. On the file path, the board position is converted to the footprint-local frame (inverse of the footprint's position and rotation).
- **Errors:** `invalid_argument` (only one of x/y; no change; layer errors; none or several of `field`, `user_text`, `user_text_uuid`); `not_found` (footprint, field or user text, with `available`); `ambiguous_target` (several user texts with that text; `candidates` give their UUIDs); `unsupported_capability` (`ipc_footprint_text_visibility`: hiding a user text while KiCad has the board open); write-gate errors.
- **Aliases:** `move_footprint_text`
- **Notes:** A lone x or y is refused, and there is no fallback to matching free text by content (it was ambiguous). The layer is validated.
- **Scenarios:** SC-PCB-048

### `update_footprints_from_library`
- **Toolset:** `pcb_footprints` · **Access:** write-live · **Board access class:** `live_preferred`
- **Annotations:** readOnlyHint false, destructiveHint true, idempotentHint true, openWorldHint false
- **Purpose:** KiCad's "Update Footprints from Library", as plan and apply.
- **Input:** `board` (req); `references` (string[], opt, exact allowlist); `library_ids` (string[], opt, exact `Library:Footprint` allowlist); `dry_run` (bool, default true); `expected_plan_revision` (required when `dry_run` is false); `allow_routed_pad_changes` (bool, default false).
- **Output:** `status` (`ready` | `noop` | `conflict` | `applied`), `plan_revision`, `coverage {transport: live | file, atomicity: single_commit | single_write, selected, changed, unchanged, skipped_unlinked, conflicts}` (each counter `{planned, applied}`), `changes[]` each `{reference, uuid, library_id, changed_domains[] (pads, graphics, models, description, attributes, clearances), pads_added[], pads_removed[], nets_dropped[]}`, `diagnostics[]` each `{code, reference?, library_id?, message}`, plus P14 fields on apply.
- **Side effects:** (A-PCB-16) Apply replaces library-owned content (pads, graphics, description and keywords, mounting type, clearance and mask/paste overrides, 3D models) and keeps instance-owned content (position, rotation, side, KIID, reference, value, user fields and their placement, lock flag, board-only/BOM/position/DNP flags, schematic link, pad nets by pad number). All in one commit or one write.
- **Errors / diagnostic codes:** `stale_target` (apply with a plan revision that no longer matches; diagnostic `stale_plan_revision`; nothing written); `plan_blocked` when `status` would be `conflict`. Diagnostics: `reference_not_found`, `duplicate_reference`, `unlinked_footprint` (skipped, counted), `invalid_library_id`, `footprint_library_resolution_failed`, `footprint_library_read_failed`, `unsupported_library_footprint`, `routed_pad_removed`, `routed_pad_moved`, `routed_pad_layers_lost`, `api_unrepresentable_footprint`, `locked_item` (a locked footprint is updated only if no pad or graphic geometry changes). Write-gate errors.
- **KiCad versions:** P12 representability applies on the live path.
- **Aliases:** none
- **Notes:** With the guarded gate a closed board can be updated safely, so the file path is allowed. Zones are tested per net when counting routed nets (A-PCB-15).
- **Scenarios:** SC-PCB-051

### `list_placed_footprint_graphics`
- **Toolset:** `pcb_footprints` · **Access:** read · **Board access class:** `n/a`
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** List the graphic items inside one placed footprint (silkscreen, fab, courtyard, user).
- **Input:** `board` (req); `reference` or `uuid`; `layer` (opt); `board_source` (default `auto`).
- **Output:** `reference`, `count`, `graphics[]` each `{uuid, kind (line | arc | circle | rect | poly | curve | text | textbox), layer, width, fill, points[] (footprint-local mm, first outline for polygons), start, end, mid, center, outline_count, hole_count, editable (true only for a polygon with one outline and no holes)}`, P6 fields.
- **Errors:** `not_found`; `ambiguous_target`; P6 refusals.
- **Aliases:** `list_board_footprint_graphics`
- **Scenarios:** SC-PCB-049

### `edit_placed_footprint_graphic`
- **Toolset:** `pcb_footprints` · **Access:** write-live · **Board access class:** `live_preferred`
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Replace the vertices of one polygon inside a placed footprint.
- **Input:** `board` (req); `reference` or `uuid`; `graphic_uuid` (req, from `list_placed_footprint_graphics`); `points` (array of `{x, y}`, req, ≥ 3, footprint-local mm); `expected_revision`.
- **Output:** `graphic_uuid`, `kind`, `points` (read back), plus P14 fields.
- **Side effects:** Only the vertices change; layer, width, fill and UUID are kept. One commit or file write.
- **Errors:** `invalid_argument` (< 3 points); `not_found`; `plan_blocked` (`not_editable_polygon`: not a polygon, several outlines, or holes; such items are never flattened; `locked_item`; `api_unrepresentable_footprint`); `readback_mismatch`; write-gate errors.
- **Aliases:** `edit_board_footprint_graphic`
- **Scenarios:** SC-PCB-049

### `set_placed_footprint_models`
- **Toolset:** `pcb_footprints` · **Access:** write-live · **Board access class:** `live_preferred`
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Inspect or edit the 3D-model entries of placed footprints.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `reference` / `uuid` / `references` | | yes | | one form; `references: ["*"]` = every footprint |
  | `mode` | enum `inspect` \| `append` \| `replace` \| `remove` \| `upsert` | yes | | `replace`/`remove` need a single footprint; `upsert` replaces an entry with the same model file name, else appends |
  | `model_index` | int ≥ 0 | replace, remove | | |
  | `expected_models_revision` | string | replace, remove, and append on a single footprint | | from the latest `inspect` |
  | `model` | object | append, replace, upsert | | `path` (req, stored verbatim; `${VAR}` allowed), `offset {x,y,z}` mm (default 0), `rotation {x,y,z}` deg (default 0), `scale {x,y,z}` (default 1; 0 refused), `visible` (default true), `opacity` 0..1 (default 1) |
  | `expected_revision` | string | no | | board revision |

- **Output:** `mode`, `items[]` each `{reference, uuid, models_revision (fresh), model_count, models[] (each with `index`), result: inspected | added | replaced | removed | unchanged}`, plus P14 fields for mutations.
- **Side effects:** One commit or file write for all affected footprints; other model entries are kept unchanged. Model files are not checked for existence (a warning `model_file_not_found` is added when a resolvable path does not exist).
- **Errors:** `stale_target` (models revision mismatch); `invalid_argument` (index out of range, empty path, opacity outside 0..1, zero scale, multi-footprint `replace`/`remove`); `not_found`; `plan_blocked` (`api_unrepresentable_footprint`); write-gate errors.
- **Aliases:** `add_component_3d_model`
- **Notes:** Indexed edits of one entry and adding a model to many footprints at once are both supported; index-based edits stay revision-guarded. Both the live and file paths are supported through the gate.
- **Scenarios:** SC-PCB-050

### `update_pcb_from_schematic`
- **Toolset:** `pcb_footprints` · **Access:** write-live · **Board access class:** `live_preferred`
- **Annotations:** readOnlyHint false, destructiveHint true, idempotentHint true, openWorldHint false
- **Purpose:** KiCad's "Update PCB from Schematic": bring footprints, references, values, fields, schematic links and pad nets in line with the saved schematic, as plan and apply. Can also create the board.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | root `.kicad_sch` (saved state is used) |
  | `board` | string | yes | | `.kicad_pcb` |
  | `dry_run` | bool | no | true | |
  | `expected_plan_revision` | string | apply | | from the dry run |
  | `create_board` | bool | no | false | if `board` does not exist, create an empty KiCad 10 board (title = board stem) and sync into it; the file is created only on apply |
  | `differing_footprints` | enum `keep` \| `replace` | no | `keep` | footprint id on the board differs from the schematic's |
  | `delete_unused_footprints` | bool | no | false | delete footprints no schematic symbol accounts for (see side effects) |
  | `update_fields` | bool | no | true | copy symbol fields to footprints |
  | `remove_extra_fields` | bool | no | false | remove footprint fields the symbol lacks |
  | `relink_by_reference` | bool | no | true | link unlinked footprints to the symbol with the same reference |
  | `allow_routed_pad_changes` | bool | no | false | permit replacements and deletions that orphan routed copper |
  | `skip_missing_footprints` | bool | no | false | a new part whose footprint no library has is skipped (informational `missing_footprint_skipped`, warning, counter `skipped_missing_footprint`) instead of a `footprint_library_*_failed` conflict, as KiCad's dialog does; a failed replacement still conflicts |

- **Output:** `status` (`ready` | `noop` | `conflict` | `applied`), `plan_revision`, `coverage {netlist_source: "kicad_cli", hierarchy_files[], transport: live | file, atomicity: single_commit | single_write}` with `{planned, applied}` counters for `footprints_added`, `footprints_updated`, `footprints_renamed`, `footprints_replaced`, `footprints_deleted`, `pads_reassigned`, `pads_cleared`, `nets_added`, `board_only_preserved`, `skipped_by_flag`, `unassigned_footprint`, `conflicts`; `changes[]` (`kind: add` with reference, value, footprint_id, symbol_path, dnp, pad_nets, position; `update` with uuid, the changed fields and the preserved position/rotation/layer/locked; `rename` with from/to; `replace` with old/new footprint id; `delete` with pre-image); `kept_footprints[]` (differing ids kept); `unassigned_footprints[]` (symbols with no footprint; never block); `unmatched_pads[]`; `diagnostics[]` each `{code, message, reference?, references?, footprint_id?}`; `board_created` (bool); plus P14 fields on apply.
- **Side effects:** (A-PCB-17) Netlist from `kicad-cli` on the saved root schematic. Board snapshot from the live board or the saved file per the gate. Matching by full symbol path, then by reference for unlinked footprints. Matched footprints keep position, rotation, side, lock flag, routing and artwork. New footprints are placed in a staging column 10 mm right of the board's content box, 10 mm apart. Board-only footprints are preserved. Apply re-plans and refuses unless the revision matches; live apply sends all changes in one commit (in chunks of at most 32 footprints) and reads back; file apply is one atomic write (a created board is written with no-replace semantics). The board is not saved by a live apply.
- **Errors:** `not_found` (schematic; board when `create_board` is false); `external_tool_failed` (kicad-cli netlist export); `stale_target` (`stale_plan_revision`); `plan_blocked` (apply while `status` is `conflict`, listing diagnostics); `outcome_uncertain` (P8, with the recovery window); write-gate errors. Diagnostic codes making `status: conflict`: `duplicate_reference_schematic`, `duplicate_reference_board`, `duplicate_symbol_path`, `on_board_exclusion_conflict` (an exclude-from-board symbol still has a footprint), `footprint_library_resolution_failed`, `footprint_library_read_failed`, `unsupported_library_footprint`, `footprint_pad_missing` (library footprint lacks a pad the netlist connects), `routed_pad_net_change`, `routed_pad_removed`, `routed_pad_moved`, `routed_pad_layers_lost`, `reference_rename_collision`, `reference_identity_conflict`, `reference_only_match_ambiguous`, `locked_item` (a deletion or replacement of a locked footprint), `api_unrepresentable_footprint`, `board_readback_differs` (apply only). Informational codes: `footprint_id_changed` (kept), `unlinked_footprint_linked`, `virtual_symbol_skipped`, `excluded_from_board`.
- **KiCad versions:** the netlist needs kicad-cli 9+; KiCad 9 boards get new nets in their net table.
- **Aliases:** `sync_schematic_to_board`, `create_board_from_schematic`
- **Notes:** Both the live and file paths are supported through the gate, always with plan/apply. There is no geometric net tracer fallback: without kicad-cli the tool fails. New parts are staged in a column rather than stacked at the origin. Creating a board from a schematic uses `create_board`, which never overwrites (deleting a board is the user's decision); nothing is left on disk if the sync fails. A footprint whose reference changed in the schematic is renamed (KiCad's behaviour), unless the new reference is held by another footprint (`reference_rename_collision`).
- **Scenarios:** SC-PCB-053, SC-PCB-054, SC-PCB-055, SC-PCB-056, SC-PCB-057, SC-PCB-058, SC-PCB-059, SC-PCB-060, SC-PCB-061, SC-PCB-065

### `backannotate_footprints`
- **Toolset:** `pcb_footprints` · **Access:** write-file · **Board access class:** `n/a` (reads the board per P6; writes schematic files)
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Copy the board's footprint assignments back into the schematic symbols' `Footprint` fields, matched by reference.
- **Input:** `board` (req); `schematic` (opt; root sheet; default `<board stem>.kicad_sch` beside the board); `references` (string[], opt; default all); `add_missing` (bool, default true: add a hidden `Footprint` field where a symbol has none); `board_source` (default `auto`); `dry_run` (bool, default true); `expected_plan_revision` (required when `dry_run` is false).
- **Output:** `status` (`ready` | `noop` | `conflict` | `applied`), `plan_revision`, `board_footprint_count`, `sheets_scanned`, `changes[]` each `{sheet, reference, references, from, to, action: added | updated}`, `skipped[]` each `{reference, reason: virtual | unannotated | not_on_board | no_field, sheet}`, `conflicts[]` each `{references, footprints, reason: duplicate_board_reference | shared_symbol_differs, sheet}`, `not_in_schematic[]`, `updated_files[]` (on apply), `revision` per file, P6 fields for the board read.
- **Side effects:** (A-PCB-18) Plans every sheet of the hierarchy before writing any; writes all changed sheets as one multi-file transaction (02-behaviours). Only the field's value text changes; visibility, position, font and justification are kept. A new field takes the Value field's position (else Reference's) and is hidden. Every unit of a multi-unit symbol is updated. Conflicts are never written.
- **Errors:** `not_found` (board, schematic); `not_permitted` (`file_open_in_kicad`: a schematic is open in KiCad, i.e. its lock file exists); `conflict` (revision); `stale_target`; `invalid_argument` (board has no footprints).
- **Aliases:** none
- **Notes:** A root sheet is required (explicit or default), because scanning sibling sheets without the hierarchy can miss or misattribute instances. Plan/apply because it writes several schematic files.
- **Scenarios:** SC-PCB-062, SC-PCB-063, SC-PCB-064

---

## Inventory-derived additions

These entries close the gaps found by mapping the KiCad feature inventory (`docs/kicad-feature-inventory.md`) onto this catalogue. They add **21 tools** (19 in `pcb_board`, 2 in `pcb_footprints`) and new parameters on seven existing tools. Their scenarios are verified against kicad-cli and KiCad oracles.

| Toolset | New tools |
|---|---|
| `pcb_board` | 19 |
| `pcb_footprints` | 2 |

**Rules that apply to every entry below, in addition to §P:**

- **Files KiCad has open (owner ruling, DECISIONS.md).** No tool writes a board file that KiCad holds (lock file present, or the identity probe answers `holds_board`). For `live_preferred` tools the change goes through IPC when KiCad holds this exact board; when the board is locked or held but the needed IPC capability is missing, the call fails with `not_permitted` (`reason: file_open_in_kicad`, `path`, hint "Close <file> in KiCad and retry"). `file_only` tools refuse the same way whenever KiCad holds the board. There is no override. In the P5 gate table this replaces the `unsafe_file_fallback` rows for locked or held boards; the seen-live latch (P3) still refuses with `unsafe_file_fallback` (`board_previously_observed_live`) because that case is about a lost board, not an open one. "Write-gate errors" below means exactly this set plus `conflict` (revision) and `readback_mismatch`.
- **KiCad 10-only file features** (capability `fmt_*`). On a board saved in KiCad 9 format the call fails with `unsupported_capability` (`capability: fmt_…`, `required_version: "10"`) and writes nothing. Reads of such features on a KiCad 9 board return empty lists, never errors. On the live path the capability is the IPC object type (probed); a KiCad 9 editor gives the same `unsupported_capability`.
- **KiCad 11.** Unknown tokens are preserved on every rewrite. No new tool depends on an 11-only route.
- Lengths in mm, angles in degrees counter-clockwise, board coordinates (+Y down). Layer names per P10. Footprint selection per P11. Locked items per P9.

---

### `get_board_setup`
- **Toolset:** `pcb_board` · **Mode class:** read · **Access:** read · **Board access class:** `n/a`
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Read the board's design settings that are not rules or stackup rows: solder mask and paste, via tenting, zone hatch offsets, text and dimension defaults, board finish, arc approximation, teardrop defaults, page, title block and stored plot settings.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | `.kicad_pcb` |
  | `sections` | enum[] | no | all | `mask_paste`, `via_tenting`, `zone_hatch_offsets`, `text_defaults`, `dimension_defaults`, `finish`, `arc_approximation`, `teardrop_defaults`, `page`, `title_block`, `plot_settings` |
  | `board_source` | enum | no | `auto` | P6 |

- **Output:** one object per requested section, typed exactly as the `values` schema of `set_board_setup` (A-INV-PCB-04); `stored_in` per section (`board_setup` \| `project_file` \| `board_header`); `unavailable[]` (sections the file version cannot hold, with `required_version`); P6 fields. Lengths in mm.
- **Side effects:** none.
- **Errors:** `not_found` (board); `invalid_argument` (`reason: parse_failed`; unknown section); P6 refusals.
- **KiCad versions:** 9 and 10 by file (`setup` block of `.kicad_pcb`, board section of `.kicad_pro`). `zone_hatch_offsets` and `arc_approximation.stackup_height_in_lengths` are KiCad 10 (`fmt_zone_hatch_offsets`, `fmt_stackup_height_in_lengths`); on 9 files they are listed in `unavailable`. Live: title block via `ipc_title_block` and graphics defaults via `ipc_graphics_defaults` when probed; the rest from the saved file, listed in `sources`. 11: unknown setup tokens reported under `unrecognised[]`.
- **Covers:** F-PCB-SETUP-001, F-PCB-SETUP-004
- **Scenarios:** SC-INV-PCB-001

### `set_board_setup`
- **Toolset:** `pcb_board` · **Mode class:** write · **Access:** write-file · **Board access class:** `file_only` (section `title_block` is `live_preferred` through `ipc_title_block`)
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Change one section of the board's design settings (Board Setup pages other than layers, stackup rows, net classes and rules).
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `section` | enum | yes | | as `get_board_setup.sections` |
  | `values` | object | yes | | typed per section (oneOf), partial: omitted keys unchanged. See below |
  | `expected_revision` | string | no | | |

  Section schemas (all lengths mm):
  - `mask_paste`: `solder_mask_expansion`, `solder_mask_min_web`, `solder_mask_to_copper_clearance`, `allow_mask_bridges_in_footprints` (bool), `paste_clearance`, `paste_ratio` (−1…1, fraction).
  - `via_tenting`: `front`, `back` (bool).
  - `zone_hatch_offsets`: `{<layer>: {x, y}}` (KiCad 10).
  - `text_defaults`: `{silkscreen|copper|edge_cuts|courtyard|fab|other: {line_width, text_size_x, text_size_y, text_thickness, italic, keep_upright}}`.
  - `dimension_defaults`: `units` (`inches`\|`mils`\|`mm`\|`automatic`), `units_format` (`no_suffix`\|`bare_suffix`\|`wrap_suffix`), `precision` (0–5), `suppress_trailing_zeros`, `text_position` (`outside`\|`inline`), `keep_text_aligned`, `arrow_length`, `extension_offset`.
  - `finish`: `copper_finish` (string, e.g. `ENIG`, `HAL lead-free`, `None`), `plated_board_edge` (bool), `edge_connector` (`none`\|`yes`\|`bevelled`), `castellated_pads` (bool), `impedance_controlled` (bool), `dielectric_constraints` (bool).
  - `arc_approximation`: `max_error`, `allow_fillets_outside_zones` (bool), `min_thermal_spokes` (int ≥ 1), `stackup_height_in_lengths` (bool, KiCad 10).
  - `teardrop_defaults`: `{round_shapes|rect_shapes|track_to_track: {enabled, best_length_ratio, max_length, best_width_ratio, max_width, curve_points (0 = straight), prefer_zone_connection, allow_two_segments, on_pads_in_zones}}`.
  - `page`: `paper` (`A5`…`A0`, `A`…`E`, `USLetter`, `USLegal`, `USLedger`, `User`), `portrait`, `width`, `height` (User only).
  - `title_block`: `title`, `date`, `revision`, `company`, `comments` (string[1..9]).
  - `plot_settings`: `layers` (string[]), `output_directory`, `plot_frame_ref`, `sketch_pads_on_fab`, `subtract_mask_from_silk`, `use_gerber_x2`, `use_gerber_attributes`, `use_gerber_netlist_attributes`, `include_gerber_netlist_info`, `disable_aperture_macros`, `use_aux_origin`, `gerber_precision` (5\|6), `dxf_units`, `svg_precision`, `mirror`, `negative` (the stored plot parameters `kicad-cli --board-plot-params` uses).

- **Output:** `section`, `values` (the whole section as written, read back), `stored_in`, plus P14 fields.
- **Side effects:** One atomic board write (or one `.kicad_pro` write for the parts KiCad stores there; never both in one call; A-INV-PCB-04 assigns each key to one file). `title_block` on a live board is one commit.
- **Errors:** `invalid_argument` (unknown key, out-of-range value, `paper: User` without size); `unsupported_capability` (KiCad 10-only key on a KiCad 9 board, `capability: fmt_zone_hatch_offsets` / `fmt_stackup_height_in_lengths`, `required_version: "10"`); `not_permitted` (`file_open_in_kicad`; title block with no `ipc_title_block` while KiCad holds the board); write-gate errors.
- **KiCad versions:** file route on 9 and 10. Live: `title_block` via `ipc_title_block` (set needs KiCad 10; KiCad 9 live → `not_permitted`, close the board). 11: if the probe finds `ipc_board_design_settings`/`ipc_plot_settings`, those sections may become `live_preferred`; until then file only.
- **Covers:** F-PCB-STACK-002, F-PCB-SETUP-001, F-PCB-SETUP-002, F-PCB-SETUP-003, F-PCB-SETUP-004, F-PCB-SETUP-008, F-PCB-RULE-003, F-PCB-TEAR-001, F-FAB-GBR-004 (stored plot settings)
- **Scenarios:** SC-INV-PCB-001, SC-INV-PCB-002, SC-INV-PCB-003

### `set_board_layers`
- **Toolset:** `pcb_board` · **Mode class:** write · **Access:** write-live · **Board access class:** `live_preferred`
- **Annotations:** readOnlyHint false, destructiveHint true, idempotentHint true, openWorldHint false
- **Purpose:** Configure the board's layer set in one step: copper layer count, optional technical and user layers, user names and copper layer types (KiCad's Board Setup › Board Editor Layers).
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `copper_count` | int | no | | even, 2–32 |
  | `enable` | string[] | no | | optional layers to enable (`F.Adhes`, `User.3`, …) |
  | `disable` | string[] | no | | layers to disable; copper layers only through `copper_count` |
  | `rename` | object | no | | `{<canonical layer>: <user name>}`; `""` clears |
  | `types` | object | no | | `{<copper layer>: signal \| power \| mixed \| jumper}` |
  | `user_layer_count` | int | no | | number of `User.n` layers (0–45) |
  | `paired_user_layers` | object[] | no | | `[{front, back}]` front/back paired user layers (KiCad 10, `fmt_paired_user_layers`) |
  | `off_board_user_layers` | object[] | no | | `[{layer, side: front \| back}]` (KiCad 10, `fmt_off_board_layers`) |
  | `delete_items` | bool | no | false | allow disabling layers that still carry items; they are deleted |
  | `dry_run` | bool | no | true | |
  | `expected_plan_revision` | string | apply | | |
  | `expected_revision` | string | no | | |

- **Output:** `plan` (`layers_added[]`, `layers_removed[]`, `renamed[]`, `retyped[]`, `items_to_delete {<layer>: count}`, `stackup_rows_added[]`, `stackup_rows_removed[]`), `plan_revision`; on apply also `layers[]` (read back, as `get_layer_list`) and P14 fields.
- **Side effects:** One atomic board write, or one live change when KiCad holds the board (below). Copper count changes renumber nothing (layer identity is by canonical name) but add or remove inner copper layers and the matching stackup rows (default dielectric 0.1 mm FR4, εr 4.5, copper 0.035 mm; OQ-41, A-INV-PCB-05). Disabling a layer with items is refused unless `delete_items`.
- **Errors:** `invalid_argument` (odd or out-of-range `copper_count`, unknown layer, `type` on a non-copper layer, `jumper` type on an outer layer); `plan_blocked` (`layer_has_items` with counts per layer; `locked_item` among items to delete); `unsupported_capability` (`jumper` type, paired or off-board user layers on a KiCad 9 board, `capability: fmt_layer_type_jumper` / `fmt_paired_user_layers` / `fmt_off_board_layers`, `required_version: "10"`); `stale_target`; `unsupported_capability` (`capability: ipc_board_layers`, `reason: board_open_in_kicad`, see below); write-gate errors.
- **Open in KiCad:** only additions go live, through `SetEnabledLayers` like `add_layer`: raising `copper_count` on a board without a stackup section, `enable` and a larger `user_layer_count`. Removing layers, `rename`, `types`, paired or off-board user layers and new stackup rows are refused with `unsupported_capability`, because the API cannot make them and its layer removal deletes items with no undo. The dry run gives the same refusal. A live apply warns `layer_change_not_undoable`.
- **KiCad versions:** file route on 9 and 10 (layer table and stackup in the `.kicad_pcb`). Live additions need `SetEnabledLayers` (KiCad 9.0.5+). Stackup rows cannot be written over IPC in 9 or 10; 11: re-probe for a stackup writer.
- **Covers:** F-PCB-LAYER-001, F-PCB-LAYER-002, F-PCB-LAYER-003, F-PCB-LAYER-004
- **Notes:** `add_layer` stays as the one-layer convenience; both share A-INV-PCB-05.
- **Scenarios:** SC-INV-PCB-004, SC-INV-PCB-005

### `swap_board_layers`
- **Toolset:** `pcb_board` · **Mode class:** write · **Access:** write-live · **Board access class:** `live_preferred`
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Move every item on some layers to other layers in one step (KiCad's Swap Layers), for example exchanging `In1.Cu` and `In2.Cu`.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `map` | object | yes | | `{<from layer>: <to layer>}`; a pair listed both ways is a swap; targets must be enabled and of the same class (copper↔copper, non-copper↔non-copper) |
  | `kinds` | enum[] | no | all | `tracks`, `arcs`, `vias`, `zones`, `graphics`, `text`, `dimensions`, `footprint_items` (footprint children such as silk), `footprints` (flips side when mapping `F.Cu`↔`B.Cu`) |
  | `include_locked` | bool | no | false | locked items are otherwise reported and left |
  | `dry_run` | bool | no | true | |
  | `expected_plan_revision` | string | apply | | |
  | `expected_revision` | string | no | | |

- **Output:** `plan {moves: {<from>→<to>: count by kind}, skipped_locked[], blind_vias_affected[]}`, `plan_revision`; on apply P14 fields.
- **Side effects:** One commit or one atomic write. Blind/buried via spans are remapped by their end layers; a via whose new span would be invalid is reported and blocks apply.
- **Errors:** `invalid_argument` (unknown or disabled layer, class mismatch, a target used twice); `plan_blocked` (`invalid_via_span`; `locked_item` when `include_locked` is true and a footprint is locked); `stale_target`; write-gate errors.
- **KiCad versions:** 9 and 10 alike (file: layer tokens; live: update items in one commit). Live zone layer change needs the probed zone update capability, else `not_permitted` (close the board).
- **Covers:** F-PCB-LAYER-005
- **Scenarios:** SC-INV-PCB-006

### `add_board_graphic`
- **Toolset:** `pcb_board` · **Mode class:** write · **Access:** write-live · **Board access class:** `live_preferred`
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Draw a board-level graphic shape on any layer: line, arc, rectangle (optionally rounded), circle, polygon, Bézier, or a KiCad 10 point.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `kind` | enum `line` \| `arc` \| `rectangle` \| `circle` \| `polygon` \| `bezier` \| `point` | yes | | |
  | `start`, `end` | {x, y} | line, rectangle | | mm |
  | `mid` | {x, y} | arc | | arc through `start`, `mid`, `end` |
  | `center`, `radius` | {x, y}, number > 0 | circle | | |
  | `points` | {x, y}[] | polygon (≥ 3), bezier (exactly 4) | | |
  | `position` | {x, y} | point | | |
  | `size` | number > 0 | no | 1.0 | point marker size |
  | `layer` | string | yes | | P10; `Edge.Cuts` only with `allow_edge_cuts` (outline tools are preferred) |
  | `width` | number ≥ 0 | no | layer class default (`get_board_setup.text_defaults`) | stroke; 0 allowed only for filled shapes |
  | `stroke_style` | enum `solid` \| `dash` \| `dot` \| `dash_dot` \| `dash_dot_dot` | no | `solid` | |
  | `fill` | enum `none` \| `solid` \| `hatch` | no | `none` | closed shapes only; `hatch` KiCad 10 (`fmt_hatched_shape`) |
  | `corner_radius` | number ≥ 0 | no | 0 | rectangles; > 0 needs KiCad 10 (`fmt_rounded_rect`) |
  | `solder_mask_margin` | number | no | | copper or mask layers: adds the shape's own mask opening |
  | `net` | string | no | | copper layers only; the shape joins the net |
  | `locked` | bool | no | false | |
  | `allow_edge_cuts` | bool | no | false | |
  | `expected_revision` | string | no | | |

- **Output:** `uuid`, `kind`, normalised geometry (read back), `layer`, `width`, `fill`, `net`, `locked`, plus P14 fields.
- **Side effects:** One commit or file write.
- **Errors:** `invalid_argument` (missing geometry for the kind, degenerate shape, collinear arc points, `net` on a non-copper layer, `width` 0 with `fill: none`, layer errors per P10, `Edge.Cuts` without `allow_edge_cuts`); `unsupported_capability` (`point`, `hatch` or `corner_radius` > 0 on a KiCad 9 board or live KiCad 9: `capability: fmt_point` / `fmt_hatched_shape` / `fmt_rounded_rect`, `required_version: "10"`); write-gate errors.
- **KiCad versions:** file route 9 and 10. Live: `BoardGraphicShape` create (9+); points via the KiCad 10 point object type (`ipc_point`); rounded rectangles via the 10 shape field. Béziers are drawable on 9 and 10 (the inventory marks the bezier tool GUI as 9; the file object remains valid in 10). 11: ellipses and line endings are watchlist items, not offered.
- **Covers:** F-PCB-GFX-001, F-PCB-GFX-002, F-PCB-GFX-003, F-PCB-GFX-004, F-PCB-UI-010
- **Scenarios:** SC-INV-PCB-007, SC-INV-PCB-008

### `transform_board_shapes`
- **Toolset:** `pcb_board` · **Mode class:** write · **Access:** write-live · **Board access class:** `live_preferred`
- **Annotations:** readOnlyHint false, destructiveHint true, idempotentHint false, openWorldHint false
- **Purpose:** KiCad's shape modification and "create from selection" operations on board graphics and zones: fillet, chamfer, dogbone, extend, boolean merge/subtract/intersect, simplify, heal gaps, offset, convert between shapes, zones, rule areas and tracks, and zone cut-outs and duplicates.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `items` | string[] | yes | | UUIDs of graphics and/or zones (order matters for `subtract`: first is the subject) |
  | `operation` | enum | yes | | `fillet`, `chamfer`, `dogbone`, `extend_to_meet`, `merge`, `subtract`, `intersect`, `simplify`, `heal`, `offset`, `convert`, `add_cutout`, `duplicate_to_layer`, `merge_zones`, `add_similar_zone` |
  | `radius` | number > 0 | fillet, dogbone | | mm |
  | `distance` | number | chamfer (> 0), offset (signed), heal (gap tolerance > 0) | | mm |
  | `tolerance` | number > 0 | simplify | 0.005 | max deviation, mm |
  | `convert_to` | enum `polygon` \| `zone` \| `rule_area` \| `lines` \| `tracks` \| `arc` | convert | | `zone`/`tracks` need `net` |
  | `net` | string | no | | for `convert_to: zone \| tracks`, `add_similar_zone` |
  | `layer` | string | duplicate_to_layer, convert | | target layer |
  | `outline` | {x, y}[] | add_cutout, add_similar_zone | | closed polygon, mm |
  | `keep_originals` | bool | no | false | for booleans and convert |
  | `dry_run` | bool | no | true | |
  | `expected_plan_revision` | string | apply | | |
  | `expected_revision` | string | no | | |

- **Output:** `plan {created[], modified[], deleted[], each {uuid?, kind, layer, vertex_count, area}}`, `warnings` (for example `fillet_radius_clamped` per corner), `plan_revision`; on apply the created/modified UUIDs and P14 fields.
- **Side effects:** One commit or atomic write. Geometry per A-INV-PCB-01 (polygon clipping with pyclipper, MIT; arcs flattened to `arc_approximation.max_error` only where a boolean requires polygons, otherwise arcs are kept as arcs). Edge.Cuts heals keep the outline closed and report the gaps closed.
- **Errors:** `invalid_argument` (operation not valid for the item kinds, e.g. `merge_zones` on graphics or zones on different nets/layers; missing parameter; empty result); `not_found` (UUIDs); `plan_blocked` (`locked_item`; `result_self_intersecting`); `stale_target`; write-gate errors.
- **KiCad versions:** 9 and 10 (pure geometry, then ordinary item create/update/delete). Dogbone and simplify are GUI actions in 9 and absent from 10's menus, but the resulting shapes are ordinary graphics on both. Live: item CRUD in one commit; zone outlines need the probed zone update capability.
- **Covers:** F-PCB-GFX-005, F-PCB-GFX-006, F-PCB-GFX-009, F-PCB-EDGE-002, F-PCB-ZONE-009
- **Scenarios:** SC-INV-PCB-009, SC-INV-PCB-010, SC-INV-PCB-011

### `import_graphics`
- **Toolset:** `pcb_board` · **Mode class:** write · **Access:** write-file (board target: write-live) · **Board access class:** `live_preferred` for a board target; schematic and footprint targets follow their file rules
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Import vector graphics from a DXF or SVG file as lines, arcs, circles and polygons into a board, a schematic sheet or a library footprint (KiCad's Import Graphics). Typical use: a mechanical outline on `Edge.Cuts` from a DXF.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `target` | string | yes | | `.kicad_pcb`, `.kicad_sch` or `.kicad_mod` path |
  | `source` | string | yes | | `.dxf` or `.svg` (allowed roots apply) |
  | `layer` | string | board, footprint | | P10; `Edge.Cuts` allowed |
  | `scale` | number > 0 | no | 1 | applied after unit conversion |
  | `dxf_units` | enum `mm` \| `cm` \| `inch` \| `mil` \| `auto` | no | `auto` | `auto` uses `$INSUNITS`, else mm |
  | `origin` | {x, y} | no | 0, 0 | where the source origin lands, mm |
  | `placement` | enum `origin` \| `fit_at` | no | `origin` | `fit_at` puts the source bbox top-left at `origin` |
  | `line_width` | number > 0 | no | 0.1 (board), 0.15 (schematic) | for entities without width |
  | `as` | enum `lines` \| `polygons` | no | `lines` | `polygons` closes and fills closed paths |
  | `dxf_layers` | string[] | no | all | DXF layers to import |
  | `group` | bool | no | true | board/schematic: put imported items in one new group (schematic groups need KiCad 10) |
  | `expected_revision` | string | no | | |

- **Output:** `counts {lines, arcs, circles, polygons, beziers}`, `skipped[] {entity, reason}` (text, images, unsupported entities, splines approximated), `bbox` (mm), `group_uuid`, `uuids[]`, plus P14 fields for a board target, `revision` for others.
- **Side effects:** One write (or commit). DXF via ezdxf (MIT); SVG through the same parser as `import_svg_logo`. Algorithm A-INV-PCB-02.
- **Errors:** `not_found` (source, target); `invalid_argument` (`reason: dxf_parse_error` / `svg_parse_error`, `no_drawable_entities`, layer errors, `layer` missing for board/footprint); `unsupported_capability` (`group: true` on a KiCad 9 schematic: `fmt_groups_sch`, `required_version: "10"`; the caller can retry with `group: false`); `not_permitted` (`file_open_in_kicad`: schematic or footprint file held by KiCad, or board held without IPC capability); write-gate errors.
- **KiCad versions:** file route 9 and 10 for all targets; live board via shape creation (9+). No kicad-cli involvement (KiCad's importer is GUI-only).
- **Covers:** F-PCB-GFX-008, F-SCH-GFX-007
- **Scenarios:** SC-INV-PCB-012, SC-INV-PCB-013

### `add_board_dimension`
- **Toolset:** `pcb_board` · **Mode class:** write · **Access:** write-live · **Board access class:** `live_preferred`
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Add a dimension (aligned, orthogonal, centre mark, radial or leader) with its display format.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `kind` | enum `aligned` \| `orthogonal` \| `center` \| `radial` \| `leader` | yes | | |
  | `start`, `end` | {x, y} | yes | | measured points (center: centre and a point on the mark; radial: centre and a point on the circle; leader: arrow tip and text anchor) |
  | `height` | number | aligned, orthogonal | 5 | offset of the dimension line from the measured points, signed, mm |
  | `orientation` | enum `horizontal` \| `vertical` | orthogonal | `horizontal` | |
  | `layer` | string | no | `Dwgs.User` | P10 |
  | `format` | object | no | board `dimension_defaults` | `{units, units_format, precision, suppress_trailing_zeros, prefix, suffix, override_text}` |
  | `text_position` | enum `outside` \| `inline` \| `manual` | no | default | `manual` needs `text_at {x, y}` |
  | `arrow_direction` | enum `outward` \| `inward` | no | `outward` | KiCad 9+ |
  | `arrow_length`, `extension_offset`, `line_width` | number | no | defaults | mm |
  | `text_size`, `text_thickness` | number | no | defaults | mm |
  | `leader_frame` | enum `none` \| `rect` \| `circle` \| `roundrect` | no | `none` | leader only |
  | `expected_revision` | string | no | | |

- **Output:** `uuid`, `kind`, `measured_value` (mm, as KiCad will display before formatting), `display_text` (formatted), geometry read back, plus P14 fields.
- **Side effects:** One commit or file write. Edits later go through `update_board_graphic` (dimensions are listed by `list_board_graphics`).
- **Errors:** `invalid_argument` (coincident points, missing `text_at`, layer errors); write-gate errors.
- **KiCad versions:** 9 and 10 (file dimension objects; live `Dimension` type, 9+). `arrow_direction` written only where the file version has it (9+).
- **Covers:** F-PCB-DIM-001, F-PCB-DIM-002
- **Scenarios:** SC-INV-PCB-014

### `add_board_barcode`
- **Toolset:** `pcb_board` · **Mode class:** write · **Access:** write-live · **Board access class:** `live_preferred`
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Place a native KiCad 10 barcode object (Code 39, Code 128, Data Matrix, QR, Micro QR) on a board layer.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `kind` | enum `code39` \| `code128` \| `datamatrix` \| `qr` \| `micro_qr` | yes | | |
  | `text` | string | yes | | may contain text variables (KiCad expands them) |
  | `x`, `y` | number | yes | | centre, mm |
  | `width`, `height` | number > 0 | no | 10, 10 (2D codes square: `height` ignored) | mm |
  | `layer` | string | no | `F.SilkS` | P10; copper and mask allowed |
  | `rotation` | number | no | 0 | |
  | `knockout` | bool | no | false | |
  | `error_correction` | enum `L` \| `M` \| `Q` \| `H` | no | `M` | QR / Micro QR |
  | `show_text` | bool | no | false | 1D codes: human-readable line |
  | `locked` | bool | no | false | |
  | `expected_revision` | string | no | | |

- **Output:** `uuid`, `kind`, `text`, geometry, `layer`, plus P14 fields; `warnings` `text_not_encodable` is an error instead (see below).
- **Side effects:** One commit or file write. KiCad renders the symbol from the text; OKM validates encodability only (Code 39 character set, Micro QR capacity; A-INV-LIB-02 shares the encoder used for capacity checks).
- **Errors:** `invalid_argument` (`reason: text_not_encodable`, capacity exceeded, layer errors); `unsupported_capability` (KiCad 9 board or live KiCad 9: `capability: fmt_barcode`, `required_version: "10"`; the caller may use `generate_footprint kind: qr_code` for a polygon QR on 9); write-gate errors.
- **KiCad versions:** 10 only (file barcode object; live `Barcode` IPC type, `ipc_barcode`). 9: `unsupported_capability` as above. 11: same object, unknown attributes preserved.
- **Covers:** F-PCB-TXT-005
- **Scenarios:** SC-INV-PCB-015, SC-INV-PCB-016

### `set_board_table`
- **Toolset:** `pcb_board` · **Mode class:** write · **Access:** write-live · **Board access class:** `live_preferred`
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Create, edit, delete or export a board table, either with caller content or generated from the board: stackup table, board characteristics table, or drill table.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `action` | enum `create` \| `edit` \| `delete` \| `export_csv` | yes | | |
  | `uuid` | string | edit, delete, export_csv | | |
  | `content` | enum `custom` \| `stackup` \| `board_characteristics` \| `drill_table` | create | `custom` | generated kinds read the board (A-INV-PCB-06) |
  | `cells` | string[][] | custom create; edit | | row-major; may contain text variables |
  | `origin` | {x, y} | create | | top-left, mm |
  | `layer` | string | no | `Cmts.User` | P10 |
  | `column_widths`, `row_heights` | number[] | no | auto | mm; auto sizes from text extents (approximate stroke-font metrics, A-INV-PCB-11) |
  | `merge` | {row, col, rows, cols}[] | no | | |
  | `text_size` | number | no | 1.5 | mm |
  | `border` | {external, header, width} | no | all on, 0.1 | |
  | `separators` | {rows, cols} | no | true, true | |
  | `header` | bool | no | true | first row is a header |
  | `units` | enum `mm` \| `mils` \| `inch` | no | `mm` | generated tables |
  | `output` | string | export_csv | | CSV path |
  | `expected_revision` | string | no | | |

- **Output:** `uuid`, `rows`, `cols`, `content`, `cells` (read back), `output` (export), plus P14 fields for mutations.
- **Side effects:** create/edit/delete: one commit or file write. `export_csv` writes only `output` (no board change; `changed: false`).
- **Errors:** `invalid_argument` (ragged `cells`, overlapping merges, `cells` with a generated `content`, missing `output`); `not_found` (`uuid`); `unsupported_capability` (KiCad 9 board for any table: `capability: fmt_pcb_table`, `required_version: "10"`; live KiCad 9 lacks the Table type); write-gate errors.
- **KiCad versions:** board tables are written as KiCad 10 table objects (`fmt_pcb_table`; the inventory lists tables as 9+ in the GUI, but OKM's version table records the first board version that serialises them; if the 9 format proves to hold them the gate relaxes; OQ in notes). Live via the `Table` type (10). Generated drill table replaces the KiCad 11 drill-chart object (watchlist) with a plain table on 9/10.
- **Covers:** F-PCB-TXT-004, F-PCB-STACK-003, F-FAB-DRL-006
- **Notes:** Open question: confirm whether KiCad 9's board format already serialises tables (inventory says 9+); adjust `fmt_pcb_table` accordingly.
- **Scenarios:** SC-INV-PCB-017, SC-INV-PCB-018

### `set_board_reference_image`
- **Toolset:** `pcb_board` · **Mode class:** write · **Access:** write-live · **Board access class:** `live_preferred`
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Place, adjust or delete a reference image on the board (a non-plotted bitmap used for tracing or alignment).
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `uuid` | string | no | | absent: create |
  | `image` | string | create | | PNG, JPEG or BMP path; stored embedded as PNG |
  | `x`, `y` | number | create | | reference point position, mm |
  | `layer` | string | no | `Dwgs.User` | P10 |
  | `scale` | number > 0 | no | 1 | relative to the image's own DPI (96 when absent) |
  | `opacity` | number 0–1 | no | 1 | |
  | `reference_point` | enum `center` \| `top_left` | no | `center` | |
  | `locked` | bool | no | false | |
  | `delete` | bool | no | false | |
  | `expected_revision` | string | no | | |

- **Output:** `uuid`, `size {width, height}` (mm on board), `position`, `layer`, `scale`, `opacity`, plus P14 fields.
- **Side effects:** One commit or file write. Images larger than 16 MiB decoded are refused.
- **Errors:** `not_found` (image, `uuid`); `invalid_argument` (`reason: image_decode_failed`, `image_too_large`, layer errors); write-gate errors.
- **KiCad versions:** 9 and 10 (file reference-image object; live `ReferenceImage` type where probed, `ipc_reference_image`). Pasting from the clipboard (GUI) is replaced by the file input.
- **Covers:** F-PCB-IMG-001, F-PCB-IMG-002
- **Scenarios:** SC-INV-PCB-019

### `measure_text`
- **Toolset:** `pcb_board` · **Mode class:** read · **Access:** read · **Board access class:** `n/a`
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** The bounding box of a text string as KiCad would draw it, and optionally its outline polygons, for fitting text before placing it.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `text` | string | yes | | text variables are not expanded |
  | `font` | string | no | KiCad stroke font | TTF family name |
  | `size` | number > 0 | no | 1.0 | glyph height, mm; also the width unless `glyph_width` is given |
  | `glyph_width` | number > 0 | no | `size` | glyph width, mm (spec addition), for glyphs narrower or wider than they are tall; KiCad's `(size height width)` |
  | `thickness` | number > 0 | no | `size`·0.15 | mm |
  | `bold`, `italic` | bool | no | false | |
  | `include_shapes` | bool | no | false | polygons (live only) |
  | `board` | string | no | | when given, the KiCad holding this board is asked; otherwise any reachable KiCad |
  | `allow_approximate` | bool | no | true | fall back to OKM's metrics when no KiCad answers |

- **Output:** `width`, `height` (mm), `bbox {x, y, width, height}` relative to the anchor, `shapes[]` (polygons in mm when requested), `source` (`live` \| `approximate`), `approximate` (bool).
- **Side effects:** none.
- **Errors:** `kicad_unavailable` (no KiCad and `allow_approximate: false`, or `include_shapes` without live); `unsupported_capability` (TTF font with approximation only: `capability: ipc_text_extents`).
- **KiCad versions:** live `ipc_text_extents` and `ipc_text_as_shapes` (9+). Without KiCad: stroke-font metrics only (A-INV-PCB-11), flagged approximate; TTF fonts need live KiCad.
- **Covers:** F-PCB-TXT-003, F-API-IPC-003 (text commands)
- **Scenarios:** SC-INV-PCB-020

### `set_board_view`
- **Toolset:** `pcb_board` · **Mode class:** write · **Access:** write-live (editor state) · **Board access class:** `live_only` for editor state; `layer_presets`, `viewports` and `layer_pair_presets` on a closed board edit the project-local `.kicad_prl`
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Change what the PCB editor shows: visible layers, active layer, flipped view, object opacity, net colour mode, ratsnest display, net highlighting, focus/zoom on items, layer presets, viewports, layer-pair presets, and refresh. Never changes design data.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `visible_layers` | string[] | no | | exact set |
  | `active_layer` | string | no | | as `set_active_layer` |
  | `flip_view` | bool | no | | |
  | `opacity` | object | no | | `{tracks, vias, pads, zones, images, filled_shapes}` 0–1 |
  | `net_color_mode` | enum `all` \| `ratsnest` \| `off` | no | | |
  | `ratsnest_display` | enum `all` \| `visible_layers` \| `none` | no | | |
  | `highlight_nets` | string[] | no | | `[]` clears |
  | `focus_items` | string[] | no | | UUIDs or footprint references; zoom to fit them |
  | `layer_presets` | {name, layers[]}[] | no | | upsert by name |
  | `viewports` | {name, x, y, width, height}[] | no | | upsert by name, mm |
  | `layer_pair_presets` | {top, bottom, enabled}[] | no | | routing layer pairs (F-PCB-RTR-006) |
  | `refresh` | bool | no | false | redraw the editor |

- **Output:** `applied[]` (field names applied live), `stored[]` (written to `.kicad_prl`), `unsupported[] {field, capability}` (skipped because KiCad lacks it), `source`.
- **Side effects:** Live: IPC view commands (no commit, no undo step, no design change). Closed board: atomic write of `.kicad_prl` for presets only; editor-only fields then give `kicad_unavailable`.
- **Errors:** `kicad_unavailable` / `wrong_document` (editor-state fields without a live board, per P5 `live_only` mapping); `invalid_argument` (layer errors, empty request); `not_permitted` (`file_open_in_kicad`: presets while KiCad holds the project but cannot set them live); `unsupported_capability` when every requested field is unsupported.
- **KiCad versions:** `visible_layers`, `active_layer`, appearance via `ipc_visible_layers`/`ipc_active_layer`/`ipc_board_editor_appearance` (9+, probed); `focus_items` via `ipc_focus_items` (11, capability-gated) else `ipc_run_action` zoom-to-selection after selecting (best effort, `warnings: run_action_unverified`); `highlight_nets` via `ipc_run_action` highlight (best effort); `refresh` via `ipc_refresh_editor` (9+). Presets in `.kicad_prl` (9 and 10 JSON).
- **Covers:** F-PCB-UI-001, F-PCB-UI-002, F-PCB-UI-003, F-PCB-UI-005, F-PCB-UI-008, F-PCB-UI-012, F-PCB-RTR-006
- **Scenarios:** SC-INV-PCB-021

### `search_board`
- **Toolset:** `pcb_board` · **Mode class:** read · **Access:** read · **Board access class:** `n/a`
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Find board items by text (references, values, fields, free text, net names) or by position (hit test), KiCad's Find tool and Search panel.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `query` | string | one of query/at | | |
  | `regex` | bool | no | false | Python `re`, full-match off (search) |
  | `match_case` | bool | no | false | |
  | `in` | enum[] | no | all | `references`, `values`, `fields`, `text`, `net_names`, `pad_numbers`, `group_names`, `zone_names` |
  | `at` | {x, y, layer?, radius?} | one of query/at | | hit test; radius default 0 (exact) |
  | `kinds` | enum[] | no | all | `footprint`, `pad`, `track`, `arc`, `via`, `zone`, `rule_area`, `graphic`, `text`, `dimension`, `group` |
  | `limit` | int | no | 200 | 1–5000 |
  | `board_source` | enum | no | `auto` | |

- **Output:** `matches[] {uuid, kind, reference?, matched_field?, text?, net?, layer(s), bbox, distance? (hit test, mm)}`, `total`, `truncated`, P6 fields. Hit-test results are sorted by distance, then by KiCad's selection priority (pads before tracks before zones).
- **Side effects:** none.
- **Errors:** `invalid_argument` (neither or both of `query`/`at`; bad regex); P6 refusals.
- **KiCad versions:** 9 and 10. Live hit test via `ipc_hit_test` (9+) on the candidates found from the snapshot; saved file via OKM geometry (A-INV-PCB-10).
- **Covers:** F-PCB-INSP-003, F-PCB-INSP-006
- **Scenarios:** SC-INV-PCB-022

### `get_board_statistics`
- **Toolset:** `pcb_board` · **Mode class:** read · **Access:** read · **Board access class:** `n/a`
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** KiCad's Board Statistics: counts of footprints, pads, vias and holes by type; board and copper areas; minimum track width, clearance-relevant sizes and drill sizes; and the drill table.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `exclude_footprints_without_pads` | bool | no | false | |
  | `subtract_holes_from_board` | bool | no | false | |
  | `subtract_holes_from_copper` | bool | no | false | |
  | `engine` | enum `auto` \| `kicad_cli` \| `okm` | no | `auto` | `auto`: kicad-cli when it has `pcb export stats`, else OKM |
  | `board_source` | enum | no | `auto` | live uses a snapshot file for kicad-cli |

- **Output:** `footprints {front_smd, front_tht, front_unspecified, back_smd, back_tht, back_unspecified, total}`, `pads {smd, tht, npth, connector, total}`, `vias {through, blind_buried, micro, total}`, `board {width, height, area}` (mm, mm²), `copper_area {<layer>: mm²}` (OKM engine computes from filled zones and copper items, union per layer), `min_track_width`, `min_via_diameter`, `min_drill`, `drill_table[] {diameter, shape round|slot, plated, count, layers}`, `engine` used, `kicad_cli_version`, P6 fields.
- **Side effects:** runs `kicad-cli pcb export stats --format json` on the saved board or a private snapshot when that engine is used.
- **Errors:** `external_tool_failed` (`engine: kicad_cli` and the run fails); `unsupported_capability` (`engine: kicad_cli` on a kicad-cli without the command: `capability: cli_pcb_export_stats`, `required_version: "10"`); P6 refusals.
- **KiCad versions:** 10: `kicad-cli pcb export stats` (`cli_pcb_export_stats`). 9: OKM engine (A-INV-PCB-03), `engine: okm`; copper areas are computed from the saved fills (stale fills give warning `zone_fills_may_be_stale` when the board revision is newer than the fill markers). Both engines agree within 0.01 mm² on fixtures (scenario).
- **Covers:** F-PCB-INSP-001
- **Scenarios:** SC-INV-PCB-023

### `delete_board_items`
- **Toolset:** `pcb_board` · **Mode class:** write · **Access:** write-live · **Board access class:** `live_preferred`
- **Annotations:** readOnlyHint false, destructiveHint true, idempotentHint true, openWorldHint false
- **Purpose:** KiCad's Global Deletions: remove every item of chosen kinds, optionally limited to layers, nets or a region.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `kinds` | enum[] | yes | | `tracks`, `arcs`, `vias`, `zones`, `zone_fills` (unfill only), `rule_areas`, `graphics`, `text`, `dimensions`, `footprints`, `drc_markers`, `teardrops`, `reference_images`, `tables`, `barcodes`, `points` |
  | `layers` | string[] | no | all | graphics, text, zones, tracks |
  | `nets` | string[] | no | | copper items only |
  | `region` | {x1, y1, x2, y2} | no | | items whose bbox lies fully inside |
  | `footprint_filter` | {front, back, board_only} | no | | footprints kind |
  | `include_locked` | bool | no | false | |
  | `include_edge_cuts` | bool | no | false | graphics on `Edge.Cuts` are skipped unless set |
  | `dry_run` | bool | no | true | |
  | `expected_plan_revision` | string | apply | | |
  | `expected_revision` | string | no | | |

- **Output:** `plan {counts by kind, skipped_locked[], uuids_sample[]}`, `plan_revision`; on apply `deleted {by kind}` and P14 fields.
- **Side effects:** One commit or atomic write (A-INV-PCB-09). Deleting footprints removes their pads; tracks left dangling are not removed (use `cleanup_tracks`).
- **Errors:** `invalid_argument` (empty `kinds`, `nets` with non-copper kinds only); `plan_blocked` (`locked_item` only when `include_locked` is true and P9 forbids, i.e. never silently); `stale_target`; write-gate errors.
- **KiCad versions:** 9 and 10. Live: get items + delete items in one commit (9+); `drc_markers` live via RunAction "clear markers" is not used — markers are file-only items, so live `drc_markers` is reported in `unsupported[]`. KiCad 10-only kinds (`barcodes`, `points`, `tables`) match nothing on 9 boards.
- **Covers:** F-PCB-PLACE-002
- **Scenarios:** SC-INV-PCB-024

### `copy_board_items`
- **Toolset:** `pcb_board` · **Mode class:** write · **Access:** write-live · **Board access class:** `live_preferred` (target board)
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Copy items within a board or from another board (KiCad's Copy with Reference / Paste Special, and Append Board), with an offset, optional rotation and a net mapping.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | target |
  | `source_board` | string | no | `board` | another `.kicad_pcb` appends from it (read per P6) |
  | `selection` | object | yes | | one of `{uuids}`, `{region: {x1,y1,x2,y2}, kinds?}`, `{references}` (footprints and their attached copper is not included), `{all: true}` |
  | `offset` | {x, y} | no | 0, 0 | mm |
  | `reference_point` | {x, y} | no | | with `place_at`, translate so this point lands on `place_at` |
  | `place_at` | {x, y} | no | | |
  | `rotation` | number | no | 0 | degrees about `reference_point` (or selection bbox centre) |
  | `net_map` | object | no | | `{<source net>: <target net>}`; unmapped nets keep their name |
  | `references` | enum `keep` \| `reset` \| `increment` | no | `increment` | footprint references in the copy (KiCad Paste Special); `keep` refuses duplicates inside one board |
  | `include_zones`, `include_groups` | bool | no | true, true | |
  | `dry_run` | bool | no | true | |
  | `expected_plan_revision` | string | apply | | |
  | `expected_revision` | string | no | | |

- **Output:** `plan {counts by kind, reference_renames[{from, to}], nets_created[], conflicts[]}`, `plan_revision`; on apply `uuid_map {source: new}`, P14 fields.
- **Side effects:** New UUIDs for every copy; footprints copied from another board lose their schematic link (`board_only` is not set; `update_pcb_from_schematic` may later re-link or delete them; warning `unlinked_copies`). One commit or atomic write. Live path uses KiCad's selection-to-string and parse-and-create commands where probed (`ipc_selection_string`, `ipc_parse_and_create`), else item CRUD.
- **Errors:** `not_found` (source board, UUIDs, references); `invalid_argument` (empty selection; `net_map` target equal for two different sources merging copper → `plan_blocked` instead); `plan_blocked` (`net_merge` when the mapping would join two nets on copper that touches; `duplicate_reference` with `references: keep`; `layer_missing_in_target` when the source uses layers the target lacks); `unsupported_capability` (source items newer than the target's file version, e.g. barcodes into a 9 board: `fmt_barcode`); `stale_target`; write-gate errors.
- **KiCad versions:** 9 and 10. File route rewrites S-expressions with remapped UUIDs and nets (A-INV-PCB-09). KiCad 9 target boards get new nets in their net table.
- **Covers:** F-PCB-GRP-006, F-PCB-IMP-005, F-API-IPC-004 (selection to string / parse and create)
- **Scenarios:** SC-INV-PCB-025, SC-INV-PCB-026

### `edit_board_group`
- **Toolset:** `pcb_board` · **Mode class:** write · **Access:** write-live · **Board access class:** `live_preferred`
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Manage board groups of any items: create, ungroup, add or remove members, rename, lock or unlock, and set a KiCad 10 design-block link.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `action` | enum `create` \| `ungroup` \| `add` \| `remove` \| `rename` \| `lock` \| `unlock` \| `set_design_block_link` | yes | | |
  | `group` | string | all but create | | group UUID or unique name |
  | `name` | string | create, rename | | |
  | `members` | string[] | create, add, remove | | UUIDs of any items, or footprint references |
  | `design_block` | string | set_design_block_link | | `<library>:<block>`; `""` clears |
  | `expected_revision` | string | no | | |

- **Output:** `group {uuid, name, locked, member_count, design_block}`, `members[] {uuid, kind, reference?}`, plus P14 fields.
- **Side effects:** One commit or file write. Nested groups are allowed (a member may be a group). An item belongs to at most one group; `create`/`add` with an already-grouped item is refused.
- **Errors:** `not_found`; `ambiguous_target` (group name used twice); `conflict` (`reason: already_grouped`); `invalid_argument` (empty members, cycle); `unsupported_capability` (`set_design_block_link` on a KiCad 9 board: `fmt_design_block_pcb`, `required_version: "10"`; live group creation without `ipc_groups`); `plan_blocked` (`api_unrepresentable_footprint` per P12 when a nested group must be sent live on a KiCad version that cannot); write-gate errors.
- **KiCad versions:** groups 9 and 10 by file; live via the `Group` type (`ipc_groups`, probed). Design-block links KiCad 10.
- **Covers:** F-PCB-GRP-001
- **Notes:** `group_footprints` remains the footprint-only shortcut (`action: create`).
- **Scenarios:** SC-INV-PCB-027

### `batch_edit_board_items`
- **Toolset:** `pcb_board` · **Mode class:** write · **Access:** write-live · **Board access class:** `live_preferred`
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** KiCad's Edit Track & Via Properties and bulk lock/unlock: change width, layer, via size or lock state of every item that matches a filter.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `filter` | object | yes | | `{kinds: [track, arc, via, zone, graphic, text, footprint], nets[], netclasses[], layers[], width {min, max}, via_diameter {min, max}, via_type, region, uuids[], locked}` (all conditions AND) |
  | `set` | object | yes | | `{width, layer, via_diameter, via_drill, via_type, use_netclass_values (bool: tracks/vias take their net class width/size), locked}` |
  | `dry_run` | bool | no | true | |
  | `expected_plan_revision` | string | apply | | |
  | `expected_revision` | string | no | | |

- **Output:** `plan {matched {by kind}, changes_sample[], skipped[] {uuid, reason}}`, `plan_revision`; on apply `changed_count` and P14 fields.
- **Side effects:** One commit or atomic write. Changing a track's layer does not add vias; endpoints that lose their connection are reported as `skipped` with `reason: would_disconnect` unless `set.layer` is absent.
- **Errors:** `invalid_argument` (empty `set`, a `set` key not applicable to any matched kind, layer errors); `plan_blocked` (`locked_item` for geometric changes to locked items; unlocking is always allowed); `stale_target`; write-gate errors.
- **KiCad versions:** 9 and 10 (file; live update items in one commit).
- **Covers:** F-PCB-TRK-008, F-PCB-GRP-002
- **Scenarios:** SC-INV-PCB-028

### `edit_placed_pad`
- **Toolset:** `pcb_footprints` · **Mode class:** write · **Access:** write-live · **Board access class:** `live_preferred`
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Edit one pad of a placed footprint: type, shape, size, padstack, hole, fabrication property, die length/delay, zone connection and thermal relief, local overrides, teardrops, KiCad 10 post-machining, unconnected-layer removal, net, or swap nets with another pad.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `reference` / `uuid` | string | yes (one) | | footprint (P11) |
  | `pad` | string | yes | | pad number; a number shared by several pads needs `pad_uuid` |
  | `pad_uuid` | string | no | | |
  | `type` | enum `smd` \| `pth` \| `npth` \| `connector` \| `aperture` | no | | `aperture` = paste/mask-only SMD pad |
  | `shape` | enum `circle` \| `oval` \| `rect` \| `roundrect` \| `chamfered_rect` \| `trapezoid` \| `custom` | no | | |
  | `size` | {x, y} | no | | mm |
  | `offset` | {x, y} | no | | shape offset from the hole, mm |
  | `rotation` | number | no | | relative to the footprint |
  | `roundrect_ratio` | number 0–0.5 | no | | |
  | `chamfer` | {ratio, corners[]} | no | | corners `top_left` … |
  | `trapezoid_delta` | {x, y} | no | | |
  | `custom_shape` | object | no | | `{anchor: circle \| rect, primitives: [{kind, geometry, width, fill}]}` |
  | `padstack` | object | no | | `{mode: normal \| front_inner_back \| custom, layers: {<layer or "inner">: {shape, size, offset, roundrect_ratio, …}}}` (A-INV-PCB-08) |
  | `hole` | object | no | | `{shape: circle \| oval, size {x, y}, plated}` |
  | `fabrication_property` | enum `none` \| `bga` \| `fiducial_local` \| `fiducial_global` \| `testpoint` \| `heatsink` \| `castellated` \| `pressfit` \| `mechanical` | no | | `pressfit`, `mechanical` KiCad 10 |
  | `die_length` | number ≥ 0 | no | | mm |
  | `die_delay` | number ≥ 0 | no | | ps (KiCad 10) |
  | `zone_connection` | enum `inherit` \| `solid` \| `thermal` \| `none` | no | | |
  | `thermal` | {gap, spoke_width, spoke_angle} | no | | mm, degrees |
  | `overrides` | {clearance, solder_mask_margin, paste_margin, paste_ratio} | no | | null clears |
  | `teardrop` | {enabled, best_length_ratio, max_length, best_width_ratio, max_width, curve_points, prefer_zone_connection, allow_two_segments} | no | | |
  | `post_machining` | {front, back: {mode: none \| counterbore \| countersink, diameter, depth?, angle?}} | no | | KiCad 10 (`fmt_via_post_machining`) |
  | `backdrill` | {side: top \| bottom \| both, must_cut_layer, diameter} | no | | KiCad 10 (`fmt_backdrill`) |
  | `unconnected_layer_removal` | enum `keep_all` \| `remove_except_start_end` \| `remove_all_unconnected` | no | | |
  | `net` | string | no | | `""` clears |
  | `swap_net_with` | string | no | | another pad number on the same footprint (pin swap; KiCad 10 back-annotation through `backannotate_footprints scope: all`) |
  | `allow_routed_change` | bool | no | false | permit net changes on pads with attached copper |
  | `expected_revision` | string | no | | |

- **Output:** the pad read back as `get_footprint_pads` reports it (plus the fields above), `swapped_with` when swapping, `routed_copper_affected[]`, plus P14 fields.
- **Side effects:** One commit or file write. A placed pad that differs from the library becomes a local modification (`update_footprints_from_library` would revert it; warning `pad_differs_from_library`).
- **Errors:** `not_found` (footprint, pad); `ambiguous_target` (pad number shared; candidates with `pad_uuid`); `invalid_argument` (shape parameters missing for the shape, hole on `smd`, hole larger than pad on `pth`, `swap_net_with` equal to `pad`); `plan_blocked` (`routed_pad_net_change` without `allow_routed_change`; `locked_item` for geometric edits on locked footprints; `api_unrepresentable_footprint` per P12); `unsupported_capability` (`post_machining`, `backdrill`, `die_delay`, `pressfit`/`mechanical` on a KiCad 9 board or live 9: `fmt_via_post_machining`, `fmt_backdrill`, `fmt_pad_die_delay`, `fmt_pad_fab_property_10`; `required_version: "10"`); write-gate errors.
- **KiCad versions:** 9 and 10 by file; live by whole-footprint update (P12) with `PadStack` (9+), `PadFabricationProperty` and `PadTeardropSettings` (10, probed). Swapping nets is a plain net edit on both pads in one commit.
- **Covers:** F-PCB-PAD-001…F-PCB-PAD-007, F-PCB-PAD-009, F-PCB-PAD-010, F-PCB-TEAR-002, F-PCB-VIA-006 (pads)
- **Scenarios:** SC-INV-PCB-029, SC-INV-PCB-030, SC-INV-PCB-031

### `reannotate_board`
- **Toolset:** `pcb_footprints` · **Mode class:** write · **Access:** write-live (board) and write-file (schematic) · **Board access class:** `live_preferred`
- **Annotations:** readOnlyHint false, destructiveHint true, idempotentHint true, openWorldHint false
- **Purpose:** KiCad's geographical re-annotation: renumber footprint references by position on the board, and write the same new references into the schematic so the two stay in sync.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `schematic` | string | no | `<board stem>.kicad_sch` | root sheet; required unless `board_only: true` |
  | `board_only` | bool | no | false | change the board only (leaves the schematic out of sync; warning) |
  | `direction` | enum | no | `top_to_bottom_left_to_right` | one of 8: `top_to_bottom_left_to_right`, `top_to_bottom_right_to_left`, `bottom_to_top_left_to_right`, `bottom_to_top_right_to_left`, `left_to_right_top_to_bottom`, `left_to_right_bottom_to_top`, `right_to_left_top_to_bottom`, `right_to_left_bottom_to_top` |
  | `scope` | enum `all` \| `front` \| `back` \| `references` | no | `all` | |
  | `references` | string[] | scope `references` | | |
  | `sort_by` | enum `footprint_position` \| `reference_text_position` | no | `footprint_position` | |
  | `grid` | number ≥ 0 | no | 1.27 | positions rounded to this grid before sorting (rows/columns tolerance), mm |
  | `front_start`, `back_start` | int ≥ 1 | no | 1, 1 | first number |
  | `back_start_after_front` | bool | no | false | back numbering continues after the highest front number (back_start ignored) |
  | `front_prefix`, `back_prefix` | string | no | "" | prefix added to references on that side |
  | `remove_prefixes` | bool | no | false | strip existing side prefixes first |
  | `exclude_locked` | bool | no | false | |
  | `exclude_prefixes` | string[] | no | | reference prefixes not renumbered (e.g. `TP`, `MH`) |
  | `dry_run` | bool | no | true | |
  | `expected_plan_revision` | string | apply | | |

- **Output:** `plan {renames[] {from, to, uuid, side, x, y}, unchanged[], excluded[], schematic_changes[] {sheet, symbol_path, from, to}}`, `plan_revision`; on apply `updated_files[]`, `revision` per file, P14 fields for the board.
- **Side effects:** (A-INV-PCB-07) Plans board and every schematic sheet before writing. Applies as one multi-file journal transaction: schematic sheets on disk (instance references per sheet path) and the board (live commit when KiCad holds it, otherwise file). If the live commit fails after the schematic write, the journal rolls the schematic back. Multi-unit symbols keep one reference across units.
- **Errors:** `not_found` (board, schematic, references); `plan_blocked` (`unlinked_footprint` (footprint with no symbol path, unless `board_only`), `board_schematic_out_of_sync` (references already differ between board and schematic: run `update_pcb_from_schematic` first), `reference_collision` with an excluded reference); `not_permitted` (`file_open_in_kicad`: a schematic sheet is open in KiCad — schematic has no IPC write on 9/10); `stale_target`; `outcome_uncertain`; write-gate errors.
- **KiCad versions:** 9 and 10 (file for schematic; board live or file). 11: if the probe finds `ipc_update_schematic_from_board`, the schematic half may go through IPC instead of being refused while open.
- **Covers:** F-PCB-XANN-003, F-SCH-ANN-006
- **Scenarios:** SC-INV-PCB-032, SC-INV-PCB-033

---

### Parameter extensions to existing tools

Each extension keeps the existing entry's contract and adds the rows below.

#### `add_board_text` (+kind, +textbox geometry, +font, +knockout)

| Field | Type | Req | Default | Notes |
|---|---|---|---|---|
| `kind` | enum `text` \| `textbox` | no | `text` | |
| `start`, `end` | {x, y} | textbox | | box corners, mm (`x`, `y` then not required) |
| `border` | {enabled, width, style} | no | off | textbox |
| `margins` | {left, top, right, bottom} | no | KiCad default | textbox, mm |
| `font` | string | no | KiCad stroke font | TTF family name; embedded fonts via `manage_embedded_files` |
| `knockout` | bool | no | false | text cut out of a filled rectangle on the layer |

- **Output additions:** `kind`, `font`, `knockout`, textbox geometry.
- **Errors added:** `invalid_argument` (`textbox` without `start`/`end`; `knockout` on a non-copper/non-silk/non-mask layer).
- **KiCad versions:** text boxes and knockout 9+ by file; live `BoardTextBox` (9+). TTF fonts 9+.
- **Covers:** F-PCB-TXT-001, F-PCB-TXT-002 · **Scenarios:** SC-INV-PCB-034

#### `move_footprint` (+relative moves)

| Field | Type | Req | Default | Notes |
|---|---|---|---|---|
| `dx`, `dy` | number | no | | relative move, mm; exclusive with `x`, `y` |
| `relative_to` | object | no | | `{reference}` or `{point: {x, y}}`; with `x`, `y` the target is that anchor plus (`x`, `y`) — KiCad's Position Relative To |

- `x`, `y` become required only when neither `dx`/`dy` nor `relative_to` is given.
- **Errors added:** `invalid_argument` (both absolute and relative forms; `relative_to` the footprint itself).
- **Covers:** F-PCB-FP-004 · **Scenarios:** SC-INV-PCB-035

#### `set_footprint_attributes` (+overrides, +variant, +jumpers)

| Field | Type | Req | Default | Notes |
|---|---|---|---|---|
| `overrides` | object | no | | `{clearance, solder_mask_margin, paste_margin, paste_ratio, zone_connection: inherit \| solid \| thermal \| none, thermal_gap, thermal_spoke_width}`; `null` value clears one |
| `variant` | string | no | | apply the inclusion flags (`dnp`, `exclude_from_bom`, `exclude_from_pos_files`) to this KiCad 10 variant only (`fmt_variants`) |
| `jumper_pad_groups` | string[][] | no | | groups of pad numbers internally connected (KiCad 10, `fmt_jumper_pins`) |
| `duplicate_pad_numbers_are_jumpers` | bool | no | | KiCad 10 |

- **Output additions:** `overrides`, `variant_state {variant, dnp, exclude_from_bom, exclude_from_pos_files}`, `jumper_pad_groups`.
- **Errors added:** `not_found` (`what: variant`); `unsupported_capability` (`variant` or jumper fields on a KiCad 9 board or live 9: `fmt_variants` / `fmt_jumper_pins`, `required_version: "10"`; live per-variant state needs `ipc_footprint_variant`).
- **KiCad versions:** overrides 9 and 10 (file; live `FootprintDesignRuleOverrides`). Variant state and jumper settings KiCad 10 (live `FootprintVariant`, `JumperSettings` types, probed).
- **Covers:** F-PCB-FP-009, F-PCB-FP-014, F-PCB-FP-015 · **Scenarios:** SC-INV-PCB-036, SC-INV-PCB-037

#### `get_footprint_pads` (+polygons, +layer presence)

| Field | Type | Req | Default | Notes |
|---|---|---|---|---|
| `include_polygons` | bool | no | false | each pad's copper outline per layer as a polygon (mm) |
| `layers` | string[] | no | | with `include_polygons` or `layer_presence`, limit to these layers |
| `layer_presence` | bool | no | false | per pad, which copper layers actually carry copper (after unconnected-layer removal) |

- **Output additions:** per pad `polygons {<layer>: [{x, y}]}`, `present_on[]`, `padstack_mode`, `fabrication_property`, `die_length`, `die_delay`.
- **KiCad versions:** live via `ipc_pad_polygon` and `ipc_padstack_presence` (9+); saved file computed by OKM (A-INV-PCB-08; arcs flattened at the board's `max_error`).
- **Covers:** F-PCB-PAD-008 · **Scenarios:** SC-INV-PCB-038

#### `render_board` (+3D camera and appearance, +highlight, +variant)

| Field | Type | Req | Default | Notes |
|---|---|---|---|---|
| `view` | enum adds `3d_front`, `3d_back`, `3d_left`, `3d_right`, `3d_custom` | no | | `3d_custom` uses `camera` |
| `camera` | object | no | | `{zoom (>0), pan {x, y}, rotate {x, y, z} (degrees), pivot {x, y, z} (mm), perspective (bool)}` |
| `quality` | enum `basic` \| `high` \| `user` | no | `basic` | |
| `preset` | string | no | | appearance preset name (`follow_plot_settings`, `follow_pcb_editor`, or a saved preset) |
| `use_board_stackup_colors` | bool | no | true | |
| `lights` | object | no | | `{top, bottom, side, camera: intensity 0–1, side_elevation (degrees)}` |
| `floor` | bool | no | false | |
| `background` | {top, bottom: color} \| `transparent` | no | | |
| `model_filters` | {dnp, tht, smd, not_in_pos, virtual} | no | all shown | |
| `highlight_nets` | string[] | no | | `2d` only: draw these nets' copper in a highlight colour over a dimmed plot (OKM post-processing of the SVG) |
| `variant` | string | no | | KiCad 10 variant (`cli_variant`) |

- **Errors added:** `unsupported_capability` (a render option the probed `kicad-cli pcb render` lacks, `capability: cli_render_<option>`; `variant` on kicad-cli 9 or a 9 board: `cli_variant`, `required_version: "10"`); `invalid_argument` (`camera` with a non-custom view; `highlight_nets` with a 3D view; unknown net).
- **KiCad versions:** 3D options via `kicad-cli pcb render` (9+; each flag probed). `highlight_nets` works on 9 and 10 (OKM recolouring of a per-net plot).
- **Covers:** F-PCB-3D-002, F-PCB-3D-003, F-PCB-3D-004, F-PCB-UI-005, F-PCB-VAR-002, F-FAB-PLOT-006 · **Scenarios:** SC-INV-PCB-039, SC-INV-PCB-040

#### `update_pcb_from_schematic` (+apply_groups, +variants, +netlist)

| Field | Type | Req | Default | Notes |
|---|---|---|---|---|
| `apply_groups` | bool | no | false | KiCad 10 "group footprints by symbol group": schematic groups become board groups with the same name and members (needs `fmt_groups_sch`) |
| `variants` | bool | no | true on KiCad 10 projects | transfer per-variant DNP / exclusion flags and field overrides to footprints (`fmt_variants`) |
| `netlist` | string | no | | legacy import: a `.net` (kicadsexpr) file used instead of exporting from `schematic`; `schematic` then optional; references matched by reference only |

- **Output additions:** `coverage` counters `groups_created`, `groups_updated`, `variant_states_updated`; `netlist_source: kicad_cli | netlist_file`.
- **Errors added:** `invalid_argument` (`netlist` not kicadsexpr, `reason: netlist_format`); `unsupported_capability` (`apply_groups`/`variants` explicitly true with a KiCad 9 schematic or board: `fmt_groups_sch` / `fmt_variants`, `required_version: "10"`; default `variants` is silently false on 9).
- **Covers:** F-SCH-XANN-001 (groups), F-SCH-XANN-003, F-PCB-XANN-002 (`netlist`, `variants`) · **Scenarios:** SC-INV-PCB-041, SC-INV-PCB-042

#### `backannotate_footprints` (+scope all)

| Field | Type | Req | Default | Notes |
|---|---|---|---|---|
| `scope` | enum `footprints` \| `all` | no | `footprints` | `all` = KiCad's Update Schematic from PCB |
| `include` | enum[] | no | all of: `references`, `values`, `fields`, `attributes`, `footprints`, `net_names`, `pin_swaps` | with `scope: all` |
| `match_by` | enum `symbol_path` \| `reference` | no | `symbol_path` | `scope: all` matches by the footprint's schematic link; reference matching only for `footprints` |

- With `scope: all`: references renamed on the board are renamed in the schematic (per sheet instance); values, user fields and attributes (DNP, exclusions) copied; net names changed on the board become label renames when the net has exactly one driving label in the schematic, otherwise a `conflict` entry; pad net swaps (pin/gate swaps) re-wire by swapping the labels or wires attached to the two symbol pins when both pins end in a label or stub (A-INV-PCB-07 §back-annotation), else a `conflict` entry (`swap_needs_manual_rewire`).
- **Output additions:** `changes[].action` adds `renamed`, `value_changed`, `field_changed`, `attribute_changed`, `net_renamed`, `pins_swapped`.
- **Errors added:** `not_permitted` replaces `conflict` for a schematic open in KiCad (`file_open_in_kicad`, owner ruling); `plan_blocked` (`unlinked_footprint` with `match_by: symbol_path`).
- **KiCad versions:** 9 and 10 by file. Pin-swap back-annotation mirrors KiCad 10 behaviour; on 9 projects the same file edits apply.
- **Covers:** F-SCH-XANN-002, F-SCH-ANN-006, F-PCB-XANN-004 · **Scenarios:** SC-INV-PCB-043, SC-INV-PCB-044
