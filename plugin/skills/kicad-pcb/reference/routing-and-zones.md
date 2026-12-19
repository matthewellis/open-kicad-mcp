# Routing, zones and refill

## Before the first track

Net classes and rules must exist (see setup-and-rules.md). Tracks take the class width unless you pass one, and DRC judges against the class, so routing before the rules are set means routing twice.

## Order

1. **Power and ground.** Planes and wide pours where possible. Where tracks are needed, size them for the current (`calc_track_current`) and use several vias for layer changes.
2. **Critical signals.** Clocks, differential pairs, high-speed buses and sensitive analogue, routed short and direct over an unbroken reference plane.
3. **Everything else.**

## Tools

- `route_path` is the main routing tool. One call takes many routes; each is a net, a starting layer and a list of points. A point with `layer` continues the route on that layer and adds a through via there (`via` sets its size). Every route is checked before anything is written, so one route touching another net's copper refuses the whole call and names what it touched. Plan the batch, `dry_run: true` it, then send it.
- `route_trace` draws one segment and `route_arc_trace` one arc: use them for single fixes, not for whole routes. `route_pad_to_pad` joins two pads with a straight or L-shaped track (and a via between sides).
- `add_via` places a via. Through vias by default; blind, buried and micro vias must be allowed by the stackup.
- `route_differential_pair` draws both halves with the class's width and gap.
- `modify_trace`, `edit_track_geometry` and `delete_trace` change existing routing. `query_traces` and `get_board_connected_items` read it.
- `cleanup_tracks` (dry run) removes stubs, duplicate vias and overlapping segments. Read its plan, because it can also report tracks that short two nets.
- Freerouting: `check_freerouting`, then `autoroute`, or the export, route and import steps (`export_specctra_dsn`, `route_specctra_dsn`, `plan_specctra_ses_import`, `apply_specctra_ses`). Route critical nets by hand first and let the autorouter do the rest. On a small, simple board that is often the quickest way to a complete route; always check the result with DRC.

## Signal integrity basics

- **Return path.** Every fast signal returns on the plane beside it. Don't route across a split or a gap in that plane. When a signal changes reference layer, put a ground (stitching) via next to its via.
- **Differential pairs.** Keep the two halves together at a constant gap, matched in length (skew) and over one reference plane. Keep the gap to other signals at least about three times the pair gap.
- **Length tuning.** `get_net_lengths` measures. `set_tuning_pattern` adds meanders to a single track, a pair, or a pair's skew, to reach a target length or delay. On KiCad 10, delay targets use the tuning profile. Tune last, after the route is final.
- **Crosstalk.** Space parallel fast lines at least three widths apart, and route adjacent layers orthogonally.

## Zones

- `add_zone` makes a pour on one net and layer, or several layers. Set `clearance`, `min_width`, `priority` (higher fills first where zones overlap) and the pad connection:
  - thermal reliefs for hand-soldered and through-hole pads (`thermal_gap`, `spoke_width`);
  - solid connections where current or heat must flow.
- `add_rule_area` makes keepouts (no copper, no vias, no tracks), for example under antennas or around mounting holes.
- `edit_zone` changes an existing zone, and `list_zones` lists them.
- `add_stitching_vias` (dry run) stitches ground pours between layers and along board edges.
- `set_teardrops` adds teardrops in bulk. KiCad makes the teardrop shapes itself when zones are refilled.
- **Refill last.** `refill_zones` recomputes every fill (KiCad fills all zones together). Fills are stale after any copper change near them, so refill before DRC, before exporting, and before judging connectivity. On a live board it fills in KiCad; on a closed board kicad-cli fills a copy and the fills are copied in.

## Finish

Save if live, then `run_drc` (with `refill_zones: true` when fills may be stale) and fix. `get_drc_violations` pages through long lists and filters by rule. Unconnected items mean routing is not done; clearance errors mean geometry or rules need a decision, not an exclusion.
