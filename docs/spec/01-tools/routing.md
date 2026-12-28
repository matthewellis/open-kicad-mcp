# Routing: nets, tracks, vias, zones, net classes, autorouting

SPDX-License-Identifier: Apache-2.0

> **Inventory-derived additions:** 11 more tools from the KiCad feature inventory (`routing` +11), plus new parameters on existing tools, are specified in the section "Inventory-derived additions" at the end of this file. Counts in the tables below cover the core tools only.

This file specifies the copper-routing tools of open-kicad-mcp: board nets, straight and arc tracks, vias, copper zones and rule areas, net classes and net colours, pattern copy, and the Specctra DSN/SES round trip with Freerouting.

| Toolset | Tools | Notes |
|---|---|---|
| `routing` | 26 | Net inventory, track/via/zone editing and queries, net classes |
| `autoroute` | 6 | Freerouting discovery, own DSN exporter, routing job, SES plan/apply, one-shot autoroute |

No tool in this file is deferred. The optional native KiCad Specctra exporter bridge (a `native_bridge_mode` option on `export_specctra_dsn`) is not built: it needs an in-KiCad plugin (open question OQ-03).

## Domain conventions

These add to `README.md`, `../02-behaviours.md` and the PCB conventions at the top of `pcb.md`. Board authority (live editor vs saved file), the write gate for `live_preferred` tools, the `board_source` selector, KiCad lock-file handling and the `source` / `fallback_reason` / `warnings` fields of board results are defined there ("see pcb.md, PCB conventions") and are not repeated here.

1. **Commit unit.** A successful mutation is exactly one KiCad commit (one undo step) on the live path, or exactly one atomic write of the `.kicad_pcb` on the file path. A tool that creates several items (two tracks and a via, a pair of tracks, a set of vias) never leaves only some of them behind. After the change, the affected items are read back and reported from the read-back; a read-back that does not match fails with `readback_mismatch` (live: after compensation, see 02-behaviours) or `outcome_uncertain` when compensation cannot be proven.
2. **Net existence (A-RTE-01).** A `net` argument must name a net the board already has. On boards in KiCad 9 format the net table is the authority. On KiCad 10 format boards (no net table) a net exists if any pad, track, arc, via or zone names it. An unknown net is `not_found` (`what: net`). If `NAME` is unknown but `/NAME` exists and is the only such match, `/NAME` is used and a `net_resolved` warning says so. Copper is never created silently without a net.
3. **Other-net contact (A-RTE-02).** Tools that add or move copper (`route_*`, `add_via`, `modify_trace`, `modify_vias`, `copy_routing_pattern`, `apply_specctra_ses`) refuse with `plan_blocked` (`reasons[].code: other_net_contact`, naming the touched item) when the new copper would overlap or touch copper of a different net (pads, tracks, arcs, vias; zone fills are excluded because they refill). Contact means geometric overlap of copper outlines on a shared copper layer; clearance short of contact is left to DRC.
4. **Locked items.** Any tool that would modify or delete a locked track, arc, via or zone refuses with `plan_blocked` (`reasons[].code: locked_item`) unless the tool says otherwise.
5. **Default sizes (A-RTE-03).** Where a width, via diameter or drill, or differential-pair width/gap is omitted, it is the value the net's effective net class gives (resolved as in A-RTE-09 from `.kicad_pro`). If no project file exists or nothing resolves, the fallbacks are: track width 0.25 mm, via 0.8 mm / 0.4 mm drill, pair width 0.2 mm / gap 0.25 mm. The output always states the values used and `size_source` (`explicit` | `netclass:<name>` | `fallback`).
6. **Layers.** Layer arguments accept the canonical KiCad name (`F.Cu`, `In1.Cu`, `B.Cu`) or the board's user name for that layer. Copper-routing tools require an enabled copper layer: an unknown layer is `invalid_argument` (`reason: unknown_layer`), a known but disabled layer is `invalid_argument` (`reason: layer_not_enabled`), a non-copper layer is `invalid_argument` (`reason: not_copper`). Outputs give `layer` (canonical) and, when it differs, `layer_name` (board name).
7. **Item shapes used in outputs.**
   - Track: `{uuid, kind: "segment"|"arc", net, layer, width, start:{x,y}, end:{x,y}, mid:{x,y}|null, length, locked}`. `length` is the true length (arc length for arcs).
   - Via: `{uuid, net, position:{x,y}, diameter, drill, start_layer, end_layer, via_type: "through"|"blind_buried"|"micro", locked, free}`.
   - Zone: `{uuid, zone_kind: "copper"|"rule_area", name, net, layers[], priority, locked, outline_point_count, bbox:{x1,y1,x2,y2}, is_filled, filled_area|null, keepouts|null}`.
   - Bounding box input `bbox`: `{x1, y1, x2, y2}`; corners in any order (normalised); all four required when given.
8. **IPC units** follow 02-behaviours: nanometres on the wire, mm in and out; values are rounded to 1 nm.

---

## Toolset: `routing`

### `add_net`
- **Toolset:** routing · **Access:** write-file · **Board access class:** file_only
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Add a named net to the net table of a board saved in KiCad 9 format. KiCad 10 boards have no net table; nets there come from the schematic (via `update_pcb_from_schematic`) or from copper that names them.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | `.kicad_pcb` |
  | `net` | string | yes | | Non-empty; no control characters |
  | `netclass` | string | no | | If given, also assign the net to this existing class exactly as `assign_net_to_class` does |
  | `expected_revision` | string | no | | |
- **Output:** `net`, `netcode` (integer), `created` (false when the net already existed: nothing is written and the existing code is returned), `netclass_assignment` (as `assign_net_to_class` output, or null), `revision`, `changed`.
- **Side effects:** Appends `(net <code> "<name>")` to the board's net table, code = highest existing code + 1, one atomic write. With `netclass`, also writes `.kicad_pro` (two-file change; the project write happens only after the board write succeeded; if it fails the result carries `outcome.status: partial` and a retry instruction for `assign_net_to_class`).
- **Errors:** `unsupported_capability` (`capability: board_net_table`) on a KiCad 10 format board, with a message pointing to `update_pcb_from_schematic` or naming the net on copper or with `edit_board_net`; the same when KiCad 10 holds the board (closing it would not help: the open board has no net table either); `not_permitted` (`reason: file_open_in_kicad`) when KiCad holds a board that has a net table (KiCad 9); `not_found` for an unknown `netclass` (checked before any write); `invalid_argument` for an empty name.
- **KiCad versions:** Only meaningful for KiCad 9 format files (file format version is detected from the file's structure first, version token second). KiCad 11: treated like 10 unless a net table is present.
- **Aliases:** none.
- **Notes:** The tool fails closed on KiCad 10 rather than report a net it did not create. An unknown `netclass` is an error, not a warning, because a half-applied request is worse than a refusal.
- **Scenarios:** SC-RTE-001, SC-RTE-002.

### `list_nets`
- **Toolset:** routing · **Access:** read · **Board access class:** live_preferred
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** List the board's nets, optionally with their net class and copper statistics.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `board_source` | enum `auto|live|saved` | no | `auto` | see pcb.md |
  | `include_stats` | bool | no | false | Adds per-net copper statistics |
  | `include_netclass` | bool | no | true | Effective class name from `.kicad_pro` patterns/assignments (A-RTE-09) |
  | `pattern` | string | no | | `*`/`?` wildcard filter on net names, case-sensitive |
- **Output:** `count`, `nets[]`: `{name, netcode|null, netclass|null, stats|null}` where `stats` = `{track_count, track_length, via_count, zone_count}` (track length includes arcs at their true length, mm). Sorted by name. The unconnected net (code 0, empty name) is never listed. `source`, `source_evidence` per pcb.md.
- **Side effects:** none.
- **Errors:** `kicad_unavailable` for `board_source: live` without the board open; `not_found` for a missing board file on the saved path.
- **KiCad versions:** `netcode` is the net-table code on KiCad 9 files and the live net code when read live; null on KiCad 10 saved files.
- **Aliases:** `get_nets_list`.
- **Notes:** Arcs are counted at true length. Net 0 is omitted (it is not a user net).
- **Scenarios:** SC-RTE-003.

### `route_trace`
- **Toolset:** routing · **Access:** write-live · **Board access class:** live_preferred
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Add one straight copper track segment between two points on one copper layer.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `net` | string | yes | | Must exist (A-RTE-01) |
  | `layer` | string | yes | | Enabled copper layer |
  | `start` | `{x, y}` | yes | | mm |
  | `end` | `{x, y}` | yes | | mm |
  | `width` | number | no | net class width (A-RTE-03) | mm, > 0 |
  | `locked` | bool | no | false | |
  | `expected_revision` | string | no | | file path only; ignored live |
- **Output:** `track` (track shape, from read-back), `size_source`, `revision`, `changed: true`, `source`, `warnings`.
- **Side effects:** One new track, one commit or one atomic write.
- **Errors:** `invalid_argument` (zero length, width ≤ 0 or non-finite, layer rules of convention 6); `not_found` (net); `plan_blocked` (`other_net_contact`); write-gate errors (`unsafe_file_fallback`, `kicad_unavailable`, `conflict`) per pcb.md.
- **KiCad versions:** 9 and 10 identical. Capability: IPC item creation.
- **Aliases:** none.
- **Notes:** An unknown net and a non-copper layer are both refused, so net-less copper is never created. Other-net contact is refused. The default width follows the net class, not the editor's current width; the fallback is 0.25.
- **Scenarios:** SC-RTE-004, SC-RTE-005, SC-RTE-006.

### `route_path`
- **Toolset:** routing · **Access:** write-live · **Board access class:** live_preferred
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Add whole routes in one edit. Each route is a polyline for one net; a point may switch the route to another copper layer, which adds a through via there. Many routes, for many nets, go in one call and are written all or none. It saves an assistant one call per segment.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `routes` | array of route, 1–200 | yes | | Total segments ≤ 2000 |
  | `routes[].net` | string | yes | | Must exist (A-RTE-01) |
  | `routes[].layer` | string | yes | | Enabled copper layer the route starts on |
  | `routes[].points` | array of `{x, y, layer?}`, 2–500 | yes | | mm. `layer` on a point continues the route on that layer from the point, with a through via there when it differs; not allowed on the first point |
  | `routes[].width` | number | no | net class width (A-RTE-03) | mm, > 0 |
  | `routes[].via` | `{diameter?, drill?}` | no | net class via | Size of the vias at layer changes |
  | `locked` | bool | no | false | For every track and via added |
  | `dry_run` | bool | no | false | Check everything, report the counts, write nothing |
  | `expected_revision` | string | no | | file path only; ignored live |
- **Output:** `routes[]` (`net`, `tracks`, `vias`, `length` mm, `layers` in the order used, `size_source`, `track_uuids`, `via_uuids`), `tracks_added`, `vias_added`, `dry_run`, `revision`, `changed`, `source`, `warnings`.
- **Side effects:** All the tracks and vias, in one commit (one undo step) or one atomic write. Nothing with `dry_run`.
- **Errors:** `invalid_argument` with `field` naming the route and point (`routes[i].points[j]`): `zero_length` (two equal points in a row that change no layer), `layer_on_first_point`, `too_many_segments`, and the layer reasons of `route_trace`; `not_found` (net, with `field: routes[i].net`); `plan_blocked` (`other_net_contact`, naming the item touched) when any track or via of any route touches copper of another net, so nothing is added; write-gate errors as `route_trace`.
- **KiCad versions:** 9 and 10 identical. Capability: IPC item creation.
- **Aliases:** none.
- **Notes:** Each segment gets the checks of `route_trace` and each via those of `add_via` (through, not free, net-class size by default). Clearance is not checked: run DRC. Points that only change layer (the same position twice, the second with `layer`) add a via without a segment.
- **Scenarios:** SC-RTE-051.

### `route_arc_trace`
- **Toolset:** routing · **Access:** write-live · **Board access class:** live_preferred
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Add one circular-arc copper track defined by start, a point on the arc, and end.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `net` | string | yes | | Must exist |
  | `layer` | string | yes | | Enabled copper layer |
  | `start`, `mid`, `end` | `{x, y}` | yes | | mm; `mid` must lie on the intended arc between start and end |
  | `width` | number | no | net class width | mm |
  | `locked` | bool | no | false | |
  | `expected_revision` | string | no | | |
- **Output:** `track` (kind `arc`, with `mid`, true `length`, plus `center:{x,y}` and `radius`), `size_source`, `revision`, `changed`, `source`.
- **Side effects:** One new arc track.
- **Errors:** `invalid_argument` (`reason: degenerate_arc` when any two points coincide within 1 nm or the three are collinear within 1 nm of deviation); as `route_trace` otherwise. `unsupported_capability` (`capability: ipc_arc_tracks`) if live KiCad cannot create arcs over IPC.
- **KiCad versions:** File path works on 9 and 10. Live path needs IPC arc support, probed at runtime.
- **Aliases:** none.
- **Notes:** Unknown nets and collinear points are refused.
- **Scenarios:** SC-RTE-007.

### `route_pad_to_pad`
- **Toolset:** routing · **Access:** write-live · **Board access class:** live_preferred
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Connect two footprint pads with straight or L-shaped copper, adding a via when the pads are on opposite outer sides. No obstacle avoidance (A-RTE-04).
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `from` | `{reference, pin}` | yes | | `pin` = pad number as string |
  | `to` | `{reference, pin}` | yes | | |
  | `net` | string | no | the pads' net | If given, must equal every pad net that is set |
  | `layer` | string | no | derived (A-RTE-04) | Copper layer for the same-side case |
  | `width` | number | no | net class width | |
  | `path_style` | enum `l_horizontal_first|l_vertical_first|direct` | no | `l_horizontal_first` | Shape of each leg |
  | `via` | `{diameter?, drill?}` | no | net class via | Used only when a via is needed |
  | `expected_revision` | string | no | | |
- **Output:** `net`, `tracks[]` (track shapes), `via` (via shape or null), `via_added` (bool), `from:{reference, pin, x, y, side}`, `to:{…}`, `size_source`, `revision`, `changed`, `source`.
- **Side effects:** 1–4 tracks and at most one via, in one commit / one write.
- **Errors:** `not_found` (footprint or pad, naming which); `ambiguous_target` (duplicate reference or pad number with several pads; candidates listed); `plan_blocked` with codes `pad_net_mismatch` (pads on different nets, or `net` differs from a pad's net), `pad_no_copper_on_layer`, `other_net_contact`, `locked_item` (never for pads; only if a via would land on a locked item); `invalid_argument` when neither pad has a net and `net` is omitted, or pads coincide.
- **KiCad versions:** same on 9 and 10.
- **Aliases:** none.
- **Notes:** An L shape is the default and `direct` is available. Pads on opposite sides get a via. Back-to-back parts on B.Cu route on B.Cu (the layer default is derived after the side check). Layer sides are compared by layer identity, not by literal name, and all items land in one commit.
- **Scenarios:** SC-RTE-008, SC-RTE-009, SC-RTE-010.

### `route_differential_pair`
- **Toolset:** routing · **Access:** write-live · **Board access class:** live_preferred
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Draw a differential pair as two parallel straight tracks either side of a centreline (A-RTE-05). No length matching, corners or pad attachment.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `positive_net`, `negative_net` | string | yes | | Must exist and differ |
  | `start`, `end` | `{x, y}` | yes | | Centreline, mm |
  | `layer` | string | no | `F.Cu` | |
  | `width` | number | no | `diff_pair_width` of the positive net's class | mm |
  | `gap` | number | no | `diff_pair_gap` of the positive net's class | Edge-to-edge, mm, > 0 |
  | `expected_revision` | string | no | | |
- **Output:** `positive` (track), `negative` (track), `width`, `gap`, `centreline_length`, `size_source`, `revision`, `changed`, `source`, `warnings` (e.g. `netclass_mismatch` when the two nets resolve to different classes).
- **Side effects:** Two tracks in one commit / write.
- **Errors:** `invalid_argument` (start = end, nets equal, non-positive width/gap); `not_found` (net); `plan_blocked` (`other_net_contact`, including the two tracks touching each other when gap ≤ 0 after rounding).
- **KiCad versions:** same on 9 and 10.
- **Aliases:** none.
- **Notes:** Side convention: the positive net is offset along (−d.y, d.x) for unit direction d, i.e. to the right of the direction of travel as seen on screen (+Y down). Both live and file boards are supported.
- **Scenarios:** SC-RTE-011.

### `modify_trace`
- **Toolset:** routing · **Access:** write-live · **Board access class:** live_preferred
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Change the geometry, layer, width or net of an existing track or arc in place.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `uuid` | string | yes | | A track or arc |
  | `start`, `end` | `{x, y}` | no | | |
  | `mid` | `{x, y}` | no | | Arcs only |
  | `layer` | string | no | | Enabled copper layer |
  | `width` | number | no | | > 0 |
  | `net` | string | no | | Must exist |
  | `expected_revision` | string | no | | |
  At least one of the optional fields is required.
- **Output:** `before` and `after` (track shapes; same `uuid`), `changed_fields[]`, `revision`, `changed` (false when every given value already matched), `source`.
- **Side effects:** In-place update, one commit / write. The UUID is kept.
- **Errors:** `invalid_argument` (no change fields; `mid` on a segment; a via UUID, `reason: not_a_track`, use `modify_vias`; degenerate geometry); `not_found` (uuid, net); `plan_blocked` (`locked_item`, `other_net_contact`). If KiCad rejects the update the original is unchanged.
- **KiCad versions:** same.
- **Aliases:** none.
- **Notes:** The track is edited in place in one step and keeps its UUID. Vias belong to `modify_vias`.
- **Scenarios:** SC-RTE-012.

### `delete_trace`
- **Toolset:** routing · **Access:** write-live · **Board access class:** live_preferred
- **Annotations:** readOnlyHint false, destructiveHint true, idempotentHint false, openWorldHint false
- **Purpose:** Delete tracks and arcs selected by UUID, by nearest position, or in bulk by net.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `uuids` | string[] | one selector | | Tracks/arcs; a single `uuid` string is also accepted |
  | `position` | `{x, y}` | one selector | | Picks the track whose copper is nearest the point |
  | `pick_radius` | number | no | 1.0 | mm; with `position` |
  | `net` | string | one selector | | Every track on this net; `"*"` = every net |
  | `layer` | string | no | | With `net` only |
  | `include_vias` | bool | no | false | With `net` only: also delete that net's vias |
  | `include_locked` | bool | no | false | With `net` only. When false, locked items are skipped and listed |
  | `confirm` | bool | no | false | Required true for `net` selection unless `dry_run` |
  | `dry_run` | bool | no | false | Report what would be deleted |
  | `expected_revision` | string | no | | |
  Exactly one of `uuids`, `position`, `net`.
- **Output:** `deleted_count`, `deleted[]` (preimages: track or via shapes), `skipped_locked[]`, `dry_run`, `revision`, `changed`, `source`. Dry run: `would_delete[]`, `skipped_locked[]`.
- **Side effects:** One commit / write; read-back confirms absence (`readback_mismatch` otherwise, listing `remaining_uuids`). Vias at the ends of deleted tracks are kept unless `include_vias`.
- **Errors:** `invalid_argument` (no selector or several; `net` without `confirm`); `not_found` (a UUID absent, or nothing within `pick_radius`); `invalid_argument` (`reason: not_a_track`) for a via/other UUID in `uuids`; `ambiguous_target` (two tracks equally near the point within 1 nm); `plan_blocked` (`locked_item`) for a locked item named by UUID or picked by position. UUID selection is all-or-nothing.
- **KiCad versions:** same.
- **Aliases:** none.
- **Notes:** Selection by net needs `confirm`, as destructive batches do. Locked copper is skipped by default. Positions are always in mm.
- **Scenarios:** SC-RTE-013, SC-RTE-014.

### `query_traces`
- **Toolset:** routing · **Access:** read · **Board access class:** live_preferred
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** List tracks and arcs with optional filters.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `board_source` | enum | no | `auto` | |
  | `net` | string | no | | |
  | `layer` | string | no | | |
  | `bbox` | `{x1,y1,x2,y2}` | no | | |
  | `bbox_match` | enum `any_endpoint|intersects` | no | `any_endpoint` | `intersects` also returns tracks crossing the box |
  | `kind` | enum `segment|arc|all` | no | `all` | |
  | `limit` | int | no | 1000 | 1–100000 |
  | `offset` | int | no | 0 | |
- **Output:** `count` (total matches), `returned`, `truncated`, `tracks[]` (track shapes, sorted by net, layer, uuid), `source`.
- **Side effects:** none.
- **Errors:** `invalid_argument` (bad bbox, unknown layer); `kicad_unavailable` (live requested).
- **KiCad versions:** same.
- **Aliases:** none.
- **Scenarios:** SC-RTE-004, SC-RTE-015.

### `summarize_net_copper`
- **Toolset:** routing · **Access:** read · **Board access class:** live_preferred
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** One-net copper summary without listing every item.
- **Input:** `board` (string, req), `net` (string, req), `board_source` (enum, default `auto`).
- **Output:** `net`, `track_count` (segments + arcs), `arc_count`, `track_length` (mm), `via_count`, `zone_count`, `layers[]` (canonical, sorted in board stack order; a via contributes its start and end layers), `bbox` (or null when empty), `shape` (`empty` | `vias_only` | `tracks_only` | `zones_only` | `mixed`), `summary` (one line naming non-zero counts), `source`.
- **Side effects:** none.
- **Errors:** `not_found` for an unknown net (never an empty result).
- **KiCad versions:** same.
- **Aliases:** none.
- **Scenarios:** SC-RTE-016.

### `solve_copper_current`
- **Toolset:** routing · **Access:** read · **Board access class:** live_preferred
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** The DC resistance of high-current paths through a net's zone fills, pad to pad, and how densely the current packs into the copper on the way: the share of current per layer, the peak A/mm per layer and where it is, and the power and voltage drop at a chosen current. For shunts, FETs, bus and phase pours. One call takes many paths.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `board_source` | enum | no | `auto` | As every board read (P6) |
  | `paths` | array, 1–32 | yes | | |
  | `paths[].net` | string | yes | | Must exist (A-RTE-01) |
  | `paths[].source`, `paths[].sink` | string | yes | | `REF.NUMBER`, such as `Q2.3`; on the net; different pads. Pads with the same number in one footprint are one terminal |
  | `paths[].grid_mm` | number | no | 0.1 | 0.05–0.5; cell size of the solver grid |
  | `paths[].label` | string | no | | Echoed back |
  | `amps` | number | no | 30 | > 0; for density, power and drop |
  | `copper_um` | object layer → µm | no | stackup | Per copper layer; layers left out come from the stackup, else 35 outer / 17.5 inner with warning `copper_thickness_default` |
  | `dielectric_mm` | array of number | no | stackup | One per pair of neighbouring copper layers, top to bottom; via barrel length. Without stackup values the board thickness is split evenly, with warning `dielectric_default` |
  | `via_plating_um` | number | no | 20 | |
  | `include_tracks` | bool | no | false | Let the net's tracks and arcs carry current too |
  | `refill_zones` | bool | no | false | Refill a private copy with kicad-cli (KiCad 10) and solve that; the board itself is never refilled |
  | `heatmap` | `{path_index, layer, output, region?, max_a_per_mm?}` | no | | One PNG of one path's density on one copper layer; `output` ends in `.png`; `region` `{x1, y1, x2, y2}` mm (default the net's extent); red at `max_a_per_mm` (default the layer's peak) |
  | `timeout_seconds` | int | no | 300 | 1–3600, for the whole call |
- **Output:** `amps`; `outcome` (`status` `complete` \| `partial`, `requested`, `completed`); `solver` (`scipy` \| `python`); `fills` (`stored` \| `refilled_copy`); `stack` (`layers[]` `{name, copper_um, source}`, `dielectric_mm[]`, `dielectric_source`, `via_plating_um`); `paths[]` (`index`, `label`, `net`, `source`, `sink`, `grid_mm`, `status` `solved` \| `timed_out` \| `skipped`, and when solved `resistance_mohm`, `voltage_drop_mv`, `power_w`, `share` layer → fraction of the current leaving the source on that layer, `peaks[]` `{layer, a_per_mm, a_per_mm2, x, y}` away from the net's pads, `cells`, `nodes`, `vias` (vias joining layers in the model), `solver`, `iterations`, `seconds`); `heatmap` (`output`, `path_index`, `layer`, `region`, `max_a_per_mm`) or null; `limits[]` (the model's assumptions in words); `source`, `revision`, `warnings`.
- **Model:** each copper layer of the net is rasterised on a square grid and solved as a resistor sheet (conductance t/ρ per square, ρ = 1.72e-8 Ω·m at 20 °C) with 1 V between source and sink. Layers are joined only by vias, each a thin plated barrel of conductance π·drill·plating/(ρ·length) between the copper layers of its span that have copper at its centre cell, and by pads with a hole, which are one node on every layer. Every pad of the net is one equipotential node at its true shape (discs, stadiums, rounded and chamfered rectangles, custom primitives). Only zone fills (holes included) carry current unless `include_tracks`. Results move with the grid: compare runs at one `grid_mm`.
- **Side effects:** none on the board. `refill_zones` writes only a private temporary copy. `heatmap.output` is written atomically, like any export.
- **Errors:** `not_found` (net, with candidates that ignore a leading `/`; pad, with the footprint's pad numbers); `invalid_argument` with `field` naming the path: `pad_not_on_net` (with `pad_nets`), `same_pad`, `no_zone_fill` (the net has no fill, and no tracks with `include_tracks`), `pad_outside_copper`, `not_connected` (no copper joins the pads), `too_many_cells` (grid too fine for the net's extent: 20 million cells × layers with scipy, 1.5 million without); `not_copper`, `not_positive` (`copper_um`), `wrong_count` (`dielectric_mm`), `out_of_range` / `not_copper` / `extension` (`heatmap`); `unsupported_capability` (`cli_zone_fill_save`) for `refill_zones` without a matching kicad-cli. A path that runs past `timeout_seconds` is `timed_out`, later ones `skipped`, and `outcome.status` is `partial` with warning `timed_out`.
- **Warnings:** `zones_not_filled` (a zone of the net lacks fill on a layer), `fills_as_stored` (stored fills were used and none were missing), `tracks_under_grid`, `copper_thickness_default`, `dielectric_default`, `solver_slow` (numpy/scipy missing), `heatmap_not_drawn`, `net_resolved`.
- **KiCad versions:** 9 and 10 identical (file and IPC snapshot); `refill_zones` needs kicad-cli 10.
- **Dependencies:** the `solver` extra (numpy, scipy) assembles the sheet with arrays and solves it with a sparse direct solver; without it a pure-Python conjugate gradient runs, tens of seconds per path at 0.1 mm.
- **Aliases:** none.
- **Scenarios:** SC-RTE-052.

### `add_via`
- **Toolset:** routing · **Access:** write-live · **Board access class:** live_preferred
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Add a through via on a net.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `net` | string | yes | | Must exist |
  | `position` | `{x, y}` | yes | | mm |
  | `diameter` | number | no | net class via diameter | mm |
  | `drill` | number | no | net class via drill | mm; < `diameter` |
  | `via_type` | enum `through` | no | `through` | Other types are `invalid_argument` (`reason: via_type_not_supported`) in this version |
  | `free` | bool | no | true | KiCad's free-via flag: keeps the via's net when it sits inside another net's zone |
  | `locked` | bool | no | false | |
  | `expected_revision` | string | no | | |
- **Output:** `via` (via shape), `size_source`, `revision`, `changed`, `source`.
- **Side effects:** One via spanning the outermost copper layers.
- **Errors:** `invalid_argument` (drill ≥ diameter, non-positive values); `not_found` (net); `plan_blocked` (`other_net_contact` on any spanned layer).
- **KiCad versions:** same. The free-via flag is written as KiCad's free-via attribute (file) or property (IPC).
- **Aliases:** none.
- **Notes:** The free-via default applies. Unknown nets are refused.
- **Scenarios:** SC-RTE-017, SC-RTE-018.

### `query_vias`
- **Toolset:** routing · **Access:** read · **Board access class:** live_preferred
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** List vias with filters.
- **Input:** `board` (req); `board_source` (default `auto`); `net`; `bbox` (centre inside); `drill_min`, `drill_max` (mm, inclusive); `locked` (bool filter); `limit` (default 1000); `offset` (default 0).
- **Output:** `count`, `returned`, `truncated`, `vias[]` (via shapes, sorted by net then uuid), `source`.
- **Side effects:** none.
- **Errors:** `invalid_argument` (partial or non-numeric bbox, `drill_min > drill_max`).
- **KiCad versions:** same.
- **Aliases:** none.
- **Scenarios:** SC-RTE-017.

### `summarize_vias`
- **Toolset:** routing · **Access:** read · **Board access class:** live_preferred
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Via census (counts, drill histogram, layer spans) for large boards.
- **Input:** `board` (req); `board_source`; `net`; `bbox`; `drill_min`, `drill_max`; `start_layer`, `end_layer` (canonical or board name).
- **Output:** `via_count`, `through_all_copper_count` (span exactly F.Cu–B.Cu), `drill_histogram[]` `{drill (rounded to 0.0001 mm), count}` sorted by drill, `layer_spans[]` `{start_layer, end_layer, count, through_all_copper}` sorted by count desc then names, `source`.
- **Side effects:** none.
- **Errors:** `invalid_argument` (malformed bbox, non-numeric drill bounds, unknown layer).
- **KiCad versions:** same.
- **Aliases:** none.
- **Scenarios:** SC-RTE-019.

### `modify_vias`
- **Toolset:** routing · **Access:** write-live · **Board access class:** live_preferred
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Move and/or resize one or more vias in one step, optionally dragging attached same-net track ends (A-RTE-06).
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `items` | array | yes | | ≥ 1; each `{uuid, position?:{x,y}, diameter?, drill?}`; each item needs at least one change |
  | `drag_tracks` | bool | no | true | Move same-net straight track ends lying exactly on the via centre |
  | `dry_run` | bool | no | false | Return the plan (moves, dragged ends, resizes) without writing |
  | `expected_revision` | string | no | | |
- **Output:** `modified[]` `{uuid, net, before:{position, diameter, drill}, after:{…}, dragged_track_ends:[{track_uuid, end: "start"|"end", from, to}]}`, `revision`, `changed`, `source`, `notes` (when `drag_tracks` is false: attached tracks were left in place).
- **Side effects:** One commit / write for all items (atomic). No clearance check (left to DRC).
- **Errors:** all-or-nothing: `not_found` (uuid), `invalid_argument` (duplicate uuid; not a via; drill ≥ diameter; no change in an item), `plan_blocked` with codes `locked_item` (the via, or with dragging, an attached locked track), `zero_length_after_drag`, `off_centre_attachment` (a same-net track end inside the via pad but not on its centre), `arc_attached`, `other_net_contact`; `unsupported_capability` (`capability: resize_custom_padstack`) for a resize of a via whose padstack is not a simple uniform one; `outcome_uncertain` if the live outcome cannot be proven.
- **KiCad versions:** same.
- **Aliases:** `move_vias`, `modify_via`.
- **Notes:** Batch moves, single moves and resizing are one tool. Dragging is the default because a moved via that leaves its tracks behind is almost never wanted.
- **Scenarios:** SC-RTE-020, SC-RTE-021.

### `delete_vias`
- **Toolset:** routing · **Access:** write-live · **Board access class:** live_preferred
- **Annotations:** readOnlyHint false, destructiveHint true, idempotentHint false, openWorldHint false
- **Purpose:** Delete vias by UUID in one step.
- **Input:** `board` (req); `uuids` (string[], req, ≥ 1; a single string accepted); `dry_run` (bool, default false); `expected_revision`.
- **Output:** applied: `deleted_count`, `deleted[]` (via preimages), `left_attached[]` `{via_uuid, track_uuids[]}` (tracks/arcs ending on the deleted via centre, which are not deleted), `revision`, `changed`, `source`. Dry run: `would_delete[]`, `left_attached[]`.
- **Side effects:** One commit / write; read-back confirms absence.
- **Errors:** all-or-nothing: `not_found` (absent uuid), `invalid_argument` (`not_a_via`, duplicates), `plan_blocked` (`locked_item`); `readback_mismatch`.
- **KiCad versions:** same.
- **Aliases:** `delete_via`.
- **Notes:** No `confirm` flag is needed, because UUID selection is explicit. A non-via UUID is `invalid_argument`, because the UUID is valid but of the wrong type.
- **Scenarios:** SC-RTE-022.

### `add_stitching_vias`
- **Toolset:** routing · **Access:** write-live · **Board access class:** live_preferred
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Plan and place many stitching vias on one net (usually ground), clear of every other-net copper item on every copper layer (A-RTE-07).
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `net` | string | no | auto | Auto tries `GND`, `/GND`, `GROUND`, `VSS`, `AGND`, `DGND` in that order; first existing wins |
  | `strategies` | array of `grid|around_references|in_zones` | no | `["grid"]` | Combinable |
  | `diameter` | number | no | 0.6 | mm |
  | `drill` | number | no | 0.3 | mm; < diameter |
  | `clearance` | number | no | 0.2 | Extra spacing beyond contact, mm |
  | `pitch` | number | no | 5.0 | Grid pitch, mm |
  | `references` | string[] | no | [] | For `around_references` |
  | `reference_radius` | int | no | 2 | Grid cells each side (2 → 5×5) |
  | `edge_margin` | number | no | 0.5 | Via copper to board edge, mm |
  | `max_vias` | int | no | unlimited | |
  | `verify_with_drc` | bool | no | false | Check candidates with kicad-cli DRC on a temporary copy during planning |
  | `dry_run` | bool | no | true | |
  | `expected_plan_revision` | string | when applying | | |
- **Output:** `net`, `placed[]` `{x, y}` (rounded to 0.001 mm; planned positions in a dry run), `plan_revision`, `summary` `{candidates_evaluated, placed_count, skipped_outside_zone, skipped_collision, skipped_keepout, drc_rejected:[{x, y, rule}], drc_runs, drc_note|null}`, `parameters` (all values used), `revision` and `changed` when applied, `source`.
- **Side effects:** Applied: free through vias on the net, one commit / write. `verify_with_drc` writes a temporary board copy (with `.kicad_pro`/`.kicad_dru` copies) in a private temp dir, removed afterwards.
- **Errors:** `invalid_argument` (unknown strategy, drill ≥ diameter, `around_references` with empty `references`); `plan_blocked` (`below_board_minimum` naming the broken rule: min via diameter, min through-hole, min annular width; `no_board_outline`; `edge_margin_too_large`); `not_found` (net, or no ground net auto-detected); `stale_target` (plan revision mismatch); unknown `references` are reported as `warnings`, not errors.
- **KiCad versions:** DRC verification uses `--refill-zones` when the kicad-cli supports it; otherwise zone-related violations are ignored and a note says so.
- **Aliases:** `add_gnd_stitching_vias`.
- **Notes:** The DRC check runs during planning, so the apply only writes verified vias, and plan/apply uses a revision. The inside-outline test uses the real outline polygon, so points in concave notches are rejected.
- **Scenarios:** SC-RTE-023, SC-RTE-024.

### `add_zone`
- **Toolset:** routing · **Access:** write-live · **Board access class:** live_preferred
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Add a copper zone (pour or plane) on one copper layer for one net (A-RTE-08).
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `net` | string | yes | | Must exist |
  | `layer` | string | yes | | Enabled copper layer |
  | `outline` | array of `{x, y}` | no | board outline | ≥ 3 vertices, simple polygon. Omitted: the board's Edge.Cuts outer loop (arcs flattened to ≤ 0.005 mm chord error) |
  | `clearance` | number | no | 0.5 | Zone-local clearance, mm |
  | `min_width` | number | no | 0.25 | Minimum fill width, mm |
  | `priority` | int ≥ 0 | no | 0 | Higher fills first |
  | `name` | string | no | | |
  | `pad_connection` | enum `thermal|solid|none` | no | `thermal` | |
  | `fill_mode` | enum `solid|hatched` | no | `solid` | |
  | `refill` | bool | no | true | Live path only: refill zones after creation |
  | `expected_revision` | string | no | | |
- **Output:** `zone` (zone shape from read-back), `refilled` (bool), `revision`, `changed`, `source`, `warnings` (file path: zone unfilled; run `refill_zones` or open the board in KiCad).
- **Side effects:** Live: one commit creating the zone, then KiCad's refill (a second, separate operation; its failure is a warning, not an error). File: one zone block without fill polygons.
- **Errors:** `invalid_argument` (fewer than 3 points, self-intersecting or zero-area polygon, bad enum, layer rules); `not_found` (net); `plan_blocked` (`no_board_outline` when `outline` is omitted and the board has no single closed outer loop); KiCad rejection is an error with no file fallback.
- **KiCad versions:** same.
- **Aliases:** `add_copper_pour`.
- **Notes:** Defaults follow KiCad's own new-zone defaults. The default outline is the real board outline loop, not its bounding box, so it never sticks out of a non-rectangular board.
- **Scenarios:** SC-RTE-025, SC-RTE-026.

### `add_rule_area`
- **Toolset:** routing · **Access:** write-live · **Board access class:** live_preferred
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Add a rule area (keepout) on chosen copper layers that forbids zone fill and, optionally, tracks, vias, pads or footprints.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `name` | string | yes | | Non-empty |
  | `layers` | string[] | yes | | ≥ 1 distinct enabled copper layers |
  | `outline` | array of `{x, y}` | yes | | ≥ 3 distinct finite vertices, simple polygon, non-zero area; do not repeat the first point |
  | `keep_out` | object | no | `{copper_fill: true, tracks: false, vias: false, pads: false, footprints: false}` | At least one true |
  | `refill` | bool | no | true | Live only |
  | `expected_revision` | string | no | | |
- **Output:** `zone` (zone shape with `zone_kind: rule_area` and `keepouts`), `verified` (read-back matched type, layers, name, flags and outline in either winding from any start vertex within 1e-6 mm), `refilled`, `revision`, `changed`, `source`, `warnings`.
- **Side effects:** One commit / write; then refill on the live path (failure is a warning).
- **Errors:** `invalid_argument` (geometry: duplicate vertices, touching or crossing non-adjacent edges, zero area; layer rules; all flags false); `readback_mismatch` / `outcome_uncertain` when read-back disagrees and compensation fails.
- **KiCad versions:** same; live creation of rule areas requires IPC zone support (probed).
- **Aliases:** `add_copper_keepout`.
- **Notes:** Covers all KiCad keepout flags. The file path works under the write gate.
- **Scenarios:** SC-RTE-027.

### `list_zones`
- **Toolset:** routing · **Access:** read · **Board access class:** live_preferred
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** List copper zones and rule areas.
- **Input:** `board` (req); `board_source`; `net`; `layer` (zone matches if it is on that layer); `bbox` (zone bbox overlaps); `zone_kind` (`copper|rule_area|all`, default `all`).
- **Output:** `count`, `zones[]` (zone shapes; `filled_area` in mm² when fill polygons are present, else null; rule areas have empty `net` and a `keepouts` object), `source`.
- **Side effects:** none.
- **Errors:** `invalid_argument` (bbox, layer).
- **KiCad versions:** same.
- **Aliases:** `query_zones`.
- **Scenarios:** SC-RTE-025, SC-RTE-028.

### `delete_zones`
- **Toolset:** routing · **Access:** write-live · **Board access class:** live_preferred
- **Annotations:** readOnlyHint false, destructiveHint true, idempotentHint false, openWorldHint false
- **Purpose:** Delete copper zones and/or rule areas by UUID in one step.
- **Input:** `board` (req); `uuids` (string[], req, ≥ 1); `dry_run` (default false); `expected_revision`.
- **Output:** applied: `deleted_count`, `deleted[]` (preimages: uuid, zone_kind, net, layers, name), `revision`, `changed`, `source`; dry run: `would_delete[]`.
- **Side effects:** One commit / write; read-back confirms absence.
- **Errors:** all-or-nothing: `not_found`, `invalid_argument` (`not_a_zone`; zones owned by a footprint cannot be deleted here, `reason: footprint_owned`), `plan_blocked` (`locked_item`), `readback_mismatch`.
- **KiCad versions:** same.
- **Aliases:** none.
- **Notes:** No `confirm` flag is needed, because UUID selection is explicit (same rule as `delete_vias`).
- **Scenarios:** SC-RTE-028.

### `refill_zones`
- **Toolset:** routing · **Access:** write-live · **Board access class:** live_preferred
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Recompute zone fills (A-RTE-20).
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `zone_uuids` | string[] | no | all | `fill`: only while the board is open in KiCad 10; `unfill`: live or file |
  | `timeout_seconds` | int | no | 120 | 10–1800 |
  | `expected_revision` | string | no | | File path |
- **Output:** `method` (`ipc` | `kicad_cli`), `zones_refilled` (count, or null when KiCad does not report it), `saved` (false live; true on the file path), `revision`, `changed`, `source`.
- **Side effects:** Live: KiCad refills; the board is not saved. File: kicad-cli refills and writes the board (see A-RTE-20). Live with `zone_uuids`: the tool saves the user's selection, selects exactly those zones, runs `RunAction("pcbnew.ZoneFiller.zoneFill")` (only the selected zones are refilled, one undo step) and restores the selection (`selection_not_restored` when it cannot). It reads the board back: a named zone left without fill copper is warned `zone_not_filled` when the board changed, and refused `unsupported_capability` (`reason: fill_not_applied`) when nothing changed.
- **Errors:** `kicad_unavailable`; `invalid_argument` (`not_a_zone`, `rule_area` for a `zone_uuids` entry); `not_found`; `unsupported_capability` (`zone_subset_refill` for `zone_uuids` on a closed board or on KiCad 9, or `fill_not_applied`; or `cli_zone_fill_save` when the installed kicad-cli cannot fill and save, or would write a newer format than the file's); `external_tool_failed`; `outcome_uncertain` if the file path cannot prove the result. A failed refill is always an error, never a success carrying a failure flag.
- **KiCad versions:** Live on 9 and 10. File path needs a kicad-cli that can refill and save in the board's own format generation.
- **Aliases:** none.
- **Notes:** A crashed fill is an error. No SWIG filler is used.
- **Scenarios:** SC-RTE-029.

### `create_netclass`
- **Toolset:** routing · **Access:** write-project-file · **Board access class:** project_file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Create or update a net class in `.kicad_pro` `net_settings.classes`, optionally assigning nets (A-RTE-09, A-RTE-10).
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `project` or `board` | string | yes (one) | | The `.kicad_pro` edited is the project's, or the board's sibling |
  | `name` | string | yes | | |
  | `clearance`, `track_width`, `via_diameter`, `via_drill`, `microvia_diameter`, `microvia_drill`, `diff_pair_width`, `diff_pair_gap`, `diff_pair_via_gap` | number | no | | mm, > 0; via drill < via diameter when both known after merge |
  | `priority` | int | no | new class: highest existing non-Default priority + 1 | Lower number ranks higher |
  | `nets` | string[] | no | | Assigned as `assign_net_to_class` does |
  | `expected_revision` | string | no | | Revision of `.kicad_pro` |
- **Output:** `netclass` (all fields as stored, plus `inherits[]` for fields left to Default), `created` (bool), `nets_assigned[]`, `nets_not_assigned[]` `{net, reason}`, `file`, `revision`, `changed`, `source` (`file`, or `live` when the class was changed in the project KiCad has open), `warnings`.
- **Side effects:** Atomic rewrite of `.kicad_pro` preserving all other keys and their order. Updating changes only the fields passed. A new non-Default class stores only the fields given (the rest inherit from Default). Writing `Default` always leaves it complete: missing keys are filled with KiCad's defaults (A-RTE-09) without overwriting present ones. The board file is never touched.
- **Errors:** `not_found` (no `.kicad_pro`); `invalid_argument` (bad JSON root or `net_settings`, bad numbers); `conflict` (revision). Nets that are not on the board are reported in `nets_not_assigned` (not an error).
- **KiCad versions:** 9 and 10 (classes in the project file). While KiCad's PCB editor holds the project, see "Open project" below; the file is never written then (owner ruling, DECISIONS.md "Owner rulings", 2026-12-16).
- **Open project (KiCad 10.0.9 and later):** the class is changed in KiCad through its API (capability `ipc_netclasses`): the tool reads KiCad's classes (`GetNetClasses`), applies the same rules as the file route to them (priority, drill below diameter, tuning profile known to the project file), sends only that class (`SetNetClasses`, merge mode, type explicit) and reads it back. Fields KiCad does not report (microvia sizes, schematic line style) are shown from the saved file. `revision` is then a live revision of KiCad's classes (`l1:`), and `expected_revision` is checked against it. `source: live`; the `.kicad_pro` is not written until the user saves the board in KiCad (warning `project_unsaved_in_kicad`), and KiCad's Undo does not take the change back (warning `netclass_change_not_undoable`). A change that sends nothing (all values already as asked) returns `changed: false`. A read back that differs fails `readback_mismatch`; a lost reply `outcome_uncertain`; a KiCad without the commands `unsupported_capability` (`ipc_netclasses`). Refused with `not_permitted` (`file_open_in_kicad`), before anything is sent: KiCad 10.0.8 and older or an unknown version (fields `capability: ipc_netclasses`, `required_version: "10.0.9"`, `detected`; on 10.0.6 a save after `SetNetClasses` hung KiCad), and a request with `nets`, `microvia_diameter`, `microvia_drill` or `schematic.line_style`, which the API cannot carry (the message names which).
- **Aliases:** none.
- **Notes:** Only the given values are stored, so the class keeps inheriting from Default. The Default class is kept complete. A field cannot be cleared live (KiCad keeps a value left out of the message), which this tool never needs.
- **Scenarios:** SC-RTE-030, SC-RTE-031.

### `get_netclasses`
- **Toolset:** routing · **Access:** read · **Board access class:** project_file
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Read every net class with resolved settings, patterns and the board nets each class matches.
- **Input:** `project` or `board` (one req); `board_source` (default `auto`; for the net list only); `include_nets` (bool, default true).
- **Output:** `file`, `count`, `netclasses[]` `{name, is_default, priority, clearance, track_width, via_diameter, via_drill, microvia_diameter, microvia_drill, diff_pair_width, diff_pair_gap, inherits[], patterns[], matched_nets[], missing_fields[] (Default only)}`, `nets_on_board` (count or null), `orphan_patterns[]` (naming a class that does not exist), `unmatched_patterns[]` (existing class, no board net matches; null when nets are unavailable), `explicit_assignments` (the `netclass_assignments` map as stored), `sources` (`definitions: project_file`, `nets: live|saved_board|null`).
- **Side effects:** none. KiCad need not run. When the nets came from KiCad's open board, warning `unsaved_editor_changes_not_included`: the definitions are the saved file's, without class changes made in KiCad since.
- **Errors:** `not_found` (no project file); `invalid_argument` (malformed JSON).
- **KiCad versions:** 9 and 10.
- **Aliases:** none.
- **Scenarios:** SC-RTE-030, SC-RTE-032.

### `assign_net_to_class`
- **Toolset:** routing · **Access:** write-project-file · **Board access class:** project_file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Put one or more nets into an existing net class by writing exact-match `netclass_patterns` entries (A-RTE-10).
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `project` or `board` | string | yes (one) | | |
  | `net` | string | one of | | |
  | `nets` | string[] | one of | | Batch form |
  | `netclass` | string | yes | | Must exist |
  | `allow_absent_net` | bool | no | false | Write the pattern even when the net is not (yet) on the board |
  | `expected_revision` | string | no | | |
- **Output:** `results[]` `{net (resolved name), pattern, assigned, already_assigned, previous_class|null}`, `netclass`, `file`, `revision`, `changed`, `warnings` (e.g. `explicit_assignment_differs` when `netclass_assignments` from the schematic names another class for the net).
- **Side effects:** Atomic `.kicad_pro` write. An existing exact-match entry for the net (in any escape form) is moved to the new class instead of adding a second one. No write when nothing changes.
- **Errors:** `not_found` (class, with a hint to `create_netclass`; net unless `allow_absent_net`; project file). All-or-nothing for `nets`. `not_permitted` (`file_open_in_kicad`) while KiCad has the project open, on every release: KiCad's API has no field for patterns or assignments (the message says so).
- **KiCad versions:** 9 and 10.
- **Aliases:** none.
- **Notes:** We write only the pattern, not `netclass_assignments`, because KiCad rebuilds that map from schematic directives on sync. Regex metacharacters and braces are escaped so the entry matches exactly one net.
- **Scenarios:** SC-RTE-033, SC-RTE-034.

### `set_net_color`
- **Toolset:** routing · **Access:** write-project-file · **Board access class:** project_file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Set or clear a net's display colour in `.kicad_pro` `net_settings.net_colors`. No effect on rules.
- **Input:** `project` or `board` (one req); `net` (req); `color` (`#RRGGBB` or `RRGGBB`; required unless `clear`); `clear` (bool, default false); `allow_absent_net` (default false); `expected_revision`.
- **Output:** `net`, `color` (KiCad form `rgb(r, g, b)` or null when cleared), `file`, `revision`, `changed`, `warnings`. Refused with `not_permitted` (`reason: file_open_in_kicad`) while KiCad has the project open, on every release: KiCad's API cannot set net colours.
- **Side effects:** Atomic `.kicad_pro` write; clearing removes the key; a null `net_colors` map is replaced by an object.
- **Errors:** `invalid_argument` (bad hex, both or neither of `color`/`clear`); `not_found` (net unless allowed; project file).
- **KiCad versions:** 9 and 10.
- **Aliases:** none.
- **Scenarios:** SC-RTE-035.

### `copy_routing_pattern`
- **Toolset:** routing · **Access:** write-live · **Board access class:** live_preferred
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Replicate the tracks, arcs and vias of a source area onto a destination, either by region and offset or by matching footprint groups with automatic net mapping (A-RTE-11).
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `source_region` | `{x1,y1,x2,y2}` | mode A | | Region mode |
  | `destination` | `{x, y}` | mode A | | Where corner (`x1`,`y1`) of the region lands |
  | `source_references` | string[] | mode B | | Group mode |
  | `target_references` | string[] | mode B | | Same length and order |
  | `margin` | number | no | 0.5 | Mode B: grow the source pads' bounding box by this to form the region, mm |
  | `net_map` | object | no | | Source net → destination net. Mode B: overrides the derived map |
  | `include_vias` | bool | no | true | |
  | `track_width` | number | no | | Override width of copied tracks |
  | `dry_run` | bool | no | true | |
  | `expected_plan_revision` | string | when applying | | |
  Exactly one mode.
- **Output:** `mode`, `offset {x, y}`, `net_map_used`, `planned[]` / `created[]` (track and via shapes with new UUIDs), `copied_tracks`, `copied_vias`, `partly_inside_not_copied`, `skipped_duplicates`, `skipped_net_filter`, `plan_revision`, `revision`/`changed` when applied, `source`.
- **Side effects:** Applied: one commit / write; copies are unlocked, keep layer, width (unless overridden), via size, drill, type and layer pair.
- **Errors:** `invalid_argument` (both or neither mode; any of the region/destination coordinates missing; array length mismatch; duplicate references); `not_found` (reference, net in `net_map`); `plan_blocked` with codes `inconsistent_target_offset` (target footprints are not all displaced by the same vector, or differ in rotation/side from their sources), `net_map_conflict` (a source net maps to two destination nets), `other_net_contact`, `nothing_to_copy` (only on apply); `stale_target`.
- **KiCad versions:** same.
- **Aliases:** none.
- **Notes:** The tool honours the write gate, copies vias, keeps via layer pairs, derives the net map from the matched source and target footprint references, and copies only the selected region. It works whatever the file's indentation. Selection is "fully inside". Plan/apply is used because the change touches connectivity.
- **Scenarios:** SC-RTE-036, SC-RTE-037.

---

## Toolset: `autoroute`

Flow: `check_freerouting` → `export_specctra_dsn` → `route_specctra_dsn` → `plan_specctra_ses_import` → `apply_specctra_ses` → `refill_zones` (if planes or pours) → `run_drc`. `autoroute` runs the chain in one call.

The Freerouting JAR is located by A-RTE-13. Its path may be fixed with the `OKM_FREEROUTING_JAR` environment variable or the user config key `freerouting.jar_path` (config.md). Freerouting is always started with its anonymous usage and analytics reporting disabled, GUI off, and any network listener bound to loopback only.

### `check_freerouting`
- **Toolset:** autoroute · **Access:** external · **Board access class:** n/a
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Report whether local autorouting is possible and which interface will be used.
- **Input:** `jar_path` (string, optional; used only if it exists, no fallback search when given); `probe_mcp` (bool, default true: also start Freerouting's headless MCP server and check its job tools).
- **Output:** `ready` (bool: a JAR was found, a Java meeting its requirement runs, and at least one interface works), `engine_found`, `jar_path|null`, `jar_source` (`argument|env|config|search`), `java {found, path, version, required_major, version_ok}`, `freerouting_version|null`, `interfaces {cli: bool, mcp: bool|null}`, `mcp {available, server_protocol_version, tool_count, missing_tools[]}|null`, `preferred_interface` (`mcp|cli|none`), `diagnostics[]`, `stderr_tail` (last 4000 bytes, only on a failed probe), `note`.
- **Side effects:** Runs `java -version`, `java -jar <jar> --version` (10 s each), and with `probe_mcp` a short-lived headless child (shut down within 3 s; always reaped).
- **Errors:** none for missing components (they are reported); `invalid_argument` for a `jar_path` that is not a `.jar`.
- **KiCad versions:** n/a. PCM install locations for KiCad 8, 9, 10 are searched.
- **Aliases:** none.
- **Notes:** Container (Docker/Podman) execution is not offered in this version (open question). The required Java version is read from the JAR rather than assumed.
- **Scenarios:** SC-RTE-038, SC-RTE-039.

### `export_specctra_dsn`
- **Toolset:** autoroute · **Access:** write-file · **Board access class:** live_preferred
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Write a Specctra DSN file for the board, tied to the board revision it was made from and byte-stable for the same input, together with a manifest that maps DSN names back to board objects; uses OKM's own exporter (A-RTE-15, A-RTE-16).
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `board_source` | enum | no | `auto` | Live snapshot or saved file |
  | `output` | string | yes | | New `.dsn` path; must not exist |
  | `manifest_output` | string | no | `<output>.okm.json` | New file; ≠ `output` |
  | `route_nets` | string[] | no | all | Wildcard patterns of nets to route |
  | `exclude_nets` | string[] | no | | Wildcard patterns removed after `route_nets` |
  | `zone_policy` | enum `refuse|ignore` | no | `refuse` | Copper zones outside plane layers |
  | `custom_rules_policy` | enum `refuse|ignore` | no | `refuse` | When a `.kicad_dru` exists |
- **Output:** `method: "okm_exporter"`, `output`, `manifest_output`, `source_sha256`, `board_revision`, `component_count`, `pad_count`, `net_count`, `routed_net_count`, `nets_left_out[]`, `routing_class_count`, `copper_layers[]`, `plane_layers[]`, `fixed_wiring {tracks, vias}`, `keepouts_added`, `copper_edge_clearance {value, source}`, `warnings` (ignored zones, ignored custom rules), `source`.
- **Side effects:** Writes the DSN and the manifest as a pair, each create-new and atomic; if the second write fails the first is removed. The board is never changed.
- **Errors:** `conflict` (an output exists); `invalid_argument` (extensions; manifest = output); `plan_blocked` (`unsupported_profile`, with one reason per violated profile rule, e.g. `unlocked_routing`, `routed_arc`, `zone_present`, `custom_rules_present`, `layer_count`, `pad_shape`, `missing_netclass_rules`, `pad_too_close_to_edge`, `outline_not_closed`); `stale_target` (board changed during capture); `kicad_unavailable` (live requested).
- **KiCad versions:** 9 and 10 boards. Live capture uses KiCad's board serialisation over IPC.
- **Aliases:** `export_dsn`.
- **Notes:** Only OKM's exporter is in scope; KiCad's built-in exporter (reachable only through pcbnew or a GUI plugin bridge) is not used, so the `native_bridge_mode` option is not offered (it needs a KiCad plugin; OQ-03). Net selection is part of the export. The profile covers 2 or 4 copper layers, inner power planes, more pad shapes, arcs in the outline and multi-outline keepouts.
- **Scenarios:** SC-RTE-040, SC-RTE-041, SC-RTE-042.

### `route_specctra_dsn`
- **Toolset:** autoroute · **Access:** external · **Board access class:** n/a
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Route a DSN with the local Freerouting and write a new SES file (A-RTE-14).
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `dsn` | string | yes | | Existing `.dsn` |
  | `ses_output` | string | yes | | New `.ses`; must not exist |
  | `jar_path` | string | no | discovery | |
  | `interface` | enum `auto|mcp|cli` | no | `auto` | `auto` = `mcp` when available, else `cli` |
  | `max_passes` | int | no | Freerouting default | 1–100 |
  | `optimizer_enabled` | bool | no | Freerouting default | |
  | `job_timeout_seconds` | int | no | derived (A-RTE-14) | 0 = no router budget; 1–86400 |
  | `overall_timeout_seconds` | int | no | 900 | 10–86400; hard limit, child killed |
  | `signal_layers` | string[] | no | all copper | `cli` only: other copper layers get no tracks (vias still pass) |
  | `layer_trace_costs` | object layer → number | no | | `cli` only |
  | `router_settings` | object | no | | `cli` only: extra `--router.<key>=<value>` options (A-RTE-14 validation) |
  | `threads` | int | no | Freerouting default | |
- **Output:** `ses_output`, `ses_bytes`, `interface_used`, `engine {jar_path, version, execution: "local"}`, `final_state` (`COMPLETED`), `time_budget_reached` (bool or null if unknown), `settings_applied` (each requested setting with `honoured: true|false|unknown`), `router_settings_rejected[]`, `elapsed_seconds`, `diagnostics_path|null`.
- **Side effects:** Spawns Freerouting (loopback only, analytics off, GUI off); writes the SES via a hidden temporary sibling and a create-new rename; writes `<ses_output>.stderr.txt` only when the engine wrote to stderr; always terminates the child.
- **Errors:** `not_found` (JAR, DSN); `conflict` (output exists); `invalid_argument` (ranges, extensions, `cli`-only options with `interface: mcp`, bad `router_settings`); `unsupported_capability` (`mcp` requested but not available; a requested job setting the MCP interface cannot apply); `external_tool_failed` (job FAILED/CANCELLED, non-zero exit, timeout, SES empty, over 512 MiB, or not a Specctra `session`). Temporary files are removed on every failure.
- **KiCad versions:** n/a.
- **Aliases:** none.
- **Notes:** Both Freerouting's headless job API and its command line are supported behind `interface`, so older Freerouting builds without the MCP server still work.
- **Scenarios:** SC-RTE-043, SC-RTE-044.

### `plan_specctra_ses_import`
- **Toolset:** autoroute · **Access:** read · **Board access class:** live_preferred
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Validate a routed SES against its manifest and the current board, and return exactly what would be created. Nothing is changed (A-RTE-17).
- **Input:** `board` (req); `board_source` (default `auto`); `ses` (req, `.ses`); `manifest` (req).
- **Output:** `plan_revision`, `source_sha256`, `session_id`, `track_count`, `arc_count`, `via_count`, `tracks[]`, `arcs[]`, `vias[]` (planned shapes with net, layer, width / diameter, drill), `preserved_locked_routing {tracks, vias}`, `width_rules_checked` (count), `copper_edge_check {clearance, min_found, passed}`, `plane_layers[]`, `nets_routed`, `nets_unrouted[]`, `mutated: false`, `source`.
- **Side effects:** none.
- **Errors:** `stale_target` (board revision differs from the manifest; locked inventory changed); `invalid_argument` (manifest or SES structure invalid, with the first failing rule and its location); `plan_blocked` (`wire_below_netclass_width`, `copper_off_board`, `copper_edge_clearance`, `placement_changed`, `unknown_net`, `no_route_primitives`); `kicad_unavailable`.
- **KiCad versions:** 9 and 10.
- **Aliases:** none.
- **Scenarios:** SC-RTE-041, SC-RTE-045, SC-RTE-046.

### `apply_specctra_ses`
- **Toolset:** autoroute · **Access:** write-live · **Board access class:** live_preferred
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Apply a validated SES as one step and gate it with DRC on a candidate copy; roll back if the gate fails (A-RTE-18).
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `ses` | string | yes | | |
  | `manifest` | string | yes | | |
  | `expected_plan_revision` | string | yes | | From `plan_specctra_ses_import` |
  | `drc_gate` | enum `imported_errors|none` | no | `imported_errors` | `imported_errors`: any error-severity violation naming an imported item rolls back |
  | `candidate_output` | string | no | | New `.kicad_pcb` path to keep the DRC'd candidate; must not exist (nor its `.drc.json` sibling) |
  | `expected_revision` | string | no | | File path |
- **Output:** `created_count`, `track_count`, `arc_count`, `via_count`, `created_uuids[]`, `preserved_locked_routing`, `readback: "exact_count_match"`, `drc {gate, clean: bool|null, violations, unconnected_items, schematic_parity: null, imported_item_errors, zones_refilled, report_path|null}`, `schematic_parity_note`, `candidate_output|null`, `next_step` (e.g. `refill_zones` when planes exist), `saved` (false live), `revision`, `changed`, `source`.
- **Side effects:** Live: one commit named for the import; never saves the board. File (board closed): the board file is replaced atomically only after the gate passes. A temporary candidate board plus copies of `.kicad_pro`/`.kicad_dru` are written in a private temp dir (or `candidate_output`) for kicad-cli DRC.
- **Errors:** `stale_target` (plan revision differs; board changed between snapshots); `conflict` (candidate exists; file revision); `plan_blocked` (`drc_gate_failed`, listing the violations; the import has been rolled back); `readback_mismatch` (counts differ; rolled back); `outcome_uncertain` (rollback could not be proven: names what remains); `external_tool_failed` (DRC could not run: rolled back, because an unchecked import fails the gate).
- **KiCad versions:** 9 and 10.
- **Aliases:** `import_ses`.
- **Notes:** A DRC gate with rollback protects the board. Manifest-driven creation adds only new items with exact names and drills, and never deletes existing copper, so no repairs are needed afterwards. Parity is not judged here (`schematic_parity: null`, `clean` false or null) because the candidate is a copy without its schematic context.
- **Scenarios:** SC-RTE-041, SC-RTE-047, SC-RTE-048.

### `autoroute`
- **Toolset:** autoroute · **Access:** write-live · **Board access class:** live_preferred
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** One-shot autorouting: export, route (once or best of N), plan and, unless `apply: false`, apply with the DRC gate (A-RTE-19).
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `apply` | bool | no | true | false: stop after planning and return artifact paths and `plan_revision` for `apply_specctra_ses` |
  | `attempts` | int | no | 1 | 1–10; best of N |
  | `pass_schedule` | int[] | no | 50, 60, 65, 70, 75, 80, 85, 90, 55, 95 | `max_passes` per attempt, cycled; ignored when `attempts` = 1 |
  | `max_passes` | int | no | 20 | single attempt |
  | `attempt_timeout_seconds` | int | no | 300 | per attempt |
  | `job_timeout_seconds` | int | no | derived | as `route_specctra_dsn` |
  | `target_nets` | string[] | no | | Critical nets for scoring |
  | `route_nets`, `exclude_nets`, `zone_policy`, `custom_rules_policy` | | no | | As `export_specctra_dsn` |
  | `signal_layers`, `layer_trace_costs`, `router_settings`, `interface`, `jar_path` | | no | | As `route_specctra_dsn` |
  | `drc_gate` | enum | no | `imported_errors` | |
  | `keep_artifacts` | string | no | | Directory to copy DSN, manifest, every attempt's SES and the best SES into; must exist |
  | `expected_revision` | string | no | | |
- **Output:** `applied` (bool), `attempts[]` `{attempt, max_passes, elapsed_seconds, ok, score, nets_routed, wires, vias, targets_found, targets_missing, time_budget_reached, error|null}`, `best_attempt`, `best_score`, `plan` (summary of `plan_specctra_ses_import`), `plan_revision`, `apply_result` (as `apply_specctra_ses` output) or null, `artifacts` `{dsn, manifest, ses}` (kept paths or null), `nets_left_out[]`, `elapsed_seconds`, `source`.
- **Side effects:** Temporary staging dir (removed unless `keep_artifacts`); Freerouting children; with `apply`, the same effects as `apply_specctra_ses`.
- **Errors:** union of the step tools; `external_tool_failed` when every attempt failed (each attempt's error listed). A timed-out attempt is recorded and skipped when other attempts exist.
- **KiCad versions:** 9 and 10.
- **Aliases:** none.
- **Notes:** An attempt that times out is skipped; the best-of-N run continues with the good attempts. The exporter writes the effective rules into the DSN rather than handing `.kicad_dru` to Freerouting.
- **Scenarios:** SC-RTE-049, SC-RTE-050.


---

## Inventory-derived additions

These entries close the gaps found when the KiCad feature inventory (`docs/kicad-feature-inventory.md`) was mapped onto this catalogue. They are verified against this spec, KiCad-written fixture files and `kicad-cli` oracles (DRC, `pcb export stats`).

| Toolset | New tools | Extended tools |
|---|---|---|
| `routing` | 11: `edit_zone`, `set_teardrops`, `cleanup_tracks`, `edit_track_geometry`, `get_board_connected_items`, `edit_board_net`, `set_tuning_pattern`, `set_tuning_profile`, `get_net_lengths`, `set_component_classes`, `add_copper_thieving` | `add_via`, `modify_vias`, `route_trace`, `modify_trace`, `add_zone`, `list_zones`, `refill_zones`, `add_rule_area`, `create_netclass`, `assign_net_to_class` |

With these, the `routing` toolset has 37 tools (`autoroute` unchanged at 6). `route_path`, added later (decision log 2026-12-19), makes it 38.

### Rules that apply to every addition (owner rulings, DECISIONS.md 2026-12-16)

- **Files KiCad has open.** No tool here writes a `.kicad_pcb`, `.kicad_pro` or `.kicad_dru` on disk while KiCad holds it (lock file present, or IPC reports the document open). `live_preferred` tools make the change through IPC instead. Where IPC does not cover the change (any `file_only` or `project_file` tool, or a `live_preferred` tool whose change needs a missing IPC capability), the call fails with `not_permitted` (`reason: file_open_in_kicad`, `path`, hint "Close <file> in KiCad and retry"). There is no override. This replaces, for these entries, the `unsafe_file_fallback` and `project_open_in_kicad` outcomes used by older entries.
- **KiCad 10-only file features** (via protection, backdrill, post-machining, tuning profiles, zone per-layer overrides, PCB component-class assignment rules, pad-to-die delay): on a board or project in KiCad 9 format the tool fails with `unsupported_capability` (`capability: fmt_…`, `required_version: "10"`) and writes nothing. OKM never upgrades the file to make room. Reads of these features on 9 files return empty values (`null` / `[]`), not errors.
- **KiCad 11.** Unknown tokens on items that these tools rewrite are preserved. Any 11-only IPC path (for example tuning-pattern objects or async refill) is used only when the capability probe reports it; nothing here requires 11.
- **Version-sensitive tokens.** The exact S-expression tokens for KiCad 10 objects (via post-machining, protection, generators, tuning profiles) are not in KiCad's published format pages. They live in the version table (00-architecture §4.3), are derived from files written by KiCad 10 itself, and are covered by round-trip tests (A-INV-RTE-08).

---

### `edit_zone`
- **Toolset:** routing · **Mode class:** write · **Access:** write-live · **Board access class:** live_preferred
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Change the properties or outline of one existing copper zone: layers, net, priority, clearances, pad connection and thermal reliefs, island removal, hatched fill, corner smoothing and per-layer overrides.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `uuid` | string | yes | | A copper zone (rule areas are refused: `invalid_argument`, `reason: is_rule_area`; use `add_rule_area`/`delete_zones`) |
  | `outline` | array of `{x, y}` | no | | Replaces the outer outline; ≥ 3 vertices, simple polygon, mm. Existing cut-outs are kept only if they still lie inside; otherwise `invalid_argument` (`reason: cutout_outside_outline`) |
  | `layers` | string[] | no | | ≥ 1 enabled copper layers; a multi-layer zone fills each listed layer |
  | `net` | string | no | | Must exist (convention 2); `""` makes the zone unconnected (no net) |
  | `name` | string | no | | |
  | `priority` | int ≥ 0 | no | | |
  | `clearance` | number ≥ 0 | no | | mm |
  | `min_width` | number > 0 | no | | mm |
  | `pad_connection` | enum `solid` \| `thermal` \| `thermal_tht_only` \| `none` | no | | `thermal_tht_only`: thermal reliefs on through-hole pads, solid on SMD |
  | `thermal_gap` | number ≥ 0 | no | | relief gap, mm |
  | `spoke_width` | number > 0 | no | | relief spoke width, mm |
  | `island_removal` | enum `always` \| `never` \| `below_area` | no | | |
  | `min_island_area` | number > 0 | no | | mm²; required with `below_area` |
  | `fill_mode` | enum `solid` \| `hatch` | no | | |
  | `hatch` | object | no | | `{orientation (deg), width (mm), gap (mm), smoothing_level 0..3, smoothing_ratio 0..1, min_hole_area (mm²), border: "hatch"\|"solid"}`; used when `fill_mode: hatch` |
  | `corner_smoothing` | enum `none` \| `chamfer` \| `fillet` | no | | |
  | `corner_radius` | number ≥ 0 | no | | chamfer distance or fillet radius, mm |
  | `layer_overrides` | object | no | | KiCad 10 (`fmt_zone_layer_override`): `{<layer>: {hatch_offset: {x, y}}}`; keys must be in `layers` |
  | `locked` | bool | no | | |
  | `refill` | bool | no | true | Live path: refill this zone after the change (a separate operation; failure is a warning) |
  | `expected_revision` | string | no | | |

  At least one property field must be given (`invalid_argument`, `reason: nothing_to_change`).
- **Output:** `zone` (zone shape from read-back, extended with `pad_connection`, `thermal_gap`, `spoke_width`, `island_removal`, `min_island_area`, `fill_mode`, `hatch`, `corner_smoothing`, `corner_radius`, `layer_overrides`), `refilled`, `revision`, `changed`, `source`, `warnings` (file path: fill now stale, `zone_unfilled`).
- **Side effects:** One commit (live) or one atomic board write (file). File edits drop the zone's stored fill polygons, because they no longer match; run `refill_zones`.
- **Errors:** `not_found` (zone, net); `invalid_argument` (geometry, enum, `min_island_area` missing, override layer not in `layers`, non-copper layer); `plan_blocked` (`locked_item` when the zone is locked and `locked` is not being set to false in the same call); `unsupported_capability` (`layer_overrides` on a KiCad 9 board, `capability: fmt_zone_layer_override`, `required_version: "10"`; live path lacking `ipc_zone_layer_override`); `not_permitted` (`file_open_in_kicad` when KiCad holds the file and the live path cannot make this change).
- **KiCad versions:** 10: file and IPC (zone settings types incl. `ZoneLayerOverride`, `ZoneCornerSmoothingMode`, `HatchFillSettings`). 9: file and IPC for every field except `layer_overrides` (10 only; `unsupported_capability`); corner smoothing over IPC is capability-probed (`ipc_zone_corner_smoothing`), and if missing on a live 9 board the call is `unsupported_capability` rather than a file write. 11: unknown zone tokens preserved.
- **Algorithm:** A-INV-RTE-09.
- **Covers:** F-PCB-ZONE-003, F-PCB-ZONE-004, F-PCB-ZONE-005, F-PCB-ZONE-006, F-PCB-ZONE-007, F-PCB-ZONE-008 (priorities), F-PCB-ZONE-010.
- **Aliases:** none.
- **Scenarios:** SC-INV-RTE-001, SC-INV-RTE-002, SC-INV-RTE-003.

### `set_teardrops`
- **Toolset:** routing · **Mode class:** write · **Access:** write-live · **Board access class:** live_preferred
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Add or remove teardrops in bulk on pads, vias and track-to-track junctions selected by a scope, like KiCad's Edit Teardrops dialog.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `action` | enum `add` \| `remove` | yes | | |
  | `scope` | object | no | all of `pads`, `vias` | `{pads: bool, vias: bool, track_to_track: bool, smd_pads: bool, round_shapes: bool, rect_shapes: bool, nets: string[], netclasses: string[], references: string[], include_locked: bool}`; A-INV-RTE-07 |
  | `params` | object | no | board teardrop defaults | per shape class `{max_length, max_width_ratio (0..1), length_ratio (0..1), curve_points 0..10, prefer_zone_connection: bool, allow_two_segments: bool}`; lengths mm |
  | `dry_run` | bool | no | true | |
  | `expected_plan_revision` | string | no | | required with `dry_run: false` |
  | `expected_revision` | string | no | | |

- **Output:** `plan` (`targets[]` `{kind: pad|via|track_junction, uuid, reference?, pad?, net, current: on|off, after: on|off}`, counts per kind), `plan_revision`; on apply also `changed_count`, `revision`, `changed`, `source`, `warnings` (`refill_needed`: teardrop copper is generated at zone-fill time).
- **Side effects:** Apply sets or clears the per-pad and per-via teardrop flags and parameters in one commit or one file write. Teardrop copper itself is created by KiCad when zones are filled (`refill_zones`).
- **Errors:** `invalid_argument` (empty scope, ratios outside 0..1); `not_found` (named net, class or reference); `stale_target`; `not_permitted` (`file_open_in_kicad`, when the live path lacks `ipc_pad_teardrop`).
- **KiCad versions:** 9 and 10: file route (per-pad/via teardrop blocks exist in both). 10: live route through the pad/via teardrop settings types (`ipc_pad_teardrop`); on a live 9 board without that capability the call refuses (`unsupported_capability`), it never edits the open file. Track-to-track teardrops use the board's teardrop defaults (`set_board_setup` section `teardrop_defaults`).
- **Algorithm:** A-INV-RTE-07.
- **Covers:** F-PCB-TEAR-003.
- **Aliases:** none.
- **Scenarios:** SC-INV-RTE-004.

### `cleanup_tracks`
- **Toolset:** routing · **Mode class:** write · **Access:** write-live · **Board access class:** live_preferred
- **Annotations:** readOnlyHint false, destructiveHint true, idempotentHint true, openWorldHint false
- **Purpose:** Find and optionally remove routing debris: tracks that short two nets, redundant vias, dangling track ends, zero-length segments, tracks wholly inside a pad, and collinear segments that can be merged (KiCad's Cleanup Tracks & Vias).
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `checks` | enum[] | no | all except `shorts` | `shorts` (delete tracks whose copper joins two different nets), `redundant_vias` (via whose connected copper exists on one layer only, or duplicate via at the same point and net), `dangling_tracks` (track end touching nothing, repeated until stable), `zero_length`, `track_in_pad` (segment fully inside one pad of its net), `merge_collinear` (consecutive collinear segments, same net, width and layer, with no third item at the shared point) |
  | `nets` | string[] | no | all | restrict to these nets |
  | `include_locked` | bool | no | false | locked items are reported but kept unless true |
  | `dry_run` | bool | no | true | |
  | `expected_plan_revision` | string | no | | |
  | `expected_revision` | string | no | | |

- **Output:** `plan.findings[]` `{check, uuids[], net, layer, position, action: delete|merge|keep_locked}`, counts per check, `plan_revision`; on apply `deleted[]`, `merged[]` (`{removed_uuids[], new_uuid}`), `revision`, `changed`, `source`.
- **Side effects:** Apply: one commit or one atomic write. Merging replaces the segment chain by one new segment (new UUID). Nothing else moves.
- **Errors:** `invalid_argument` (unknown check); `not_found` (net); `stale_target`; `not_permitted` (`file_open_in_kicad` when the live path is unavailable but KiCad holds the file).
- **KiCad versions:** same on 9 and 10 (file and IPC create/delete). Pure-Python geometry; no KiCad algorithm is invoked.
- **Algorithm:** A-INV-RTE-01 (uses A-INV-RTE-03 connectivity).
- **Covers:** F-PCB-TRK-009.
- **Aliases:** none.
- **Scenarios:** SC-INV-RTE-005.

### `edit_track_geometry`
- **Toolset:** routing · **Mode class:** write · **Access:** write-live · **Board access class:** live_preferred
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Reshape existing tracks while keeping them connected: fillet or chamfer the corner between two segments, break a segment at a point, or merge a chain of segments into one.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `operation` | enum `fillet` \| `chamfer` \| `break` \| `merge` | yes | | |
  | `uuids` | string[] | yes | | `fillet`/`chamfer`: pairs of segments meeting at a shared end (or `corners` mode below); `break`: one segment or arc; `merge`: a connected collinear chain |
  | `corners` | enum `given_pairs` \| `all_in_selection` | no | `given_pairs` | `all_in_selection`: every corner formed by the listed segments |
  | `radius` | number > 0 | no | | fillet radius, mm; required for `fillet` |
  | `distance` | number > 0 | no | | chamfer setback along each segment, mm; required for `chamfer` |
  | `point` | `{x, y}` | no | | `break` position; must lie on the track within 0.001 mm |
  | `expected_revision` | string | no | | |

- **Output:** `created[]`, `modified[]`, `deleted[]` (track shapes), `skipped[]` `{uuids, reason: angle_too_small|segment_too_short|not_adjacent|different_width|different_layer}`, `revision`, `changed`, `source`.
- **Side effects:** One commit or one atomic write. Fillets add one arc track per corner and shorten the two segments; chamfers add one segment. Same net, width and layer as the originals.
- **Errors:** `invalid_argument` (missing radius/distance/point, point off track); `not_found` (uuid); `plan_blocked` (`locked_item`, `other_net_contact` for the new copper); `not_permitted` (`file_open_in_kicad`).
- **KiCad versions:** same on 9 and 10. Arc tracks are written as KiCad arc tracks (start, mid, end).
- **Algorithm:** A-INV-RTE-02.
- **Covers:** F-PCB-TRK-006, F-PCB-TRK-007 (break).
- **Aliases:** none.
- **Scenarios:** SC-INV-RTE-006, SC-INV-RTE-007.

### `get_board_connected_items`
- **Toolset:** routing · **Mode class:** read · **Access:** read · **Board access class:** live_preferred
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Everything galvanically connected to a starting item through copper (tracks, arcs, vias, pads, filled zones), as KiCad's "select connected" sees it.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `board_source` | enum `auto` \| `live` \| `saved` | no | `auto` | |
  | `start` | object | yes | | exactly one of `{uuid}`, `{reference, pad}`, `{x, y, layer}` (copper item under the point, 0.001 mm tolerance) |
  | `kinds` | enum[] | no | all | `track`, `arc`, `via`, `pad`, `zone` |
  | `through_zones` | bool | no | true | follow connections made through zone fills (uses stored fills; stale fills are reported) |
  | `limit` | int | no | 5000 | |

- **Output:** `start` (resolved item), `net`, `items[]` `{uuid, kind, layer|layers, net, reference?, pad?}`, `count`, `truncated`, `other_nets_touched[]` (copper of another net reached: a short), `fills_stale` (bool), `source`, `method: ipc|okm_graph`.
- **Side effects:** none.
- **Errors:** `invalid_argument` (zero or several start forms); `not_found` (start item, nothing under point).
- **KiCad versions:** 10 live: `GetConnectedItems` (`ipc_connected_items`). 9 live and all saved boards: OKM's copper connectivity graph (A-INV-RTE-03) on the board read from KiCad (live serialisation) or the file. Results are equivalent within the documented limits (zone connectivity uses stored fills).
- **Algorithm:** A-INV-RTE-03.
- **Covers:** F-PCB-TRK-011.
- **Aliases:** none.
- **Scenarios:** SC-INV-RTE-008.

### `edit_board_net`
- **Toolset:** routing · **Mode class:** write · **Access:** write-live · **Board access class:** live_preferred
- **Annotations:** readOnlyHint false, destructiveHint true, idempotentHint true, openWorldHint false
- **Purpose:** Rename, delete or merge board nets by rewriting the net of every pad, track, arc, via, zone and copper graphic that carries it.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `action` | enum `rename` \| `delete` \| `merge` | yes | | |
  | `net` | string | yes | | existing net |
  | `new_name` | string | no | | `rename`: must not exist; `merge`: the existing target net |
  | `delete_copper` | bool | no | false | `delete`: when false and tracks/arcs/vias/zones carry the net, refuse; when true they are deleted and pads become unconnected |
  | `dry_run` | bool | no | true | |
  | `expected_plan_revision` | string | no | | |
  | `expected_revision` | string | no | | |

- **Output:** `plan` (`affected` counts per kind: `pad`, `track`, `via`, `zone`, `graphic`; `pads[]` `{reference, pad}`, `netclass_patterns_matching_old[]`, `schematic_mismatch: true` when a schematic exists and the change will make the board disagree with it), `plan_revision`; on apply `revision`, `changed`, `source`, `undo` (live), `warnings` (`schematic_parity`: run `update_pcb_from_schematic` or edit the schematic, else DRC parity will report it; `zone_unfilled` when a filled zone changed net; `api_rewrite_lossy` live when a footprint sent whole loses cosmetic details, as for footprint edits).
- **Side effects:** Apply: one commit (one undo step) or one atomic write. KiCad 9 boards: the net table entry is renamed, removed or merged too. Zones whose net changes lose their fill. Copper graphics on a deleted net stay, with no net. Net-class patterns and assignments in `.kicad_pro` are never edited, live or not (listed in `netclass_patterns_matching_old`).
- **Live (board open in KiCad 10):** all three actions. Tracks, arcs, vias, zones and copper graphics are updated with `UpdateItems`; KiCad creates the new net when an item names it. A pad's net is only accepted as part of its footprint (a pad sent alone is refused `ISC_INVALID_TYPE` on 10.0.6), so every footprint with a pad on the net is sent whole in the same commit. Read back: every changed item carries the new net and no item still carries the old name, else `readback_mismatch`.
- **Errors:** `not_found` (net, merge target); `conflict` (`rename` target exists, `reason: net_exists`); `plan_blocked` (`net_has_copper` for `delete` without `delete_copper`; `locked_item`; live `api_unrepresentable_item` when a footprint to re-send has something the API would lose); `stale_target`; `not_permitted` (`file_open_in_kicad` on a live board with a KiCad 9 net table, which the API cannot change); `readback_mismatch`.
- **KiCad versions:** 9: file (net table plus item net references); live refused (net table). 10: no net table; nets are item names; file and IPC. 11: same as 10 unless a net table is present.
- **Algorithm:** A-INV-RTE-12.
- **Covers:** F-PCB-TRK-012 (rename/delete).
- **Aliases:** none.
- **Scenarios:** SC-INV-RTE-009.

### `set_tuning_pattern`
- **Toolset:** routing · **Mode class:** write · **Access:** write-live · **Board access class:** live_preferred
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Create, update or delete length-tuning meanders (single track, differential pair, or diff-pair skew) on existing routing, to reach a target length, delay or skew; or rebuild every tuning pattern on the board.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `action` | enum `create` \| `update` \| `delete` \| `rebuild_all` | yes | | |
  | `kind` | enum `single` \| `diff_pair` \| `skew` | no | `single` | `create` only |
  | `uuid` | string | no | | existing pattern for `update`/`delete` |
  | `track` | string | no | | `create`: uuid of the straight segment to meander (`single`, `skew`: the segment of the shorter member) |
  | `pair_tracks` | `[string, string]` | no | | `create diff_pair`: the two parallel segments (P, N) |
  | `target` | object | no | | exactly one of `{length (mm)}`, `{delay (ps)}` (KiCad 10, needs a tuning profile for the net class), `{skew (mm) \| skew_delay (ps)}` (`skew` kind); absent: net-class or custom-rule target (`length`/`skew`/`delay` constraint) |
  | `tolerance` | number ≥ 0 | no | 0.1 mm or 1 ps | |
  | `spacing` | number > 0 | no | 3 × track width | meander pitch between parallel runs, mm |
  | `min_amplitude`, `max_amplitude` | number > 0 | no | 0.2, 2.0 | mm |
  | `corner_style` | enum `chamfer` \| `round` | no | `round` | |
  | `corner_radius_ratio` | number 0..1 | no | 1.0 | fraction of spacing |
  | `single_sided` | bool | no | false | meanders only on one side of the original path |
  | `side` | enum `left` \| `right` \| `auto` | no | `auto` | for `single_sided` |
  | `override_rules` | bool | no | false | use the given target instead of the rule target even when a rule exists |
  | `expected_revision` | string | no | | |

- **Output:** `pattern` `{uuid, kind, nets[], target, achieved_length|achieved_delay|achieved_skew, error, status: tuned|too_short|too_long|blocked, meander_count, amplitude, bbox}`, `rebuilt[]` (for `rebuild_all`), `revision`, `changed`, `source`, `warnings` (`clearance_limited`: amplitude reduced to stay clear of other copper; `target_from_rule`).
- **Side effects:** One commit or one write. The original segment is replaced by a KiCad tuning-pattern generator group that owns the generated meander tracks and arcs, so KiCad can still edit it in its GUI. `delete` restores a straight segment between the pattern's end points.
- **Errors:** `invalid_argument` (bad target combination, `delay` without a tuning profile, track not straight, pair tracks not parallel within 1°); `not_found` (uuid, track); `plan_blocked` (`locked_item`; `no_room` when even the minimum amplitude would contact other-net copper; `other_net_contact`); `unsupported_capability` (`delay`/`skew_delay` targets on a KiCad 9 board, `capability: fmt_tuning_profile`, `required_version: "10"`); `not_permitted` (`file_open_in_kicad` when the live path cannot create generator objects).
- **KiCad versions:** 9 and 10: file route writes generator objects in the version's own token form (A-INV-RTE-08 table; verified by round trip against KiCad-written meanders). Live 9/10: there is no IPC type for tuning patterns, so the tool creates the meander tracks inside a group through IPC and the generator wrapper cannot be created live: `action: create` live returns `warnings: [generator_not_created]` and plain grouped tracks unless `require_generator: true`, in which case it fails `not_permitted` (`file_open_in_kicad`). `rebuild_all` live (KiCad 10; KiCad 9 is refused `unsupported_capability`, `capability: ipc_run_action`, `required_version: "10"`): the tool finds the tuning generators in the editor's board (`SaveDocumentToString`, since `GetItems` has no generator type), saves the user's selection, selects exactly those generators (`AddToSelection`), runs `RunAction("pcbnew.Generator.regenerateSelected")` (one undo step; the generators keep their UUIDs and KiCad applies their stored parameters) and restores the selection (`selection_not_restored` when it cannot). It then reads the board back: `rebuilt[]` comes from the read-back (stored target, net length measured as `get_net_lengths` does, KiCad's `last_status`, amplitude, loop count and bbox of the members), and `changed` is true only when a pattern's copper or KiCad's recorded result changed. A rebuild that changed something warns `kicad_drew_pattern` (KiCad draws the meander in its own shape) and `redo_loses_pattern` (undo works, but redo after undo loses the generator: a KiCad issue). A pattern that was out of date before (recorded `tuned` at a length its target range rules out) and is unchanged afterwards is never reported as rebuilt: `unsupported_capability` (`reason: rebuild_not_applied`, `board_state: unchanged`, `not_rebuilt[]`) when nothing changed, `outcome_uncertain` (`board_state: changed`) when other patterns did change or a pattern is missing afterwards (`reason: patterns_missing`). A board without tuning patterns returns `rebuilt: []` without running the action. `expected_revision` is checked against the editor's board. Live parameter updates are not possible: the API cannot write generators. These actions are never offered through `run_editor_action` (view only). 11: `TuningPattern` objects over IPC are used when `ipc_tuning_pattern` is probed.
- **Additional input:** `require_generator` (bool, default false), see versions.
- **Algorithm:** A-INV-RTE-04, A-INV-RTE-05.
- **Covers:** F-PCB-TUNE-001, F-PCB-TUNE-002, F-PCB-TUNE-003, F-PCB-TUNE-004, F-PCB-TUNE-006.
- **Aliases:** none.
- **Scenarios:** SC-INV-RTE-010, SC-INV-RTE-011.

### `set_tuning_profile`
- **Toolset:** routing · **Mode class:** write · **Access:** write-project-file · **Board access class:** project_file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Create, update or delete a KiCad 10 tuning profile: per-layer track geometry and propagation delay used for time-domain tuning and delay rules, optionally computed from the board stackup.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `project` or `board` | string | yes | | resolves the `.kicad_pro` (and the board for stackup) |
  | `action` | enum `upsert` \| `delete` | yes | | |
  | `name` | string | yes | | profile name |
  | `kind` | enum `single` \| `differential` | no | `single` | |
  | `layers` | array | no | | `[{layer, width (mm), gap (mm, differential), target_impedance (Ω), delay_ps_per_mm}]`; any of width/gap/delay may be omitted when `compute_from_stackup` fills them |
  | `via_delays` | array | no | | `[{from_layer, to_layer, delay_ps}]`; omitted entries computed from stackup thickness (A-INV-RTE-05) when `compute_from_stackup` |
  | `compute_from_stackup` | enum `none` \| `delay` \| `width_and_delay` | no | `none` | `width_and_delay`: synthesise width (and gap) for `target_impedance` with `calc_transmission_line` models, then delay from εeff (A-CALC-03, A-CALC-08) |
  | `expected_revision` | string | no | | |

- **Output:** `profile` (as stored, with each computed value flagged `computed: true` and the model used), `netclasses_using[]`, `revision`, `changed`, `warnings` (`impedance_approximate`: closed-form models, not a field solver).
- **Side effects:** One atomic write of `.kicad_pro`. `delete` refuses while a net class references the profile unless `force: true`, which also clears those references (reported).
- **Errors:** `invalid_argument` (unknown/non-copper layer, gap missing for differential, non-positive values, impedance target unreachable within width 0.05–5 mm); `not_found` (profile on delete); `plan_blocked` (`profile_in_use`); `unsupported_capability` (project whose board/schematic files are KiCad 9 format: `capability: fmt_tuning_profile`, `required_version: "10"`); `not_permitted` (`file_open_in_kicad` while KiCad has the project open, on every release: KiCad's API cannot change tuning profiles, so neither a profile nor the net classes that `force` clears can be changed live).
- **Additional input:** `force` (bool, default false).
- **KiCad versions:** 10: file route (`.kicad_pro`). 9: refused as above. 11: profile keys not known to OKM are preserved on rewrite. No IPC route on 9/10.
- **Algorithm:** A-INV-RTE-10.
- **Covers:** F-PCB-TUNE-005.
- **Aliases:** none.
- **Scenarios:** SC-INV-RTE-012.

### `get_net_lengths`
- **Toolset:** routing · **Mode class:** read · **Access:** read · **Board access class:** live_preferred
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** KiCad's Net Inspector as data: per net, pad and via counts, routed length per layer, via length, pad-to-die length, total length and propagation delay, optionally per from-to pair.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `board_source` | enum | no | `auto` | |
  | `nets` | string[] | no | | |
  | `netclasses` | string[] | no | | |
  | `pattern` | string | no | | glob on net names |
  | `per_layer` | bool | no | true | |
  | `include_die_length` | bool | no | true | adds pad-to-die length/delay |
  | `include_via_length` | bool | no | true | via barrel length between the layers actually used, from the stackup |
  | `delay` | bool | no | true | delay from the net class tuning profile when present (10), else from εeff computed from the stackup (A-CALC-03), else `null` |
  | `from_to` | array | no | | `[{from: {reference, pad}, to: {reference, pad}}]`: length along the routed copper path between two pads (shortest path in the copper graph) |
  | `output` | string | no | | write a CSV with the table |

- **Output:** `nets[]` `{net, netclass, pad_count, via_count, track_length, per_layer: {layer: length}, via_length, die_length, total_length, delay_ps, delay_source: profile|stackup|none, unrouted: bool, tuning_target?: {kind, min, opt, max, status: in_range|short|long}}`, `from_to[]` `{from, to, length, delay_ps, path_found}`, `units: "mm"`, `source`, `output?`.
- **Side effects:** Writes `output` only when given.
- **Errors:** `not_found` (net, class, pad); `invalid_argument` (bad pattern).
- **KiCad versions:** 9 and 10, file and live (live via board serialisation over IPC). Pad-to-die delay and tuning profiles are KiCad 10; on 9 those fields are `null`. Results are compared in tests with KiCad's Net Inspector CSV export from fixture boards produced in the GUI by the fixture author.
- **Algorithm:** A-INV-RTE-05 (uses A-INV-RTE-03).
- **Covers:** F-PCB-INSP-004, F-PCB-TUNE-006, F-PCB-TUNE-007.
- **Aliases:** none.
- **Scenarios:** SC-INV-RTE-013.

### `set_component_classes`
- **Toolset:** routing · **Mode class:** write · **Access:** write-project-file · **Board access class:** project_file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Define component classes and the PCB-side rules that assign footprints to them automatically (by reference, footprint, side, rotation, field, sheet or a custom expression), for use in custom DRC rules and placement rule areas.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `project` | string | yes | | |
  | `action` | enum `upsert` \| `delete` \| `replace_all` | yes | | |
  | `classes` | array | yes | | `[{name, match: any|all, rules: [{by: reference|footprint|side|rotation|field|sheet|expression, pattern, field_name? (by field), value?}]}]`; for `delete` only `name` is read |
  | `expected_revision` | string | no | | |

  `pattern` uses KiCad's wildcard syntax for text keys; `side` takes `front|back`; `rotation` a number in degrees (±0.01); `expression` is a DRC-language condition, syntax-checked with the custom-rules parser (verification, A-VER-10).
- **Output:** `classes` (as stored), `matches` (when a board is found next to the project: per class, the footprints its rules match now), `revision`, `changed`, `warnings` (`class_used_in_rules`: a deleted class is referenced by `.kicad_dru` or rule areas).
- **Side effects:** One atomic write of `.kicad_pro`. Schematic-side assignment (Component Class field, directive labels on rule areas) is not changed; it is done with schematic tools.
- **Errors:** `invalid_argument` (empty name, unknown `by`, bad expression with line/column); `not_found` (class on delete); `unsupported_capability` (assignment `rules` on a KiCad 9 project: `capability: fmt_component_classes_pcb`, `required_version: "10"`; class names without rules are accepted on 9); `not_permitted` (`file_open_in_kicad` while KiCad has the project open).
- **KiCad versions:** 10: file route. 9: classes come only from the schematic; PCB rules refused as above. 11: unknown rule kinds preserved. Readable through `get_kicad_project_settings` section `component_classes`.
- **Algorithm:** A-INV-RTE-11.
- **Covers:** F-PCB-NC-005, F-SCH-NC-005 (class definitions).
- **Aliases:** none.
- **Scenarios:** SC-INV-RTE-014.

### `add_copper_thieving`
- **Toolset:** routing · **Mode class:** write · **Access:** write-live · **Board access class:** live_preferred
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Add copper-balancing (thieving) patterns of dots, squares or crosshatch to empty areas of chosen copper layers, as unconnected copper kept clear of all other copper, the board edge and keepouts.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `layers` | string[] | yes | | copper layers |
  | `region` | array of `{x, y}` | no | board outline | polygon limiting the pattern |
  | `pattern` | enum `dots` \| `squares` \| `crosshatch` | no | `dots` | |
  | `element_size` | number > 0 | no | 1.0 | dot diameter / square side / crosshatch line width, mm |
  | `pitch` | number > 0 | no | 2.0 | centre-to-centre, mm; must exceed `element_size` |
  | `stagger` | bool | no | true | offset alternate rows by half a pitch |
  | `clearance` | number ≥ 0 | no | 1.0 | to any other copper, mm |
  | `edge_clearance` | number ≥ 0 | no | 1.0 | to Edge.Cuts, mm |
  | `respect_rule_areas` | bool | no | true | skip rule areas that forbid zones or copper |
  | `group_name` | string | no | `thieving` | all created items go into one board group |
  | `max_elements` | int | no | 20000 | refuse above (`plan_blocked`, `too_many_elements`) |
  | `dry_run` | bool | no | true | |
  | `expected_plan_revision` | string | no | | |
  | `expected_revision` | string | no | | |

- **Output:** `plan` per layer `{layer, element_count, copper_area_added, area_fraction_before, area_fraction_after}`, `plan_revision`; on apply `group_uuid`, `revision`, `changed`, `source`.
- **Side effects:** Apply adds unconnected copper shapes (filled circles, filled rectangles, or a hatched polygon for crosshatch) with no net, inside one group, in one commit or write. Delete the pattern with `delete_board_items` or by deleting the group.
- **Errors:** `invalid_argument` (pitch ≤ size, non-copper layer); `plan_blocked` (`no_board_outline`, `too_many_elements`); `stale_target`; `not_permitted` (`file_open_in_kicad` when live creation is unavailable).
- **KiCad versions:** 9 and 10 (plain board shapes and groups; file and IPC). 11: KiCad's native thieving fill (`ThievingFillSettings`) is on the KiCad 11 watchlist; if the probe later finds `ipc_thieving_fill` a future `native: true` option may use it. Pure-Python pattern generation.
- **Algorithm:** A-INV-RTE-06.
- **Covers:** F-PCB-ZONE-013 (equivalent output on 9/10).
- **Aliases:** none.
- **Scenarios:** SC-INV-RTE-015.

---

### Parameter extensions to existing tools

Existing behaviour, defaults and errors of each tool are unchanged unless stated. New errors are in addition to the existing ones. The new fields are verified against this spec and kicad-cli oracles.

#### `add_via` (extension)
Closes the OQ-11 gap (blind, buried and micro vias) and adds KiCad 10 via machining and protection.

| Field | Type | Req | Default | Notes |
|---|---|---|---|---|
| `via_type` | enum `through` \| `blind_buried` \| `micro` | no | `through` | replaces the old single-value enum |
| `layer_pair` | `{start, end}` | no | outer copper | required for `blind_buried` and `micro`; `micro` must span adjacent copper layers with one of them outer (KiCad's rule; `invalid_argument`, `reason: microvia_span`); `through` ignores it |
| `padstack` | object | no | | `{mode: normal|front_inner_back|custom, diameters: {<layer>|"front"|"inner"|"back": diameter mm}}` |
| `protection` | object | no | | KiCad 10 (`fmt_via_protection`), IPC-4761 features: `{tenting: {front, back: bool|"default"}, covering: {front, back}, plugging: {front, back}, filling: bool, capping: bool}` |
| `backdrill` | object | no | | KiCad 10 (`fmt_backdrill`): `{side: top|bottom|both, must_cut_layer (top side), must_cut_layer_bottom (bottom side), diameter (mm, > drill)}` |
| `post_machining` | object | no | | KiCad 10 (`fmt_via_post_machining`): `{front?: {mode: counterbore|countersink, diameter (mm), depth (mm, counterbore) | angle (deg, countersink)}, back?: {...}}` |
| `teardrop` | object | no | | `{enabled: bool, …params as set_teardrops}` |
| `unconnected_layer_removal` | enum `keep_all` \| `remove_unconnected` \| `keep_outer` | no | `keep_all` | annular rings on unconnected inner layers |

- **Output additions:** via shape gains `padstack`, `protection`, `backdrill`, `post_machining`, `teardrop`, `unconnected_layer_removal` (read back; `null` where the file version has no such field).
- **Errors:** `invalid_argument` (`layer_pair` missing for non-through, start = end, layers not enabled, backdrill diameter ≤ drill, must-cut layer outside the span); `unsupported_capability` (`protection`, `backdrill` or `post_machining` on a KiCad 9 board or a live 9 KiCad: `capability: fmt_via_protection|fmt_backdrill|fmt_via_post_machining`, `required_version: "10"`; live 10 without the matching `ipc_via_post_machining`/`ipc_via_protection` property support).
- **Versions:** blind/buried/micro and padstacks: 9 and 10 (file and IPC `ViaType`, `PadStack`). Protection, backdrill, post-machining: 10 only (file tokens per A-INV-RTE-08; IPC properties on 10). `other_net_contact` is evaluated only on layers the via spans.
- **Algorithm:** A-INV-RTE-08. **Covers:** F-PCB-VIA-001, F-PCB-VIA-002, F-PCB-VIA-004, F-PCB-VIA-005, F-PCB-VIA-006, F-PCB-TEAR-002 (vias), F-PCB-PAD-010 (vias). **Scenarios:** SC-INV-RTE-016, SC-INV-RTE-017, SC-INV-RTE-018.

#### `modify_vias` (extension)
Each `items[]` entry accepts the same new fields as `add_via` (`via_type`, `layer_pair`, `padstack`, `protection`, `backdrill`, `post_machining`, `teardrop`, `unconnected_layer_removal`); `null` clears an optional block. Changing `via_type` or `layer_pair` re-runs `other_net_contact` on the new span and refuses when attached tracks would end on layers the via no longer spans (`plan_blocked`, `reasons[].code: orphaned_track_end`). Same version rules and errors as `add_via`. **Covers:** F-PCB-VIA-002, F-PCB-VIA-004..006, F-PCB-TEAR-002, F-PCB-PAD-010. **Scenarios:** SC-INV-RTE-019.

#### `route_trace` and `modify_trace` (extension)

| Field | Type | Req | Default | Notes |
|---|---|---|---|---|
| `solder_mask_margin` | number \| null | no | null | Opens the solder mask over the track (KiCad's track mask opening) with this expansion, mm; `null` = no opening (default); 0 = opening the size of the track. Outer copper layers only (`invalid_argument`, `reason: mask_on_inner_layer`) |

Output track shape gains `solder_mask_margin`. Versions: 9 and 10, file and IPC (capability `ipc_track_mask`; when missing on a live board: `unsupported_capability`, no file write). **Covers:** F-PCB-TRK-004. **Scenarios:** SC-INV-RTE-020.

#### `add_zone` (extension)

| Field | Type | Req | Default | Notes |
|---|---|---|---|---|
| `layers` | string[] | no | | multi-layer zone; mutually exclusive with `layer` (exactly one required) |
| `pad_connection` | enum adds `thermal_tht_only` | no | `thermal` | |
| `thermal_gap`, `spoke_width` | number | no | KiCad defaults 0.5, 0.5 | mm |
| `island_removal`, `min_island_area` | as `edit_zone` | no | `always` | |
| `fill_mode` | enum `solid` \| `hatch` | no | `solid` | `hatched` stays accepted as an alias of `hatch` |
| `hatch` | object | no | | as `edit_zone` |
| `corner_smoothing`, `corner_radius` | as `edit_zone` | no | `none` | |
| `layer_overrides` | object | no | | KiCad 10 only, as `edit_zone` |

Versions and errors as `edit_zone`. **Covers:** F-PCB-ZONE-004..007, F-PCB-ZONE-010. **Scenarios:** SC-INV-RTE-021.

#### `list_zones` (extension)

| Field | Type | Req | Default | Notes |
|---|---|---|---|---|
| `include_fill` | bool | no | false | return filled polygons per layer |
| `fill_simplify_tolerance` | number ≥ 0 | no | 0 | Douglas–Peucker tolerance for returned outlines, mm |
| `max_fill_points` | int | no | 50000 | per call; above it `fill_truncated: true` |

Zone shape gains `fill` `{layer: [{outline: [{x,y}], holes: [[{x,y}]]}]}`, `fill_truncated`, and the full property set of `edit_zone`. Live: `ZoneFilledPolygons` (9/10). Saved file: the stored `filled_polygon` blocks (empty when the file has none; `is_filled: false`). **Covers:** F-PCB-ZONE-011, F-PCB-ZONE-008 (zone manager listing). **Scenarios:** SC-INV-RTE-021.

#### `refill_zones` (extension)

| Field | Type | Req | Default | Notes |
|---|---|---|---|---|
| `action` | enum `fill` \| `unfill` | no | `fill` | `unfill` removes stored fill polygons of the selected zones (or all) |

`unfill` works on the file path without kicad-cli (it is a pure edit) and live through IPC zone updates (capability `ipc_zone_unfill`, else `unsupported_capability` while KiCad holds the board). Output gains `action`. **Covers:** F-PCB-ZONE-002 (unfill), F-PCB-ZONE-012 (selected zones). **Scenarios:** SC-INV-RTE-022.

#### `add_rule_area` (extension)

| Field | Type | Req | Default | Notes |
|---|---|---|---|---|
| `placement` | object | no | | `{source_type: sheet|component_class|group, source: string}`: makes the rule area a placement rule area whose members are the footprints from that sheet path, component class or group |
| `keep_out` | object | no | as before | may be all false when `placement` is given |

Output zone shape gains `placement`. Versions: 9 and 10 (file and IPC `PlacementRuleSourceType`); `component_class` as source needs a project with component classes (any version that has them; on 9 only schematic-defined classes). Unknown sheet path, class or group: `not_found`. **Covers:** F-PCB-KEEP-003. **Scenarios:** SC-INV-RTE-023.

#### `create_netclass` (extension)

| Field | Type | Req | Default | Notes |
|---|---|---|---|---|
| `schematic` | object | no | | `{wire_width (mm), bus_width (mm), color ("#RRGGBB" or "#RRGGBBAA" or null for default), line_style: solid|dash|dot|dash_dot|dash_dot_dot|default}`, the Schematic Setup net-class style |
| `pcb_color` | string \| null | no | | net class colour used for PCB net colouring |
| `tuning_profile` | string \| null | no | | KiCad 10: name of an existing tuning profile (`set_tuning_profile`); on a 9 project `unsupported_capability` (`fmt_tuning_profile`, `required_version: "10"`); unknown profile `not_found` |

Same `project_file` rules; the old `project_open_in_kicad` warning is replaced by the owner ruling: while KiCad has the project open the call goes through KiCad's API on 10.0.9 and later (see "Open project" above; `schematic.line_style` is refused there) and fails `not_permitted` (`file_open_in_kicad`) otherwise. **Covers:** F-SCH-NC-001, F-SCH-NC-004, F-PCB-NC-004. **Scenarios:** SC-INV-RTE-024.

#### `assign_net_to_class` (extension)

| Field | Type | Req | Default | Notes |
|---|---|---|---|---|
| `pattern` | string | no | | writes a `netclass_patterns` entry with this pattern instead of exact names; mutually exclusive with `net`/`nets` |
| `pattern_kind` | enum `wildcard` \| `regex` | no | `wildcard` | KiCad accepts both forms in one pattern field; OKM validates a regex compiles and that a wildcard uses only `*` and `?` (semantics to confirm, OQ-59) |
| `replace_existing` | bool | no | false | remove other patterns that map the same text to another class |

Output gains `matched_nets[]` (board nets the pattern matches now) and `patterns[]` as stored. `allow_absent_net` does not apply to patterns; a pattern matching nothing gives warning `pattern_matches_nothing`. Same `project_file` and `not_permitted` rule as `create_netclass`. **Covers:** F-SCH-NC-002, F-PCB-NC-002. **Scenarios:** SC-INV-RTE-025.

#### Owner ruling note for existing `routing` entries
The owner ruling on files KiCad has open applies to the existing `routing` tools too: `file_only` tools (`add_net`) and `project_file` tools (`create_netclass`, `assign_net_to_class`, `set_net_color`) fail `not_permitted` (`file_open_in_kicad`) while KiCad holds the file or the project (except `create_netclass` on KiCad 10.0.9 and later, which changes the open project through the API), instead of `conflict board_open_in_kicad` or the `project_open_in_kicad` warning. `live_preferred` tools are unchanged: they already act through IPC when KiCad holds the board. Scenario SC-INV-RTE-026 checks this.
